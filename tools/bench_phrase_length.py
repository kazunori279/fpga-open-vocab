# /// script
# requires-python = ">=3.11"
# dependencies = ["torch", "torchvision", "numpy", "pillow", "open_clip_torch",
#                 "sentencepiece", "sentence-transformers>=6.1.0", "transformers>=5.18.0"]
# ///
"""Compare SigLIP vs EmbeddingGemma 2 on short vs long descriptive phrases.

Evaluates both the deployed int4/RGB565 C student encoder and (optionally) the
full teacher on the synthesized cross-scene (10 contrasts) and home (7 cases)
image suites using:
  1. Short phrases: the existing concise prompts (e.g. "an open hand" / "a fist")
  2. Long phrases : rich, natural-language scene descriptions (20-35 words)

Usage:
    uv run --script tools/bench_phrase_length.py \
      --siglip-run so400m-full-a05 \
      --gemma-run gemma2-full-neon-qat \
      --out bench/probe/20261226-short-vs-long/report.json
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "model"))
sys.path.insert(0, str(ROOT / "tools"))

LONG_PHRASES: dict[str, list[str]] = {
    # cross-scene (10 contrasts)
    "book": [
        "A hardcover or paperback book lying flat open with its printed pages spread wide apart so that the text inside is clearly visible.",
        "A book shut completely closed with its front cover facing upward and none of its inner pages exposed.",
    ],
    "glass": [
        "A clear drinking glass filled with amber-colored brewed tea, showing liquid inside the transparent vessel.",
        "A completely empty transparent drinking glass with no liquid, beverage, or contents inside it.",
    ],
    "laptop": [
        "A portable laptop computer opened up at an angle so that both its display screen and keyboard are exposed and ready for use.",
        "A portable laptop computer with its lid shut flat against the base, completely hiding the screen and keyboard.",
    ],
    "refrigerator": [
        "A kitchen refrigerator with its main door swung wide open, revealing the illuminated interior shelves and stored food items.",
        "A kitchen refrigerator with all of its doors firmly shut closed, showing only the smooth exterior front panel.",
    ],
    "oven": [
        "A kitchen oven with its front door pulled open downward, exposing the metal racks and dark cooking cavity inside.",
        "A kitchen oven with its front door completely shut and latched closed, showing the exterior window and handle.",
    ],
    "toilet": [
        "A bathroom toilet with its seat cover lid lifted upright against the tank, leaving the open bowl clearly visible.",
        "A bathroom toilet with its cover lid lowered flat down over the seat, completely covering the bowl.",
    ],
    "umbrella": [
        "A rain umbrella fully expanded and opened wide into a dome canopy shape, ready to shield from rain.",
        "A rain umbrella tightly folded and collapsed shut into a narrow slender cylinder with its fabric wrapped around the shaft.",
    ],
    "suitcase": [
        "A travel suitcase unzipped and opened wide into two halves, exposing the interior packing compartments.",
        "A travel suitcase zipped completely shut and closed up tightly into a single rectangular shell ready to carry.",
    ],
    "bowl": [
        "A ceramic or kitchen bowl filled with prepared food, ingredients, or a meal piled inside it.",
        "A clean, completely empty kitchen bowl with nothing inside it and its bare interior surface fully visible.",
    ],
    "bed": [
        "A messy, unmade bedroom bed with rumpled sheets, bunched-up blankets, and tossed pillows after someone just got up.",
        "A neatly made bedroom bed with smooth, tightly tucked sheets, a flat bedspread, and pillows arranged tidily at the head.",
    ],
    # home (7 cases)
    "towel": [
        "A cloth bath or hand towel neatly folded into a tidy, flat rectangular stack with crisp aligned edges.",
        "A messy, crumpled cloth towel bunched up and wrinkled in a disorganized heap on the surface.",
    ],
    "mug": [
        "A ceramic coffee mug standing upright on its flat bottom base with its open rim facing straight upward.",
        "A ceramic coffee mug tipped over and lying sideways on its curved side with its opening facing horizontally.",
    ],
    "banana": [
        "A whole unpeeled yellow banana still completely enclosed inside its intact outer skin.",
        "A partially or fully peeled banana with its yellow skin pulled back to expose the soft pale fruit inside.",
    ],
    "glasses": [
        "A pair of eyeglasses with both temple arms opened wide and extended outward, ready to be worn.",
        "A pair of eyeglasses with both temple arms folded neatly inward flat against the front lenses.",
    ],
    "tray": [
        "A small catchall tabletop tray holding a set of metal keys resting inside it.",
        "A small catchall tabletop tray holding a folded leather wallet resting inside it.",
    ],
    "plant": [
        "A healthy, vibrant potted basil plant with firm, upright bright green leaves growing vigorously.",
        "A drooping, wilted potted basil plant with limp, sagging leaves showing clear signs of dehydration.",
    ],
    "hand_control": [
        "A human hand held up with the palm facing forward and all five fingers spread straight open.",
        "A human hand tightly clenched into a closed fist with all fingers curled inward against the palm.",
    ],
}


def eval_model_on_suites(run_name: str, device: str, include_teacher: bool = False) -> dict:
    from artifacts import load_export
    from eval_embeddinggemma import dataset, home_dataset, metrics, unit
    from screen_home import build_and_verify, infer
    from spaces import resolve
    from teacher_backend import TeacherBackend

    run_dir = ROOT / "model/runs" / run_name
    export_dir = run_dir / "export"
    meta = load_export(export_dir)
    spec = meta["spec"]
    basis = (export_dir / meta["basis"]) if meta.get("basis") else None
    backend = TeacherBackend(spec, device, basis)

    build_dir = run_dir / "c-eval-phrase"
    build_dir.mkdir(exist_ok=True)
    binary = build_and_verify(build_dir, export_dir)

    suites_data = {
        "cross-scene": dataset(None),
        "home": home_dataset(),
    }

    result = {
        "run": run_name,
        "spec": spec,
        "crc32": meta.get("crc32"),
        "student_int4": {"short": {}, "long": {}},
        "teacher": {"short": {}, "long": {}} if include_teacher else None,
    }

    # Pre-encode images once per case (both student int4 and optional teacher)
    for suite_name, records in suites_data.items():
        for style in ("short", "long"):
            result["student_int4"][style][suite_name] = {}
            if include_teacher:
                result["teacher"][style][suite_name] = {}

        for case_name, paths, npos, short_prompts in records:
            images = []
            for p in paths:
                with Image.open(p) as im:
                    images.append(im.convert("RGB"))
            iv_student = unit(infer(binary, export_dir / "weights.bin", [np.asarray(im) for im in images]))
            iv_teacher = unit(backend.encode_images(images, batch=8)) if include_teacher else None

            long_prompts = LONG_PHRASES[case_name]
            for style, prompts in (("short", short_prompts), ("long", long_prompts)):
                tv = backend.encode_text(prompts)
                m_stu = metrics(iv_student, tv, npos)
                result["student_int4"][style][suite_name][case_name] = {
                    "prompts": prompts,
                    "signed_auc": m_stu["standardized"]["signed_auc"],
                    "raw_auc": m_stu["raw"]["signed_auc"],
                }
                if include_teacher:
                    m_tea = metrics(iv_teacher, tv, npos)
                    result["teacher"][style][suite_name][case_name] = {
                        "prompts": prompts,
                        "signed_auc": m_tea["standardized"]["signed_auc"],
                        "raw_auc": m_tea["raw"]["signed_auc"],
                    }

    # Compute means
    def summarize(block: dict) -> dict:
        out = {}
        for style in ("short", "long"):
            out[style] = {}
            for suite_name in ("cross-scene", "home"):
                vals = [c["signed_auc"] for c in block[style][suite_name].values()]
                out[style][suite_name] = sum(vals) / len(vals)
        return out

    result["means"] = {"student_int4": summarize(result["student_int4"])}
    if include_teacher:
        result["means"]["teacher"] = summarize(result["teacher"])
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--siglip-run", default="so400m-full-a05")
    ap.add_argument("--gemma-run", default="gemma2-full-neon-qat")
    ap.add_argument("--device", default="mps")
    ap.add_argument("--with-teacher", action="store_true", help="also score full teacher encoders")
    ap.add_argument("--out", type=Path, default=ROOT / "bench/probe/20261226-short-vs-long/report.json")
    args = ap.parse_args()

    out = args.out if args.out.is_absolute() else (ROOT / args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    print(f"Evaluating SigLIP ({args.siglip_run})...", flush=True)
    siglip_res = eval_model_on_suites(args.siglip_run, args.device, args.with_teacher)
    print(f"Evaluating Gemma ({args.gemma_run})...", flush=True)
    gemma_res = eval_model_on_suites(args.gemma_run, args.device, args.with_teacher)

    report = {"siglip": siglip_res, "gemma": gemma_res}
    out.write_text(json.dumps(report, indent=2) + "\n")

    print("\n=== SUMMARY (Mean Standardized Signed AUC) ===")
    for model_key, res in (("SigLIP", siglip_res), ("Gemma ", gemma_res)):
        m = res["means"]["student_int4"]
        print(f"{model_key} student int4 | short: cross={m['short']['cross-scene']:.4f} home={m['short']['home']:.4f} "
              f"| long: cross={m['long']['cross-scene']:.4f} home={m['long']['home']:.4f}")
        if args.with_teacher:
            mt = res["means"]["teacher"]
            print(f"{model_key} teacher      | short: cross={mt['short']['cross-scene']:.4f} home={mt['short']['home']:.4f} "
                  f"| long: cross={mt['long']['cross-scene']:.4f} home={mt['long']['home']:.4f}")
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()
