# Future Improvement Ideas & Compression Feasibility Memo

*Recorded: 2026-12-30*

[← back to README](../README.md) · [architecture](architecture.md) · [teachers](teachers.md) · [fit](fit.md)

## Bottom Line

**The shipped M16 / `rtl/neon` design is already near the Pareto frontier of the $50 Forgix hardware (RP2354A + Efinix Trion T8).**
Aggressive weight-compression techniques (int2/int3 quantization, sparse FSM decoders, loop weight sharing, LFSR weight generation) are **not recommended (No-Go)** for improving latency or single-model accuracy:

- **Latency ceiling:** On the 3-bit WIDE link (`RQ=1, KPACK=1`), weight transfer (`WGT`) is only **~13% of wire time** (~25 ms at 160 MHz). `RUN` (tile compute), `ACT`, and `DRAIN` dominate. Halving weight traffic saves only **~10–15 ms**, far short of a dramatic speedup.
- **Accuracy ceiling:** Cross-scene AUC is bounded primarily by the 1.40M-parameter CNN capacity relative to the 400M–740M ViT teachers. Doubling parameters (1.4M → 2.8M) via `W4A4 + rANS` would gain only **~+0.02–0.04** in fp32 before subtracting a **-0.01–0.03** 4-bit activation penalty—likely marginal or net neutral.
- **Highest-ROI levers require zero RTL changes:** Host-side visual-detail prompt expansion (empirically **+0.03 to +0.25 AUC** in [`bench/probe/20261226-short-vs-long/`](../bench/probe/20261226-short-vs-long/report-qat.json)), RepVGG training-time re-parameterization, and ReLU6 + self-distilled QAD for int4 recovery.

---

## Hardware & Model Reality Check

Any future optimization proposal must be evaluated against these measured constraints:

| Resource / Metric | Current Measured Value | Implication for Compression Ideas |
|---|---|---|
| Model (`model/student.py`) | 1,406,368 params, 159.4M MACs, 780,720 B export (`conv0` & `head` int8, `conv1..7` int4) | Final linear layer (`256→512`) is **int8 (131 KB)**, not int4 (65.5 KB); SVD low-rank saves more Flash than int4 estimates. |
| Stage topology | `32→64(s2), 64→64, 64→128(s2), 128→128, 128→192(s2), 192→192, 192→256(s2)` | No two consecutive conv layers share the same `(cin, cout)` shape; loop weight sharing requires redesigning and re-distilling the backbone. |
| FPGA (`T8F49C2`, `RQ=1, KPACK=1`) | **6,265–6,280 / 7,384 LEs (85%)**, **21 / 24 BRAMs (87.5%)**, **8 / 8 MULTs (100%)** | Only 3 BRAMs (~1.9 KB) remain, so on-chip weight caching in BRAM is infeasible. Variable-length sparse FSM decoders risk PnR congestion and Fmax regression. |
| MCU (`RP2354A`, `forgix_neon_m9.elf`) | **510,328 B / 520 KB SRAM (`bss`)**, 2 MB internal Flash, 320 MHz OC | Only ~10 KB of SRAM is free. A 64 KB double buffer for streaming rANS requires shrinking or sharing existing scratch buffers (currently 2 × 128 KB). |
| Wire & compute (`test_gemm_plan`) | 265 ms encode (293 ms camera frame); `WGT` ≈ 13% of wire time | Compressing weights alone cannot bring the encoder to 160–200 ms; meaningful speedups must reduce `ACT`, `DRAIN`, or `RUN`. |

---

## Prioritized Improvement Candidates

Ranked by ROI (expected gain vs. implementation effort and accuracy/PnR risk):

