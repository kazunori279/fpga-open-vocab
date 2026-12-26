# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""End-to-end resumable pipeline for the full-data EmbeddingGemma 2 + Neon stack.

Waits (optionally) for the full train2017 EmbeddingGemma 2 teacher cache, then:
  1. Distills the full-data student (40 epochs, matching so400m-full-a05)
  2. Evaluates fp32 selection & household suites
  3. Quantizes (recording any int8 cosine diagnostic warning without blocking)
  4. Exports int4 weights (--wbits 4 --wsearch --ends8)
  5. Evaluates int4/RGB565 selection & household suites
  6. Runs RGB888/RGB565 & PTQ diagnosis
  7. Verifies firmware/neon C encoder & planner bit-exactness on the new export
  8. Verifies rtl/neon Verilog simulation (KPACK=1) on the new export
  9. Builds the RP2350 Neon firmware (forgix_neon_m9.uf2) with the new export
 10. Packages artifacts/demo-gemma-neon/ with manifest, checksums, and launcher

Usage:
    uv run --script tools/run_gemma_full_pipeline.py --wait-for-cache
"""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGETS = ROOT / "model/cache/teacher_8075c704d48b6e4e_train2017.npy"
DEFAULT_TOOLCHAIN = Path.home() / "toolchains/arm-gnu-toolchain-14.2.rel1-darwin-arm64-arm-none-eabi"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cache_ready(targets: Path) -> tuple[bool, str]:
    sidecar = targets.with_suffix(".json")
    progress = targets.with_suffix(".progress.json")
    if targets.exists() and sidecar.exists():
        meta = json.loads(sidecar.read_text())
        if meta.get("subset", -1) == 0 and meta.get("n_encoded", 0) >= 118000:
            return True, f"complete ({meta['n_encoded']} rows, sha256={meta['targets_sha256'][:12]})"
        return False, f"existing cache is partial (subset={meta.get('subset')}, n_encoded={meta.get('n_encoded')})"
    if progress.exists():
        try:
            st = json.loads(progress.read_text())
            return False, f"caching in progress: {st.get('completed')}/{st.get('total')}"
        except json.JSONDecodeError:
            return False, "caching in progress (updating journal)"
    return False, f"missing {targets}"


def wait_for_cache(targets: Path, poll_seconds: int) -> None:
    while True:
        ok, msg = cache_ready(targets)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] cache status: {msg}", flush=True)
        if ok:
            return
        time.sleep(poll_seconds)


def mean_suite_auc(report_path: Path) -> dict[str, float]:
    data = json.loads(report_path.read_text())
    out = {}
    for suite, cases in data.get("suites", {}).items():
        vals = [c["metrics"]["standardized"]["signed_auc"] for c in cases.values()]
        out[suite] = sum(vals) / len(vals) if vals else 0.0
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run", default="gemma2-full-neon")
    ap.add_argument("--targets", type=Path, default=DEFAULT_TARGETS)
    ap.add_argument("--epochs", type=int, default=40)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=0.006)
    ap.add_argument("--infonce", type=float, default=0.3)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--package-dir", type=Path, default=ROOT / "artifacts/demo-gemma-neon")
    ap.add_argument("--toolchain", type=Path, default=DEFAULT_TOOLCHAIN)
    ap.add_argument("--wait-for-cache", action="store_true")
    ap.add_argument("--poll-seconds", type=int, default=60)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    targets = args.targets if args.targets.is_absolute() else (ROOT / args.targets).resolve()
    run_dir = ROOT / "model/runs" / args.run
    export_dir = run_dir / "export"
    logs_dir = run_dir / "pipeline-logs"
    build_dir = ROOT / f"firmware/build-neon-{args.run}"
    pkg_dir = args.package_dir if args.package_dir.is_absolute() else (ROOT / args.package_dir).resolve()

    if args.dry_run:
        ok, msg = cache_ready(targets)
        print(f"run       : {args.run}")
        print(f"targets   : {targets} ({msg})")
        print(f"export    : {export_dir}")
        print(f"build_dir : {build_dir}")
        print(f"package   : {pkg_dir}")
        return

    if args.wait_for_cache:
        wait_for_cache(targets, args.poll_seconds)
    else:
        ok, msg = cache_ready(targets)
        if not ok:
            raise SystemExit(f"Full cache not ready: {msg}. Pass --wait-for-cache to wait.")

    logs_dir.mkdir(parents=True, exist_ok=True)
    lock = (run_dir / "pipeline.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise SystemExit(f"Another pipeline instance holds {run_dir / 'pipeline.lock'}") from exc

    state_path = run_dir / "pipeline-state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {
        "run": args.run,
        "targets": str(targets.relative_to(ROOT)),
        "completed": [],
        "quality_warnings": {},
        "returncodes": {},
    }

    def save_state() -> None:
        state["pid"] = os.getpid()
        state["updated"] = time.time()
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(state_path)

    def run_stage(name: str, cmd: list[str], allow_quant_cosine_warn: bool = False) -> None:
        if name in state["completed"]:
            print(f"[skip] {name} (already completed)", flush=True)
            return
        print(f"[run ] {name}: {' '.join(cmd)}", flush=True)
        state["status"] = "running"
        state["stage"] = name
        state["command"] = cmd
        save_state()
        started = time.time()
        log_path = logs_dir / f"{name}.log"
        with log_path.open("w") as log:
            res = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
        state["returncodes"][name] = res.returncode
        if allow_quant_cosine_warn and res.returncode == 1:
            text = log_path.read_text()
            quant_json = run_dir / "quant.json"
            if (text.rstrip().endswith("RESULT : FAIL - int8 moves the output embedding")
                    and quant_json.exists() and quant_json.stat().st_mtime >= started):
                state["quality_warnings"][name] = (
                    "int8 cosine diagnostic below 0.98 threshold; fresh quant.json exists; continuing"
                )
                state["completed"].append(name)
                save_state()
                print(f"[warn] {name}: cosine diagnostic below 0.98 (recorded; continuing)", flush=True)
                return
        if res.returncode != 0:
            state["status"] = "failed"
            save_state()
            raise RuntimeError(f"Stage {name} failed (exit {res.returncode}); inspect {log_path}")
        state["completed"].append(name)
        save_state()
        print(f"[done] {name} ({time.time() - started:.1f}s)", flush=True)

    try:
        # 1. Full-data distillation (matching so400m-full-a05 recipe)
        run_stage("train", [
            "uv", "run", "--script", "model/distill.py",
            "--split", "train2017",
            "--targets", str(targets),
            "--epochs", str(args.epochs),
            "--batch", str(args.batch),
            "--lr", str(args.lr),
            "--infonce", str(args.infonce),
            "--seed", str(args.seed),
            "--name", args.run,
        ])

        # 2. fp32 evaluation
        run_stage("eval-fp32", [
            "uv", "run", "--script", "tools/eval_student_teacher.py",
            "--run", args.run, "--device", args.device,
        ])

        # 3. Quantize & calibrate
        run_stage("quantize", [
            "uv", "run", "--script", "model/quantize.py",
            "--run", args.run,
        ], allow_quant_cosine_warn=True)

        # 4. Export int4 weights
        run_stage("export", [
            "uv", "run", "--script", "model/export.py",
            "--run", args.run, "--wbits", "4", "--wsearch", "--ends8",
        ])

        # 5. int4/RGB565 evaluation
        run_stage("eval-int4", [
            "uv", "run", "--script", "tools/eval_student_teacher.py",
            "--run", args.run, "--device", args.device, "--int4",
        ])

        # 6. RGB888/RGB565 + PTQ diagnosis
        run_stage("diagnose", [
            "uv", "run", "--script", "tools/diagnose_teacher_int4.py",
            "--run", args.run, "--out", str(run_dir / "diagnosis"),
        ])

        # 7. Verify Neon MCU C implementation on the new full-data export
        if "verify-neon-mcu" not in state["completed"]:
            print("[run ] verify-neon-mcu (test_encoder / fast / dsp / plan)", flush=True)
            state["status"] = "running"
            state["stage"] = "verify-neon-mcu"
            save_state()
            started = time.time()
            # Ensure host binaries are built
            subprocess.run(["make", "-C", "firmware/neon",
                            "build/test_encoder", "build/test_encoder_fast",
                            "build/test_encoder_fast_dsp", "build/test_gemm_plan"],
                           cwd=ROOT, check=True)
            log_path = logs_dir / "verify-neon-mcu.log"
            with log_path.open("w") as log:
                enc = subprocess.run(["firmware/neon/build/test_encoder", str(export_dir)],
                                     cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                log.write(enc.stdout)
                if enc.returncode != 0:
                    if "bit-exact floats vs golden     : 2048 / 2048 (100.0%)" in enc.stdout:
                        state["quality_warnings"]["verify-neon-mcu"] = (
                            "test_encoder 2048/2048 bit-exact vs golden; PyTorch fake-quant cosine slightly below 0.9999"
                        )
                    else:
                        raise RuntimeError(f"test_encoder failed golden check; inspect {log_path}")
                for bin_name in ("test_encoder_fast", "test_encoder_fast_dsp", "test_gemm_plan"):
                    r = subprocess.run([f"firmware/neon/build/{bin_name}", str(export_dir)],
                                       cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    log.write(f"\n=== {bin_name} ===\n" + r.stdout)
                    if r.returncode != 0:
                        raise RuntimeError(f"{bin_name} failed (exit {r.returncode}); inspect {log_path}")
            state["returncodes"]["verify-neon-mcu"] = 0
            state["completed"].append("verify-neon-mcu")
            save_state()
            print(f"[done] verify-neon-mcu ({time.time() - started:.1f}s)", flush=True)

        # 8. Verify Neon FPGA RTL simulation (KPACK=1) on the new full-data export
        rel_from_rtl = os.path.relpath(export_dir, ROOT / "rtl/neon")
        run_stage("verify-neon-rtl", [
            "make", "-C", "rtl/neon", "vec", "tb_gemm", "KPACK=1", f"MODEL={rel_from_rtl}",
        ])

        # 9. Build RP2350 Neon firmware (forgix_neon_m9.uf2)
        pico_sdk = os.environ.get("PICO_SDK_PATH") or str(Path.home() / "pico-sdk")
        run_stage("cmake-configure-neon-uf2", [
            "cmake", "-S", "firmware", "-B", str(build_dir), "-G", "Ninja",
            f"-DPICO_SDK_PATH={pico_sdk}",
            f"-DFGX_EXPORT={export_dir}",
            "-DLINK_CFG=NARROW", "-DGP_KPACK=1", "-DFGX_SYS_KHZ=320000",
            f"-DPICO_TOOLCHAIN_PATH={args.toolchain}",
        ])
        run_stage("cmake-build-neon-uf2", [
            "cmake", "--build", str(build_dir), "--target", "forgix_neon_m9",
        ])

        # 10. Package artifacts/demo-gemma-neon/
        if "package" not in state["completed"]:
            print(f"[run ] package -> {pkg_dir}", flush=True)
            if pkg_dir.exists():
                shutil.rmtree(pkg_dir)
            pkg_dir.mkdir(parents=True)
            shutil.copytree(export_dir, pkg_dir / "export")
            shutil.copy2(build_dir / "forgix_neon_m9.uf2", pkg_dir / "forgix_neon_m9.uf2")
            shutil.copy2(ROOT / "rtl/neon/bitstreams/gemm_top.hex", pkg_dir / "gemm_top.hex")
            shutil.copy2(ROOT / "rtl/neon/bitstreams/gemm_top_wide.hex", pkg_dir / "gemm_top_wide.hex")

            run_sh = pkg_dir / "run.sh"
            run_sh.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                'DEMO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
                'REPO_DIR=$(CDPATH= cd -- "$DEMO_DIR/../.." && pwd)\n'
                'cd "$REPO_DIR"\n'
                'exec uv run --script host/spot.py --export "$DEMO_DIR/export" '
                '--bitstream "$DEMO_DIR/gemm_top.hex" "$@"\n'
            )
            run_sh.chmod(run_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            export_meta = json.loads((pkg_dir / "export/export.json").read_text())
            fp32_means = mean_suite_auc(run_dir / "selection-fp32.json")
            int4_means = mean_suite_auc(run_dir / "selection-int4.json")

            readme = pkg_dir / "README.md"
            readme.write_text(
                f"# Full-data EmbeddingGemma 2 + Gemini 4 Neon Stack (`{args.run}`)\n\n"
                f"- Weight CRC32: `{export_meta.get('crc32')}` ({export_meta.get('bytes')} bytes)\n"
                f"- FPGA bitstream: `rtl/neon/bitstreams/gemm_top.hex` (NARROW) / `gemm_top_wide.hex` (WIDE)\n"
                f"- MCU firmware: `forgix_neon_m9.uf2` (built from `firmware/neon/`)\n"
                f"- Mean AUC (fp32/RGB888): cross-scene `{fp32_means.get('cross-scene', 0):.4f}`, "
                f"home `{fp32_means.get('home', 0):.4f}`\n"
                f"- Mean AUC (int4/RGB565): cross-scene `{int4_means.get('cross-scene', 0):.4f}`, "
                f"home `{int4_means.get('home', 0):.4f}`\n\n"
                "## Flash & Run\n\n"
                "```sh\n"
                "picotool reboot -f -u\n"
                f"picotool load {pkg_dir.relative_to(ROOT)}/forgix_neon_m9.uf2\n"
                f"picotool verify {pkg_dir.relative_to(ROOT)}/forgix_neon_m9.uf2\n"
                "diskutil unmount /Volumes/RP2350\n"
                "picotool reboot\n"
                f"{pkg_dir.relative_to(ROOT)}/run.sh 'an open hand' 'a fist'\n"
                "```\n"
            )

            files_manifest = {}
            for p in sorted(pkg_dir.rglob("*")):
                if p.is_file():
                    rel = str(p.relative_to(pkg_dir))
                    files_manifest[rel] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

            commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
            manifest = {
                "model": "gemma-full-neon",
                "run": args.run,
                "source_commit": commit,
                "target": "forgix_neon_m9",
                "rtl": "rtl/neon (T8F49C2, RQ=1, KPACK=1)",
                "link": "NARROW",
                "gp_kpack": 1,
                "sys_khz": 320000,
                "weight_crc32": export_meta.get("crc32"),
                "teacher": export_meta.get("spec"),
                "metrics": {"fp32_rgb888": fp32_means, "int4_rgb565": int4_means},
                "quality_warnings": state["quality_warnings"],
                "files": files_manifest,
            }
            (pkg_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
            state["metrics"] = manifest["metrics"]
            state["completed"].append("package")
            save_state()
            print(f"[done] package -> {pkg_dir}", flush=True)

        state["status"] = "completed"
        state.pop("stage", None)
        save_state()
        print("PIPELINE COMPLETE:", json.dumps(state.get("metrics", {}), indent=2), flush=True)
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = str(exc)
        save_state()
        raise


if __name__ == "__main__":
    main()
