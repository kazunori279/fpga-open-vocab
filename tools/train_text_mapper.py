# /// script
# requires-python = ">=3.11"
# dependencies = ["torch", "torchvision", "numpy", "pillow", "open_clip_torch",
#                 "sentencepiece", "sentence-transformers>=6.1.0", "transformers>=5.18.0"]
# ///
"""Train a host-side Residual MLP mapping teacher text embeddings -> int4 student image space.

Bridges both the teacher's text-image Modality Gap and the 1.4M int4 PTQ distortion
without touching a single byte of the FPGA bitstream or MCU flash weights.

Saves a portable numpy `.npz` (`text_mapper.npz`) + `.json` metadata that host/demo.py
loads automatically when present in the export bundle.

Usage:
    uv run --script tools/train_text_mapper.py \
        --run gemma2-full-neon \
        --install-export artifacts/demo-gemma-neon/export
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "model"))
sys.path.insert(0, str(ROOT / "tools"))

from artifacts import load_export
from bench_phrase_length import LONG_PHRASES
from eval_embeddinggemma import dataset, home_dataset, metrics, unit
from screen_home import build_and_verify, infer
from teacher_backend import TeacherBackend


def load_coco_split(split: str, n_max: int | None = None, seed: int = 42) -> tuple[list[Path], list[str]]:
    ann_path = ROOT / "model/data/annotations" / f"captions_{split}.json"
    ann = json.loads(ann_path.read_text())
    id_to_file = {im["id"]: im["file_name"] for im in ann["images"]}
    by_img: dict[int, list[str]] = {}
    for row in ann["annotations"]:
        by_img.setdefault(row["image_id"], []).append(row["caption"].strip())

    img_dir = ROOT / "model/data" / f"{split}_small"
    ids = sorted(by_img.keys())
    if n_max is not None and n_max < len(ids):
        rng = np.random.default_rng(seed)
        rng.shuffle(ids)

    paths, caps = [], []
    for img_id in ids:
        p = img_dir / id_to_file[img_id]
        if p.exists():
            paths.append(p)
            caps.append(by_img[img_id][0])
            if n_max is not None and len(paths) >= n_max:
                break
    return paths, caps


def _encode_chunk(args):
    binary, weights, chunk = args
    arrs = []
    for p in chunk:
        with Image.open(p) as im:
            arrs.append(np.asarray(im.convert("RGB").resize((128, 128), Image.BILINEAR)))
    return unit(infer(binary, weights, arrs))


def encode_student_parallel(binary: Path, weights: Path, paths: list[Path],
                            chunk_size: int = 500, workers: int = 8) -> np.ndarray:
    chunks = [(binary, weights, paths[i:i + chunk_size]) for i in range(0, len(paths), chunk_size)]
    out = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for idx, part in enumerate(ex.map(_encode_chunk, chunks), 1):
            out.append(part)
            if idx % 20 == 0 or idx == len(chunks):
                done = min(idx * chunk_size, len(paths))
                print(f"  student int4: {done}/{len(paths)} ({time.monotonic()-t0:.1f}s)", flush=True)
    return np.concatenate(out, axis=0).astype(np.float32)


def encode_texts_batched(backend: TeacherBackend, texts: list[str], batch: int = 128) -> np.ndarray:
    from teacher_backend import GemmaTeacher
    if isinstance(backend.model, GemmaTeacher):
        vecs = np.asarray(
            backend.model.model.encode(
                texts, prompt="", batch_size=batch, normalize_embeddings=True,
                show_progress_bar=False,
            ),
            dtype=np.float32,
        )
        return unit(vecs[:, :512])
    out = []
    for i in range(0, len(texts), batch):
        out.append(backend.encode_text(texts[i:i + batch]))
    return unit(np.concatenate(out, axis=0).astype(np.float32))


class ResidualMapper(nn.Module):
    def __init__(self, dim: int = 512, hidden: int = 1024, dropout: float = 0.15):
        super().__init__()
        self.ln = nn.LayerNorm(dim)
        self.fc1 = nn.Linear(dim, hidden)
        self.drop = nn.Dropout(dropout)
        self.fc2 = nn.Linear(hidden, dim)
        nn.init.zeros_(self.fc2.weight)
        nn.init.zeros_(self.fc2.bias)
        self.logit_scale = nn.Parameter(torch.tensor(float(np.log(20.0))))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        delta = self.fc2(self.drop(F.gelu(self.fc1(self.ln(x)))))
        return F.normalize(x + delta, dim=-1)


def apply_numpy_mapper(x: np.ndarray, params: dict[str, np.ndarray]) -> np.ndarray:
    """Pure-numpy inference matching ResidualMapper.forward()."""
    x32 = np.asarray(x, dtype=np.float32)
    single = x32.ndim == 1
    if single:
        x32 = x32[None, :]
    mean = x32.mean(axis=-1, keepdims=True)
    var = ((x32 - mean) ** 2).mean(axis=-1, keepdims=True)
    h = (x32 - mean) / np.sqrt(var + 1e-5)
    h = h * params["ln_w"] + params["ln_b"]
    h = h @ params["fc1_w"].T + params["fc1_b"]
    # Exact GELU matching torch.nn.functional.gelu(approximate='none')
    import math
    erf_vec = np.vectorize(math.erf, otypes=[np.float32])
    h = 0.5 * h * (1.0 + erf_vec(h * np.float32(0.7071067811865475)))
    delta = h @ params["fc2_w"].T + params["fc2_b"]
    out = x32 + delta
    out = out / np.linalg.norm(out, axis=-1, keepdims=True)
    return out[0] if single else out.astype(np.float32)


def export_npz_params(model: ResidualMapper) -> dict[str, np.ndarray]:
    sd = {k: v.detach().cpu().numpy().astype(np.float32) for k, v in model.state_dict().items()}
    return {
        "ln_w": sd["ln.weight"],
        "ln_b": sd["ln.bias"],
        "fc1_w": sd["fc1.weight"],
        "fc1_b": sd["fc1.bias"],
        "fc2_w": sd["fc2.weight"],
        "fc2_b": sd["fc2.bias"],
    }


def eval_retrieval(tv: np.ndarray, iv: np.ndarray) -> dict:
    sims = tv @ iv.T
    ranks = np.array([int((sims[i] > sims[i, i]).sum()) + 1 for i in range(sims.shape[0])])
    return {
        "top1": float((ranks == 1).mean()),
        "top5": float((ranks <= 5).mean()),
        "mrr": float((1.0 / ranks).mean()),
        "mean_cos": float(np.diag(sims).mean()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Train host-side text -> int4 student image Residual MLP")
    ap.add_argument("--run", default="gemma2-full-neon")
    ap.add_argument("--max-train", type=int, default=0, help="0 = all train2017 (118,287)")
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--hidden", type=int, default=1024)
    ap.add_argument("--install-export", type=Path, default=None,
                    help="Also copy text_mapper.npz + text_mapper.json into this export directory")
    ap.add_argument("--home18-dir", type=Path, default=None,
                    help="Optional private home18 scratch dir for extra real-photo benchmark")
    args = ap.parse_args()

    t0 = time.monotonic()
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    run_dir = ROOT / "model/runs" / args.run
    export_dir = run_dir / "export"
    meta = load_export(export_dir)
    backend = TeacherBackend(meta["spec"], device, None)
    binary = build_and_verify(run_dir / "c-eval-phrase", export_dir)
    weights = export_dir / "weights.bin"

    n_max = args.max_train if args.max_train > 0 else None
    tag = f"all" if n_max is None else f"n{n_max}"
    cache_path = ROOT / "model/cache" / f"text_mapper_pairs_{args.run}_{meta['crc32']}_{tag}.npz"

    if cache_path.exists():
        print(f"[{time.monotonic()-t0:.1f}s] Loading cached pairs from {cache_path}...", flush=True)
        z = np.load(cache_path)
        X_tr, Y_tr, X_va, Y_va = z["X_tr"], z["Y_tr"], z["X_va"], z["Y_va"]
    else:
        print(f"[{time.monotonic()-t0:.1f}s] Loading COCO train2017 ({tag}) + val2017 (all 5000)...", flush=True)
        tr_paths, tr_caps = load_coco_split("train2017", n_max=n_max)
        va_paths, va_caps = load_coco_split("val2017", n_max=None)
        print(f"  train={len(tr_paths)}, val={len(va_paths)}", flush=True)

        print(f"[{time.monotonic()-t0:.1f}s] Encoding student int4 images in parallel...", flush=True)
        Y_tr = encode_student_parallel(binary, weights, tr_paths)
        Y_va = encode_student_parallel(binary, weights, va_paths)

        print(f"[{time.monotonic()-t0:.1f}s] Encoding captions with EmbeddingGemma 2...", flush=True)
        X_tr = encode_texts_batched(backend, tr_caps, batch=128)
        X_va = encode_texts_batched(backend, va_caps, batch=128)

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(cache_path, X_tr=X_tr, Y_tr=Y_tr, X_va=X_va, Y_va=Y_va)
        print(f"[{time.monotonic()-t0:.1f}s] Cached pairs to {cache_path}", flush=True)

    raw_val = eval_retrieval(X_va, Y_va)
    print(f"\n[val2017 {len(X_va)} imgs] raw_text: "
          f"top1={raw_val['top1']*100:.2f}% top5={raw_val['top5']*100:.2f}% "
          f"mrr={raw_val['mrr']:.4f} cos={raw_val['mean_cos']:.3f}", flush=True)

    torch.manual_seed(42)
    model = ResidualMapper(512, args.hidden, dropout=0.15).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=2e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs)

    xt = torch.from_numpy(X_tr).to(device)
    yt = torch.from_numpy(Y_tr).to(device)
    xv = torch.from_numpy(X_va).to(device)

    best_ep, best_mrr, best_state, best_metrics = 0, -1.0, None, None
    print(f"\n[{time.monotonic()-t0:.1f}s] Training Residual MLP ({len(X_tr)} pairs, {args.epochs} epochs)...", flush=True)
    for ep in range(1, args.epochs + 1):
        model.train()
        perm = torch.randperm(xt.shape[0], device=device)
        for i in range(0, xt.shape[0], args.batch):
            idx = perm[i:i + args.batch]
            pred = model(xt[idx])
            tgt = yt[idx]
            scale = model.logit_scale.exp().clamp(max=50.0)
            logits = scale * (pred @ tgt.T)
            labels = torch.arange(len(idx), device=device)
            loss = 0.5 * (F.cross_entropy(logits, labels) + F.cross_entropy(logits.T, labels))
            loss = loss + 0.25 * (1.0 - (pred * tgt).sum(dim=-1)).mean()
            opt.zero_grad()
            loss.backward()
            opt.step()
        sched.step()

        model.eval()
        with torch.inference_mode():
            pv = model(xv).cpu().numpy()
        r = eval_retrieval(pv, Y_va)
        mark = ""
        if r["mrr"] > best_mrr:
            best_mrr = r["mrr"]
            best_ep = ep
            best_metrics = r
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
            mark = " *best*"
        print(f"  ep {ep:2d}: top1={r['top1']*100:5.2f}% top5={r['top5']*100:5.2f}% "
              f"mrr={r['mrr']:.4f} cos={r['mean_cos']:.3f}{mark}", flush=True)

    model.load_state_dict(best_state)
    model.eval()
    params = export_npz_params(model)

    # Verify numpy forward matches torch forward
    with torch.inference_mode():
        t_chk = model(xv[:16]).cpu().numpy()
    n_chk = apply_numpy_mapper(X_va[:16], params)
    max_diff = float(np.max(np.abs(t_chk - n_chk)))
    print(f"\nNumpy vs Torch max abs diff: {max_diff:.2e}", flush=True)
    assert max_diff < 1e-4, f"Numpy mapper mismatch: {max_diff}"

    # Evaluate on 17 synthetic contrasts
    print("\n=== 17 Synthetic Contrasts (int4 student) ===", flush=True)
    suites = {"cross": dataset(None), "home": home_dataset()}
    suite_report = {}
    for sname, recs in suites.items():
        cached_cases = []
        for cname, paths, npos, sprompts in recs:
            arrs = [np.asarray(Image.open(p).convert("RGB")) for p in paths]
            iv = unit(infer(binary, weights, arrs))
            tv_s = unit(backend.encode_text(sprompts))
            tv_l = unit(backend.encode_text(LONG_PHRASES[cname]))
            cached_cases.append((cname, iv, npos, tv_s, tv_l))
        for style in ("short", "long"):
            for mname, use_map in (("raw_text", False), ("text_mapper", True)):
                aucs, raw_aucs = [], []
                for _c, iv, npos, tv_s, tv_l in cached_cases:
                    tv = tv_s if style == "short" else tv_l
                    if use_map:
                        tv = apply_numpy_mapper(tv, params)
                    m = metrics(iv, tv, npos)
                    aucs.append(m["standardized"]["signed_auc"])
                    raw_aucs.append(m["raw"]["signed_auc"])
                key = f"{mname}/{style}/{sname}"
                suite_report[key] = {"signed_auc": float(np.mean(aucs)), "raw_auc": float(np.mean(raw_aucs))}
                print(f"  {key:28s}: signed_auc={np.mean(aucs):.4f}  raw_auc={np.mean(raw_aucs):.4f}", flush=True)

    # Save into run's export dir (and optional --install-export dir)
    mapper_meta = {
        "run": args.run,
        "spec": meta["spec"],
        "crc32": meta["crc32"],
        "space_id": meta.get("space_id"),
        "dim": 512,
        "hidden": args.hidden,
        "train_pairs": int(len(X_tr)),
        "val_pairs": int(len(X_va)),
        "best_epoch": best_ep,
        "raw_val2017": raw_val,
        "mapped_val2017": best_metrics,
        "synthetic_17": suite_report,
    }
    targets = [export_dir]
    if args.install_export and args.install_export.resolve() != export_dir.resolve():
        targets.append(args.install_export)
    for dest in targets:
        dest.mkdir(parents=True, exist_ok=True)
        np.savez(dest / "text_mapper.npz", **params)
        (dest / "text_mapper.json").write_text(json.dumps(mapper_meta, indent=2) + "\n")
        print(f"Saved mapper -> {dest / 'text_mapper.npz'} ({(dest / 'text_mapper.npz').stat().st_size / 1e6:.2f} MB)", flush=True)

    print(f"\nAll done in {time.monotonic()-t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
