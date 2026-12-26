# /// script
# requires-python = ">=3.11"
# dependencies = ["torch", "torchvision", "numpy", "pillow", "open_clip_torch"]
# ///
"""Int4 Quantization-Aware Fine-Tuning (QAT) for the distilled student.

Starts from a converged fp32 checkpoint (e.g. gemma2-full-neon/student.pt) and
fine-tunes with BN-folded per-channel STE fake quantization matching export.py's
exact deployment policy:
  - conv0 and linear head : int8 symmetric (qmax=127)
  - conv1 .. conv7        : int4 symmetric (qmax=7)
  - conv0 .. conv6 ReLU   : uint8 activation quantization (0..255)
  - input augmentation    : 50% RGB565 camera bit-depth simulation

Saves a standard student.Student() checkpoint compatible with quantize.py,
export.py, eval_student_teacher.py, diagnose_teacher_int4.py, and Neon MCU/RTL.
"""
import argparse
import hashlib
import json
import random
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "model"))

import data
import distill
import student as student_mod


def ste_round(x: torch.Tensor) -> torch.Tensor:
    return (x.round() - x).detach() + x


def fake_quant_weight_per_channel(w: torch.Tensor, qmax: int) -> torch.Tensor:
    reduce_dims = tuple(range(1, w.ndim))
    amax = w.detach().abs().amax(dim=reduce_dims, keepdim=True).clamp(min=1e-8)
    scale = amax / float(qmax)
    q = ste_round(w / scale).clamp(-qmax, qmax)
    return q * scale


def fake_quant_uint8_act(x: torch.Tensor, scale: torch.Tensor) -> torch.Tensor:
    s = scale.clamp(min=1e-8)
    q = ste_round(x / s).clamp(0.0, 255.0)
    return q * s


def apply_rgb565(x: torch.Tensor) -> torch.Tensor:
    """Simulate camera RGB565 bit-expansion on [-1, 1] normalized tensor."""
    u = ((x + 1.0) * 127.5).clamp(0.0, 255.0).round()
    r = u[:, 0:1]
    g = u[:, 1:2]
    b = u[:, 2:3]
    r5 = torch.floor(r / 8.0)
    g6 = torch.floor(g / 4.0)
    b5 = torch.floor(b / 8.0)
    r8 = r5 * 8.0 + torch.floor(r5 / 4.0)
    g8 = g6 * 4.0 + torch.floor(g6 / 16.0)
    b8 = b5 * 8.0 + torch.floor(b5 / 4.0)
    u565 = torch.cat([r8, g8, b8], dim=1)
    return (u565 / 127.5) - 1.0


class QATStudent(torch.nn.Module):
    """Wraps a standard Student with BN-folded STE int4/int8 forward."""

    def __init__(self, base: student_mod.Student, init_act_scales: list[float] | None = None):
        super().__init__()
        self.base = base
        scales = init_act_scales or [0.05] * 7
        self.register_buffer("act_scales", torch.tensor(scales, dtype=torch.float32))
        self.ema_decay = 0.99

    def forward(self, x: torch.Tensor, update_scales: bool = False) -> torch.Tensor:
        for i, block in enumerate(self.base.features):
            conv, bn, relu = block[0], block[1], block[2]
            # Fold running BN stats (identical to export.py's fold_bn)
            inv_std = torch.rsqrt(bn.running_var + bn.eps)
            scale = bn.weight * inv_std
            w_eff = conv.weight * scale.view(-1, 1, 1, 1)
            b_eff = bn.bias - bn.running_mean * scale

            qmax = 127 if i == 0 else 7
            w_q = fake_quant_weight_per_channel(w_eff, qmax)
            x = F.conv2d(x, w_q, b_eff, stride=conv.stride, padding=conv.padding)
            x = relu(x)
            if i < 7:
                if update_scales:
                    with torch.no_grad():
                        flat = x.detach().reshape(-1)
                        k = max(1, int(0.999 * flat.numel()))
                        p999 = torch.kthvalue(flat, k).values / 255.0
                        self.act_scales[i].mul_(self.ema_decay).add_(p999 * (1.0 - self.ema_decay))
                x = fake_quant_uint8_act(x, self.act_scales[i])

        x = self.base.pool(x).flatten(1)
        w_head = fake_quant_weight_per_channel(self.base.head.weight, 127)
        return F.linear(x, w_head, self.base.head.bias)