| Rank | Technique | Primary Goal | Estimated Improvement | RTL Change | Cost / Risk & Verdict |
|---:|---|---|---|---|---|
| **1** | **Host-side prompt expansion** (short phrase → visual-detail descriptions / ensemble via LLM) | Accuracy | **+0.03 to +0.25 AUC** (measured: SigLIP home +0.250, Gemma +0.03–0.13) | None | **Trivial / Go.** Biggest empirical accuracy lever; zero device changes. |
| **2** | **Final linear (`256→512`) SVD low-rank factorization** (`r=64` or `96`) | Flash & MCU head speed | **-57 to -94 KB Flash** (`r=64`: -82 KB), 2–3× faster head, ~0 AUC loss | None | **Low / Go if Flash needed.** Simplest compression win; MCU loop change only. |
| **3** | **ReLU6 / PACT + self-distilled QAD + Cross-Layer Equalization** | Gemma int4 recovery | Recover Gemma int4 home AUC from **0.56 → ~0.72–0.77** (toward int8's 0.778) | None | **Low / Go for Gemma int4.** Targets the outlier collapse seen after 40-epoch full-data training. |
| **4** | **RepVGG structural re-parameterization + camera-domain aug** (`4:3` squash + RGB565) | Accuracy | **+0.02 to +0.05** cross-scene / live accuracy; 0 inference overhead | None | **Low-Med / Worth trying.** Training-time `1×1` + skip branches fold into existing `3×3` convs at export. |
| **5** | **4-bit activations (`W4A4`: uint4 ReLU outputs in mid/late layers)** | Latency & SRAM | **-40 to -80 ms encode** (`ACT`/`DRAIN` halved + 2× DSP packing on `int4×uint4`), **-128 KB SRAM** | Medium | **Med-High / Research.** Addresses real bottlenecks (`ACT`/`DRAIN`/`RUN`/SRAM), but A4 accuracy loss is a major risk. |
| **6** | **MCU layer-wise streaming rANS decompression** (Core 0/1 pipeline) | Flash (multi-model) | **-300 to -420 KB Flash** (780 KB → 360–480 KB), ~0 ms latency penalty if overlapped | None | **Medium / Conditional.** Only worthwhile for co-hosting multiple models (e.g., SigLIP + Gemma) in 2 MB Flash; requires freeing SRAM first. |
| **7** | **Mixed int2 / int3 quantization for late convs (`conv5..7`)** (LSQ + anti-saturation + 4-entry codebook) | Flash & minor speed | **-250 to -330 KB Flash**, **-10 to -15 ms encode** | Small-Med | **High / Defer.** `conv5..7` hold 71% of params, but 1.4M open-vocab CNN is already fragile at int4. |
| **8** | **Ternary (`{-1, 0, +1}`) multiplier-free FPGA lanes** (*TerEffic* / *TENET*-style) | Latency & Flash | **-380 to -450 KB Flash**, **-60 to -100 ms encode** (bypasses 8-MULT limit) | Large | **High / Research.** Requires full RTL rewrite and aggressive QAT; high accuracy risk. |
| **9** | **Loop weight sharing + MCU-folded FiLM** | Flash | **-150 to -250 KB Flash**, ~0 ms latency gain | None-Small | **High / No-Go.** Needs backbone redesign & full re-distillation; BRAM residency is blocked by 3-BRAM headroom. |
| **10** | **Hardware sparse FSM decoders (`2:4` / 1-bit mask) & LFSR random projections** | Flash & minor speed | -200 to -350 KB Flash, **-8 to -15 ms encode** | Med-Large | **Highest / No-Go.** Poor ROI on an 85%-full T8; LFSR only makes sense for single-task specialized derivatives. |

---

## Can `W4A4` + `rANS` Double Model Capacity for Better Accuracy?

Physically, yes—combining Rank 5 (`W4A4`) and Rank 6 (`rANS`) makes a **~2.8M-parameter student** fit within the existing 2 MB Flash and 520 KB SRAM budgets (rANS compresses ~1.5 MB of int4 weights to ~700–850 KB; uint4 activations shrink `width=1.4×` ping-pong scratch from ~358 KB to ~180 KB, leaving room for a 64 KB rANS double buffer), while `W4A4` speedup partially offsets the 2× MAC increase (~280–350 ms estimated).

However, **the expected net accuracy gain is small**:
- Scaling 1.4M → 2.8M in fp32/W4A8 on 118k COCO images is expected to add only **+0.02–0.04 cross-scene AUC** (and risks overfitting without more diverse training data).
- Subtracting the **-0.01–0.03** penalty from 4-bit activations leaves a net gain of **~0 to +0.03**, which does not justify major RTL and firmware rewrites.
- **Better use of rANS:** Co-hosting two distinct 780 KB models (e.g., SigLIP 2 and EmbeddingGemma 2) in the 2 MB Flash for instant switching without reflashing.

---

## Gated Protocol (If Any Compression Work Is Revisited Later)

Never modify RTL or firmware before passing offline gates:

1. **Stage 1 (Offline AUC Gate — zero RTL/FW changes):** Train/quantize the candidate and score on the 17 synthesized contrasts (`tools/bench_phrase_length.py`, both short and long phrases). Reject if cross-scene or home AUC drops by more than `0.02–0.03` vs. baseline.
2. **Stage 2 (FPGA PnR Gate — Efinity Docker only):** Prototype in `rtl/neon/` and compile for `T8F49C2`. Require `LE <= 6,800 (92%)`, `BRAM <= 24`, and `link_clk` Fmax drop `<= 3 MHz`.
3. **Stage 3 (MCU & Hardware Gate):** Verify `arm-none-eabi-size` `bss < 520 KB`, `2048/2048` bit-exact C tests, `tb_gemm_link_wide` bit-exact pass, and live on-board latency + enrolled scene accuracy.
