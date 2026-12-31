"""Host-side Gemini VLM + EmbeddingGemma dynamic semantic calibration.

Captures 128x128 camera frames ('P') and 512-d FPGA student embeddings ('V')
for two target states, asks Gemini to identify (1) concrete visual differences
visible at 128x128 and (2) shared nuisance concepts to erase, then searches for
the orthogonal erasure + text/image blend that maximizes Fisher separation SNR
on the actual FPGA student embeddings.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import ssl
import struct
import subprocess
import urllib.error
import urllib.request
import zlib
from pathlib import Path

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def decode_block_bytes(b64_lines: list[str]) -> bytes:
    return base64.b64decode("".join(b64_lines))


def decode_emb_bytes(raw: bytes) -> list[float]:
    if len(raw) != 512 * 4:
        raise ValueError(f"Expected 2048 bytes for 512 float32s, got {len(raw)}")
    return list(struct.unpack("<512f", raw))


def rgb565_to_png_bytes(raw: bytes, w: int = 128, h: int = 128,
                        hi_first: bool = True) -> bytes:
    """Decode big- or little-endian RGB565 bytes into an 8-bit RGB PNG (stdlib only)."""
    expected = w * h * 2
    if len(raw) < expected:
        raise ValueError(f"Expected at least {expected} bytes for {w}x{h} RGB565, got {len(raw)}")

    rows = bytearray()
    idx = 0
    for _y in range(h):
        rows.append(0)  # PNG filter type 0 (None)
        for _x in range(w):
            b0 = raw[idx]
            b1 = raw[idx + 1]
            idx += 2
            px = ((b0 << 8) | b1) if hi_first else ((b1 << 8) | b0)
            r5 = (px >> 11) & 0x1F
            g6 = (px >> 5) & 0x3F
            b5 = px & 0x1F
            rows.append((r5 << 3) | (r5 >> 2))
            rows.append((g6 << 2) | (g6 >> 4))
            rows.append((b5 << 3) | (b5 >> 2))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + chunk(b"IEND", b"")
    )


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _norm(v: list[float]) -> float:
    return math.sqrt(_dot(v, v))


def _normalize(v: list[float]) -> list[float]:
    n = _norm(v)
    return [x / n for x in v] if n > 1e-8 else list(v)


def erase_subspace_list(vecs: list[list[float]], nuisance: list[list[float]]) -> list[list[float]]:
    """Orthogonally project out the subspace spanned by `nuisance` and re-normalize."""
    basis: list[list[float]] = []
    for row in nuisance:
        v = [float(x) for x in row]
        for b in basis:
            c = _dot(v, b)
            v = [vi - c * bi for vi, bi in zip(v, b, strict=True)]
        n = _norm(v)
        if n > 1e-6:
            basis.append([vi / n for vi in v])

    out: list[list[float]] = []
    for row in vecs:
        v = [float(x) for x in row]
        orig = list(v)
        for b in basis:
            c = _dot(v, b)
            v = [vi - c * bi for vi, bi in zip(v, b, strict=True)]
        n = _norm(v)
        out.append([vi / n for vi in v] if n > 1e-6 else orig)
    return out


def apply_contrast_pair(q_a: list[float], q_b: list[float], alpha: float) -> tuple[list[float], list[float]]:
    if alpha <= 0.0:
        return _normalize(q_a), _normalize(q_b)
    na = _normalize([a - alpha * b for a, b in zip(q_a, q_b, strict=True)])
    nb = _normalize([b - alpha * a for a, b in zip(q_a, q_b, strict=True)])
    return na, nb


def fisher_snr(q_a: list[float], q_b: list[float],
               student_a: list[list[float]], student_b: list[list[float]]) -> tuple[float, float]:
    """Signed Fisher separation ratio along the 2-class axis d = q_a - q_b.

    Returns (snr, mean_margin). Positive margin means state A scores higher than state B.
    """
    d = [a - b for a, b in zip(q_a, q_b, strict=True)]
    sa = [_dot(d, v) for v in student_a]
    sb = [_dot(d, v) for v in student_b]
    ma = sum(sa) / len(sa)
    mb = sum(sb) / len(sb)
    va = sum((x - ma) ** 2 for x in sa) / max(1, len(sa))
    vb = sum((x - mb) ** 2 for x in sb) / max(1, len(sb))
    margin = ma - mb
    denom = math.sqrt(va + vb + 1e-6)
    return margin / denom, margin


def board_2d_snr(
    q_a: list[float],
    q_b: list[float],
    student_a: list[list[float]],
    student_b: list[list[float]],
    student_empty: list[list[float]] | None = None,
) -> tuple[float, float, float, float]:
    """Evaluate (joint_snr, snr_ab, snr_ae, snr_be) in the board's exact 2D (level, cls) space.

    When `student_empty` is provided, standardizes raw cosines against the empty
    scene (just like m9.c) and checks all three pairwise separations: A-vs-B,
    A-vs-Empty, and B-vs-Empty, preventing antipodal queries that collapse `level`
    and make one class look like the empty scene.
    """
    snr_ab, margin_ab = fisher_snr(q_a, q_b, student_a, student_b)
    if not student_empty or snr_ab <= 0:
        return snr_ab, snr_ab, snr_ab, snr_ab

    ca0 = [_dot(q_a, v) for v in student_empty]
    cb0 = [_dot(q_b, v) for v in student_empty]
    ma0 = sum(ca0) / len(ca0)
    mb0 = sum(cb0) / len(cb0)
    sa0 = math.sqrt(sum((x - ma0) ** 2 for x in ca0) / max(1, len(ca0)) + 1e-5)
    sb0 = math.sqrt(sum((x - mb0) ** 2 for x in cb0) / max(1, len(cb0)) + 1e-5)

    def to_2d(vecs: list[list[float]]) -> list[tuple[float, float]]:
        pts = []
        for v in vecs:
            za = (_dot(q_a, v) - ma0) / sa0
            zb = (_dot(q_b, v) - mb0) / sb0
            pts.append((0.5 * (za + zb), 0.5 * (za - zb)))
        return pts

    def mean_var(pts: list[tuple[float, float]]) -> tuple[float, float, float]:
        ml = sum(p[0] for p in pts) / len(pts)
        mc = sum(p[1] for p in pts) / len(pts)
        v = sum((p[0] - ml) ** 2 + (p[1] - mc) ** 2 for p in pts) / max(1, len(pts))
        return ml, mc, v

    pa, pb, pe = to_2d(student_a), to_2d(student_b), to_2d(student_empty)
    mla, mca, va = mean_var(pa)
    mlb, mcb, vb = mean_var(pb)
    mle, mce, ve = mean_var(pe)

    def pair_snr(m1, m2, v1, v2) -> float:
        dist = math.hypot(m1[0] - m2[0], m1[1] - m2[1])
        return dist / math.sqrt(v1 + v2 + 1e-4)

    snr_ae = pair_snr((mla, mca), (mle, mce), va, ve)
    snr_be = pair_snr((mlb, mcb), (mle, mce), vb, ve)
    # Require BOTH class separation AND presence separation from the empty scene.
    joint = min(snr_ab, snr_ae, snr_be) + 0.25 * snr_ab
    return joint, snr_ab, snr_ae, snr_be


def optimize_queries(
    text_diff,
    img_teacher,
    nuisance_vecs,
    nuisance_names: list[str],
    student_a,
    student_b,
    student_empty=None,
    img_empty=None,
    mode: str = "auto",
) -> dict:
    """Dynamically select the best nuisance-erased query vectors for the real FPGA embeddings.

    `mode`:
      - "text": 100% text-space queries (VLM descriptions + text nuisance erasure only).
      - "hybrid": VLM text + background-subtracted teacher image embeddings.
      - "auto": all families including background-subtracted FPGA student prototypes.
    """
    is_numpy = hasattr(text_diff, "dtype")
    t_pair = [_normalize([float(x) for x in row]) for row in text_diff]
    e_pair = ([_normalize([float(x) for x in row]) for row in img_teacher]
              if img_teacher is not None else None)
    e_empty = (_normalize([float(x) for x in img_empty])
               if img_empty is not None else None)
    n_vecs = [_normalize([float(x) for x in row]) for row in nuisance_vecs]
    n_names = list(nuisance_names)
    sa = [[float(x) for x in row] for row in student_a]
    sb = [[float(x) for x in row] for row in student_b]
    se = ([[float(x) for x in row] for row in student_empty]
          if student_empty else None)

    dim = len(t_pair[0])
    se_mean = (_normalize([sum(r[i] for r in se) / len(se) for i in range(dim)])
               if se else None)

    # In non-text modes, also allow erasing empty-scene image / FPGA embeddings directly.
    if mode != "text":
        if e_empty is not None:
            n_vecs.append(e_empty)
            n_names.append("<empty_scene_img>")
        if se_mean is not None:
            n_vecs.append(se_mean)
            n_names.append("<empty_scene_fpga>")

    # Background-subtract teacher image embeddings when empty-scene image is available.
    if e_pair is not None and e_empty is not None:
        e_pair_bgsub = [
            _normalize([ei - bg for ei, bg in zip(e_pair[k], e_empty, strict=True)])
            for k in (0, 1)
        ]
    else:
        e_pair_bgsub = e_pair

    baseline_joint, baseline_snr, _, _ = board_2d_snr(t_pair[0], t_pair[1], sa, sb, se)
    _, baseline_margin = fisher_snr(t_pair[0], t_pair[1], sa, sb)

    families: list[tuple[str, float, list[list[float]]]] = [
        ("text", 1.0, t_pair),
    ]
    if mode in ("auto", "hybrid") and e_pair_bgsub is not None:
        for name, beta in (("hybrid-75", 0.75), ("hybrid-50", 0.50),
                           ("hybrid-25", 0.25), ("image", 0.0)):
            blended = [
                _normalize([beta * ti + (1.0 - beta) * ei
                            for ti, ei in zip(t_pair[k], e_pair_bgsub[k], strict=True)])
                for k in (0, 1)
            ]
            families.append((name, beta, blended))

    # Background-subtracted FPGA student prototypes blended with VLM text.
    if mode == "auto":
        va_mean = [sum(r[i] for r in sa) / len(sa) for i in range(dim)]
        vb_mean = [sum(r[i] for r in sb) / len(sb) for i in range(dim)]
        if se is not None:
            ve_raw = [sum(r[i] for r in se) / len(se) for i in range(dim)]
            s_mean = [
                _normalize([va_mean[i] - ve_raw[i] for i in range(dim)]),
                _normalize([vb_mean[i] - ve_raw[i] for i in range(dim)]),
            ]
        else:
            s_mean = [_normalize(va_mean), _normalize(vb_mean)]
        for name, beta in (("student-50", 0.50), ("student-25", 0.25)):
            blended = [
                _normalize([beta * ti + (1.0 - beta) * si
                            for ti, si in zip(t_pair[k], s_mean[k], strict=True)])
                for k in (0, 1)
            ]
            families.append((name, beta, blended))

    best: dict | None = None
    max_erase = min(6, len(n_vecs))

    for mode, beta, base_pair in families:
        # Greedy forward selection of nuisance concepts to orthogonally erase.
        selected_idx: list[int] = []
        cur_pair = base_pair
        cur_joint, _, _, _ = board_2d_snr(cur_pair[0], cur_pair[1], sa, sb, se)

        for _ in range(max_erase):
            best_add_idx = None
            best_add_joint = cur_joint
            best_add_pair = cur_pair
            for idx in range(len(n_vecs)):
                if idx in selected_idx:
                    continue
                cand_nuisance = [n_vecs[i] for i in (*selected_idx, idx)]
                cand_pair = erase_subspace_list(base_pair, cand_nuisance)
                cand_joint, _, _, _ = board_2d_snr(cand_pair[0], cand_pair[1], sa, sb, se)
                if cand_joint > best_add_joint + max(0.02, 0.01 * abs(cur_joint)):
                    best_add_joint = cand_joint
                    best_add_idx = idx
                    best_add_pair = cand_pair
            if best_add_idx is None:
                break
            selected_idx.append(best_add_idx)
            cur_joint = best_add_joint
            cur_pair = best_add_pair

        erased_names = [n_names[i] for i in selected_idx]

        # Cap contrast at 0.50 so q_A + q_B retains presence energy (`level` axis).
        for alpha in (0.0, 0.30, 0.50):
            qa, qb = apply_contrast_pair(cur_pair[0], cur_pair[1], alpha)
            joint, snr_ab, snr_ae, snr_be = board_2d_snr(qa, qb, sa, sb, se)
            _, margin = fisher_snr(qa, qb, sa, sb)
            # Mild 15% preference for higher text weight so pure VLM text wins
            # when it already achieves strong FPGA separation.
            effective = joint * (1.0 + 0.15 * beta) if joint > 0 else joint
            if best is None or effective > best["effective"]:
                best = {
                    "vecs": [qa, qb],
                    "mode": mode,
                    "beta": beta,
                    "contrast": alpha,
                    "erased_names": erased_names,
                    "snr": snr_ab,
                    "snr_ae": snr_ae,
                    "snr_be": snr_be,
                    "joint_snr": joint,
                    "effective": effective,
                    "margin": margin,
                    "cos_ab": _dot(qa, qb),
                    "baseline_snr": baseline_snr,
                    "baseline_margin": baseline_margin,
                }

    assert best is not None
    if is_numpy:
        import numpy as np
        best["vecs"] = np.asarray(best["vecs"], dtype=np.float32)
    return best


def build_gate_and_states(
    state_vecs,
    student_a,
    student_b,
    student_empty,
) -> dict:
    """Build 1-pass (Q_GATE + 2x Q_CLASS) vectors for firmware/m9.c without second enrolment.

    1. `gate_vec` points from mean(student_empty) toward the midpoint of A and B,
       so either object opens the presence gate while the empty scene stays near z=0.
    2. `state_vecs` are projected orthogonally to the midpoint shift `m`, which
       mathematically guarantees (q_A - q_B) · (v_A - v_0) == -(q_A - q_B) · (v_B - v_0),
       centering m9.c's z[A] == z[B] decision boundary dead-center between A and B.
    """
    is_numpy = hasattr(state_vecs, "dtype")
    qa = _normalize([float(x) for x in state_vecs[0]])
    qb = _normalize([float(x) for x in state_vecs[1]])
    sa = [[float(x) for x in row] for row in student_a]
    sb = [[float(x) for x in row] for row in student_b]
    se = [[float(x) for x in row] for row in student_empty]

    dim = len(qa)

    def _mean(rows: list[list[float]]) -> list[float]:
        n = len(rows)
        return [sum(r[i] for r in rows) / n for i in range(dim)]

    va_bar = _mean(sa)
    vb_bar = _mean(sb)
    ve_bar = _mean(se)

    # Midpoint vector from empty scene to the center of A and B.
    mid_shift = [0.5 * (va_bar[i] + vb_bar[i]) - ve_bar[i] for i in range(dim)]
    gate_vec = _normalize(mid_shift)

    # Gate z-scores relative to empty scene (floor std to avoid tiny 4-frame variance blow-up).
    g_e = [_dot(gate_vec, v) for v in se]
    g_mu = sum(g_e) / len(g_e)
    g_sd = max(math.sqrt(sum((x - g_mu) ** 2 for x in g_e) / max(1, len(g_e))), 0.004)
    z_gate_a = sum((_dot(gate_vec, v) - g_mu) / g_sd for v in sa) / len(sa)
    z_gate_b = sum((_dot(gate_vec, v) - g_mu) / g_sd for v in sb) / len(sb)
    # Sweet spot for led_two(b = gate_z / gate_thr):
    # - Empty-scene jitter (z <= +1.0) -> b <= 0.18 -> gamma < 0.02 (LED off).
    # - Smaller/angled foreground state (z ~ +6..+15) -> b = 1.00 (full bright).
    gate_thr = min(max(0.18 * min(z_gate_a, z_gate_b), 3.5), 5.5)

    # Project q_A, q_B orthogonally to BOTH ve_bar (empty room) and mid_shift
    # (empty -> midpoint of A, B). This sets cos(empty, q) == 0 (eliminating
    # opposite-sign empty-room bias drift) AND centers z[A] - z[B] = 0 dead-center
    # between state A and state B.
    qa_c, qb_c = erase_subspace_list([qa, qb], [ve_bar, mid_shift])

    # Estimate z[A] - z[B] margin on A and B using empty scene stats.
    def _stats(q: list[float]) -> tuple[float, float]:
        vals = [_dot(q, v) for v in se]
        mu = sum(vals) / len(vals)
        sd = max(math.sqrt(sum((x - mu) ** 2 for x in vals) / max(1, len(vals))), 0.004)
        return mu, sd

    mu_a, sd_a = _stats(qa_c)
    mu_b, sd_b = _stats(qb_c)
    z_margin_a = sum(((_dot(qa_c, v) - mu_a) / sd_a) - ((_dot(qb_c, v) - mu_b) / sd_b) for v in sa) / len(sa)
    z_margin_b = sum(((_dot(qa_c, v) - mu_a) / sd_a) - ((_dot(qb_c, v) - mu_b) / sd_b) for v in sb) / len(sb)
    # If projecting out mid_shift flipped sign (rare), keep unprojected.
    if z_margin_a <= z_margin_b:
        qa_c, qb_c = qa, qb
        mu_a, sd_a = _stats(qa_c)
        mu_b, sd_b = _stats(qb_c)
        z_margin_a = sum(((_dot(qa_c, v) - mu_a) / sd_a) - ((_dot(qb_c, v) - mu_b) / sd_b) for v in sa) / len(sa)
        z_margin_b = sum(((_dot(qa_c, v) - mu_a) / sd_a) - ((_dot(qb_c, v) - mu_b) / sd_b) for v in sb) / len(sb)

    half_span = 0.5 * abs(z_margin_a - z_margin_b)
    state_thr = min(max(0.35 * half_span, 1.0), 6.0)

    out_states = [qa_c, qb_c]
    out_gate = gate_vec
    if is_numpy:
        import numpy as np
        out_states = np.asarray(out_states, dtype=np.float32)
        out_gate = np.asarray(out_gate, dtype=np.float32)
    return {
        "gate_vec": out_gate,
        "gate_thr": float(gate_thr),
        "state_vecs": out_states,
        "state_thr": float(state_thr),
        "z_gate_a": float(z_gate_a),
        "z_gate_b": float(z_gate_b),
        "z_margin_a": float(z_margin_a),
        "z_margin_b": float(z_margin_b),
    }


def _extract_json_obj(text: str) -> dict:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start:end + 1]
    return json.loads(text)


def _call_gemini_rest(parts: list[dict], model: str, timeout: float = 30.0) -> str:
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    use_vertex = (
        os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in ("1", "true", "yes")
        or (not api_key and bool(os.environ.get("GOOGLE_CLOUD_PROJECT")))
    )

    if use_vertex:
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
        if not project:
            raise RuntimeError("GOOGLE_CLOUD_PROJECT is required for Vertex AI")
        token = subprocess.check_output(
            ["gcloud", "auth", "print-access-token"], text=True, timeout=10
        ).strip()
        host = ("aiplatform.googleapis.com" if location == "global"
                else f"{location}-aiplatform.googleapis.com")
        url = (f"https://{host}/v1/projects/{project}/locations/{location}"
               f"/publishers/google/models/{model}:generateContent")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
    elif api_key:
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent?key={api_key}")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
    else:
        raise RuntimeError("Neither Vertex AI (GOOGLE_CLOUD_PROJECT) nor GEMINI_API_KEY is configured")

    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ssl_ctx = ssl.create_default_context()

    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["candidates"][0]["content"]["parts"][0]["text"]


def analyze_scenes_with_gemini(
    png_images_a: list[bytes],
    png_images_b: list[bytes],
    labels: list[str],
    model: str | None = None,
    png_empty: bytes | None = None,
) -> dict:
    """Ask Gemini VLM to pick the best candidate image per class and extract visual diffs + nuisances."""
    model = model or os.environ.get("CALIBRATE_GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    na, nb = len(png_images_a), len(png_images_b)
    empty_note = (
        "You are also given an EMPTY BACKGROUND image (with no object) so you can "
        "precisely identify static background elements to put in nuisance_concepts.\n"
        if png_empty is not None else ""
    )
    prompt = (
        "You are calibrating a tiny 128x128 edge vision classifier that uses "
        "cosine similarity in a 512-d multimodal embedding space.\n"
        f"Classification intention: distinguish state A ({labels[0]!r}) from state B ({labels[1]!r}).\n"
        f"You are given {na} candidate camera frames for state A (indices 0..{na - 1}) "
        f"and {nb} candidate camera frames for state B (indices 0..{nb - 1}).\n"
        f"{empty_note}\n"
        "Return ONLY a JSON object with:\n"
        f'1. "best_index_a": integer in 0..{na - 1} for the clearest, best-framed image of {labels[0]!r}.\n'
        f'2. "best_index_b": integer in 0..{nb - 1} for the clearest, best-framed image of {labels[1]!r}.\n'
        f'3. "good_indices_a": non-empty list of integers in 0..{na - 1} that cleanly show {labels[0]!r} '
        "(exclude blurry, empty, or mid-transition frames).\n"
        f'4. "good_indices_b": non-empty list of integers in 0..{nb - 1} that cleanly show {labels[1]!r} '
        "(exclude blurry, empty, or mid-transition frames).\n"
        '5. "diff_descriptions": list of 2 concrete, visually grounded English descriptions '
        "(15-28 words each) describing ONLY the foreground visual appearance at 128x128: "
        "element 0 must describe ONLY state A (do NOT mention state B), and "
        "element 1 must describe ONLY state B (do NOT mention state A).\n"
        '6. "nuisance_concepts": list of 5-8 short English noun phrases (2-5 words each) '
        "describing static background elements visible in the empty scene and elements SHARED by both states "
        "(wall, desk, lighting, shadows, human hand, shared object category).\n"
    )
    parts: list[dict] = [{"text": prompt}]
    if png_empty is not None:
        parts.append({"text": "Empty background scene (no object):"})
        parts.append({
            "inlineData": {
                "mimeType": "image/png",
                "data": base64.b64encode(png_empty).decode("ascii"),
            }
        })
    for i, png in enumerate(png_images_a):
        parts.append({"text": f"State A ({labels[0]}) candidate {i}:"})
        parts.append({
            "inlineData": {
                "mimeType": "image/png",
                "data": base64.b64encode(png).decode("ascii"),
            }
        })
    for i, png in enumerate(png_images_b):
        parts.append({"text": f"State B ({labels[1]}) candidate {i}:"})
        parts.append({
            "inlineData": {
                "mimeType": "image/png",
                "data": base64.b64encode(png).decode("ascii"),
            }
        })

    def _valid_idx(val, limit: int) -> int:
        try:
            i = int(val)
            return i if 0 <= i < limit else 0
        except (TypeError, ValueError):
            return 0

    def _valid_list(vals, limit: int, fallback_best: int) -> list[int]:
        out = []
        if isinstance(vals, list):
            for v in vals:
                try:
                    i = int(v)
                    if 0 <= i < limit and i not in out:
                        out.append(i)
                except (TypeError, ValueError):
                    pass
        return out if out else [fallback_best]

    try:
        raw_text = _call_gemini_rest(parts, model=model)
        parsed = _extract_json_obj(raw_text)
        diffs = [str(x).strip() for x in parsed.get("diff_descriptions", []) if str(x).strip()]
        nuisances = [str(x).strip() for x in parsed.get("nuisance_concepts", []) if str(x).strip()]
        best_a = _valid_idx(parsed.get("best_index_a", 0), na)
        best_b = _valid_idx(parsed.get("best_index_b", 0), nb)
        good_a = _valid_list(parsed.get("good_indices_a"), na, best_a)
        good_b = _valid_list(parsed.get("good_indices_b"), nb, best_b)
        if len(diffs) == 2:
            return {
                "best_index_a": best_a,
                "best_index_b": best_b,
                "good_indices_a": good_a,
                "good_indices_b": good_b,
                "diff_descriptions": diffs,
                "nuisance_concepts": nuisances,
                "source": f"gemini:{model}",
            }
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    else:
        err = "Gemini returned unexpected JSON shape"

    return {
        "best_index_a": 0,
        "best_index_b": 0,
        "good_indices_a": list(range(na)),
        "good_indices_b": list(range(nb)),
        "diff_descriptions": [
            f"a clear close-up photo showing {labels[0]} with distinct visual texture and shape",
            f"a clear close-up photo showing {labels[1]} with distinct visual texture and shape",
        ],
        "nuisance_concepts": [
            "a desk surface", "indoor lighting", "a shadow", "a human hand",
            "a blurred room background",
        ],
        "source": f"fallback ({err})",
    }