@torch.no_grad()
def eval_qat_holdout(qat_model: QATStudent, loader: DataLoader, device: torch.device,
                     mean: torch.Tensor) -> tuple[float, float, float, float]:
    qat_model.eval()
    preds, tgts = [], []
    for pixels, target in loader:
        pixels = apply_rgb565(pixels.to(device))
        preds.append(F.normalize(qat_model(pixels, update_scales=False), dim=-1).cpu())
        tgts.append(target)
    P = torch.cat(preds)
    T = torch.cat(tgts)
    raw = float((P * T).sum(dim=-1).mean())
    Pc = F.normalize(P - P.mean(dim=0, keepdim=True), dim=-1)
    Tc = F.normalize(T - mean.cpu().unsqueeze(0), dim=-1)
    cen = float((Pc * Tc).sum(dim=-1).mean())
    sim = P @ T.T
    top1 = float((sim.argmax(dim=-1) == torch.arange(len(P))).float().mean())
    cone = float(P.mean(dim=0).norm())
    return raw, cen, top1, cone


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-run", required=True, help="source fp32 run name under model/runs/")
    ap.add_argument("--name", required=True, help="destination QAT run name under model/runs/")
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=5e-4)
    ap.add_argument("--weight-decay", type=float, default=1e-4)
    ap.add_argument("--infonce", type=float, default=0.3)
    ap.add_argument("--tau", type=float, default=0.07)
    ap.add_argument("--rgb565-prob", type=float, default=0.5)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--device", default="mps")
    args = ap.parse_args()

    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)

    base_dir = distill.RUNS / args.base_run
    out_dir = distill.RUNS / args.name
    out_dir.mkdir(parents=True, exist_ok=True)

    ckpt = torch.load(base_dir / "student.pt", map_location="cpu", weights_only=False)
    base_cfg = json.loads((base_dir / "config.json").read_text())
    targets_path = Path(base_cfg["targets"])
    if not targets_path.is_absolute():
        targets_path = ROOT / targets_path

    # Initialize activation scales from base quant.json if available
    init_scales = None
    qjson = base_dir / "quant.json"
    if qjson.exists():
        qd = json.loads(qjson.read_text())
        if "act_scales" in qd and len(qd["act_scales"]) >= 7:
            init_scales = [float(s) for s in qd["act_scales"][:7]]

    device = torch.device(args.device)
    base_model = student_mod.Student(stages=ckpt["stages"], embed_dim=ckpt["embed_dim"])
    base_model.load_state_dict(ckpt["state_dict"])
    # Keep BN running stats frozen during folded QAT so export.py's fold_bn matches exactly
    base_model.eval()
    qat_model = QATStudent(base_model, init_act_scales=init_scales).to(device)

    names = data.image_list(ckpt["split"])
    targets = np.load(targets_path, mmap_mode="r")
    train_idx = np.asarray(ckpt["train_indices"], dtype=np.int64)
    hold_idx = np.asarray(ckpt["holdout"], dtype=np.int64)
    mean = torch.tensor(ckpt["target_mean"], dtype=torch.float32, device=device)

    train_ds = distill.DistillSet(
        ckpt["split"], names, train_idx, targets,
        distill.student_transform(True, True, ckpt["input_size"]),
    )
    hold_ds = distill.DistillSet(
        ckpt["split"], names, hold_idx, targets,
        distill.student_transform(False, False, ckpt["input_size"]),
    )
    train_loader = DataLoader(train_ds, batch_size=args.batch, shuffle=True,
                              num_workers=4, pin_memory=False, persistent_workers=True)
    hold_loader = DataLoader(hold_ds, batch_size=args.batch, shuffle=False,
                             num_workers=4, pin_memory=False, persistent_workers=True)

    # Calibrate initial scales on 1 batch if quant.json didn't have act_scales
    if init_scales is None:
        with torch.no_grad():
            for pixels, _ in hold_loader:
                qat_model(pixels.to(device), update_scales=True)
                break

    raw0, cen0, top0, cone0 = eval_qat_holdout(qat_model, hold_loader, device, mean)
    print(f"epoch  0 (base int4/RGB565): raw {raw0:+.4f}   centered {cen0:+.4f}   "
          f"top1 {top0:.3f}   cone {cone0:.4f}", flush=True)

    opt = torch.optim.AdamW(base_model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs * len(train_loader))

    best_cen = -1.0
    best_stats = (raw0, cen0, top0, cone0)
    peak_top = top0

    for epoch in range(1, args.epochs + 1):
        t0 = time.time()
        # Keep BN in eval mode (fixed running stats), train conv/linear/BN affine params
        base_model.eval()
        running = 0.0
        seen = 0
        for step, (pixels, target) in enumerate(train_loader):
            pixels = pixels.to(device)
            if args.rgb565_prob > 0.0:
                mask = (torch.rand(len(pixels), 1, 1, 1, device=device) < args.rgb565_prob)
                pixels = torch.where(mask, apply_rgb565(pixels), pixels)
            target = target.to(device)
            pred = qat_model(pixels, update_scales=True)
            loss, parts = distill.distill_loss(pred, target, args.infonce, 0.0, args.tau, None, 0.0, 0.5)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            sched.step()
            running += float(loss.detach()) * len(pixels)
            seen += len(pixels)
            if step % 40 == 0:
                bits = "  ".join(f"{k} {v:.4f}" for k, v in parts.items())
                print(f"\r  epoch {epoch:2d} : step {step}/{len(train_loader)}  "
                      f"loss {running / max(seen, 1):.4f}  [{bits}]  "
                      f"{seen / max(time.time() - t0, 1e-6):.0f} img/s",
                      end="", flush=True)
        print("\r" + " " * 96, end="\r")
        raw, cen, top, cone = eval_qat_holdout(qat_model, hold_loader, device, mean)
        peak_top = max(peak_top, top)
        flag = ""
        if cen > best_cen:
            best_cen = cen
            best_stats = (raw, cen, top, cone)
            flag = "  *"
            new_ckpt = dict(ckpt)
            new_ckpt.update({
                "state_dict": {k: v.cpu() for k, v in base_model.state_dict().items()},
                "epoch": epoch,
                "holdout_cosine": raw,
                "holdout_centered": cen,
                "holdout_top1": top,
                "cone_norm": cone,
                "qat_base_run": args.base_run,
                "qat_base_sha256": hashlib.sha256((base_dir / "student.pt").read_bytes()).hexdigest(),
            })
            torch.save(new_ckpt, out_dir / "student.pt")
        print(f"epoch {epoch:2d} : train loss {running / seen:.4f}   "
              f"raw {raw:+.4f}   centered {cen:+.4f}   top1 {top:.3f}   "
              f"cone {cone:.4f}   {time.time() - t0:.0f}s{flag}", flush=True)

    out_cfg = dict(base_cfg)
    out_cfg.update({
        "name": args.name,
        "qat_base_run": args.base_run,
        "qat_epochs": args.epochs,
        "qat_lr": args.lr,
        "qat_rgb565_prob": args.rgb565_prob,
        "qat_base_int4_centered": cen0,
        "qat_base_int4_top1": top0,
        "best_cosine": best_stats[0],
        "best_centered": best_stats[1],
        "best_top1": best_stats[2],
        "peak_top1": peak_top,
        "cone_norm": best_stats[3],
    })
    (out_dir / "config.json").write_text(json.dumps(out_cfg, indent=2) + "\n")
    print(f"\nQAT done: int4/RGB565 holdout centered {cen0:+.4f} -> {best_stats[1]:+.4f}, "
          f"top1 {top0:.3f} -> {best_stats[2]:.3f}")
    print(f"wrote: {out_dir / 'student.pt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
