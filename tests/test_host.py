"""Host regressions that need neither hardware nor a downloaded teacher."""

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))
sys.path.insert(0, str(ROOT / "model"))

import demo
import spot
import watch
from artifacts import bundle_basis, load_export
from teacher_backend import GEMMA_SPEC, identity


class ExportTests(unittest.TestCase):
    def test_shipped_export_without_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "export"
            shutil.copytree(ROOT / "model/runs/so400m-full-a05/export", bundle)
            meta = load_export(bundle)
            self.assertEqual(meta["basis_path"].parent, bundle)
            meta["basis_path"].write_bytes(b"wrong projection")
            with self.assertRaisesRegex(SystemExit, "basis_sha256"):
                load_export(bundle)

    def test_export_copies_and_hashes_basis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original.npz"
            source.write_bytes(b"frozen projection")
            bundle = root / "export"
            bundle.mkdir()
            meta = {"run": "test", **bundle_basis(source, bundle)}
            (bundle / "export.json").write_text(json.dumps(meta))
            source.unlink()
            self.assertEqual(load_export(bundle)["basis_path"].read_bytes(),
                             b"frozen projection")
            (bundle / meta["basis"]).unlink()
            with self.assertRaisesRegex(SystemExit, "not found"):
                load_export(bundle)

    def test_gemma_export_is_portable_and_rejects_wrong_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = {"run": "gemma-test", "spec": GEMMA_SPEC, "basis": None,
                    "embed_dim": 512, "space_id": identity(GEMMA_SPEC)["space_id"]}
            side = root / "export.json"
            side.write_text(json.dumps(meta))
            self.assertIsNone(load_export(root)["basis_path"])
            for change in ({"space_id": "wrong"}, {"embed_dim": 768},
                           {"space_id": None}, {"basis": "siglip.npz"}):
                side.write_text(json.dumps(meta | change))
                with self.assertRaises(SystemExit):
                    load_export(root)

    def test_optional_demo_exports_match_their_crc_and_space(self):
        for backend in ("siglip", "gemma"):
            with self.subTest(backend=backend):
                directory = ROOT / f"model/runs/compare43-{backend}-s30k-seed0/export"
                meta = load_export(directory)
                weights = (directory / "weights.bin").read_bytes()
                self.assertEqual(len(weights), meta["bytes"])
                self.assertEqual(f"0x{zlib.crc32(weights):08X}", meta["crc32"])
                self.assertEqual(meta["wbits"], 4)
                self.assertEqual(meta["embed_dim"], 512)

    def test_unprojected_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            (bundle / "export.json").write_text(json.dumps(bundle_basis(None, bundle)))
            self.assertIsNone(load_export(bundle)["basis_path"])


class QueryNameTests(unittest.TestCase):
    def test_wire_name_matches_enrolment_receipt(self):
        for phrase in ("a book", "a" * 24, "a" * 22 + "é", "a" * 21 + "é",
                       "開いている日本語の本", "📚" * 6):
            with self.subTest(phrase=phrase):
                vec = MagicMock()
                vec.astype.return_value.tobytes.return_value = bytes(512 * 4)
                vecs = MagicMock()
                vecs.shape = (1, 512)
                vecs.__iter__.return_value = iter([vec])
                body = demo.pack_queries([phrase], vecs, [(1.0, 0.0, 1.0)])
                slot = body[16:40]
                self.assertEqual(slot[-1], 0)
                name = slot.split(b"\0", 1)[0].decode("utf-8", "strict")
                self.assertEqual(name, spot.board_name(phrase))
                receipt = f"enrol     : {name}, level +0.12, scatter 0.66 (20 frames, visit 1 of 2)"
                self.assertEqual(spot.ENROL_ONE.match(receipt).group(1), name)


class WatchTests(unittest.TestCase):
    def test_restart_requires_fresh_consecutive_frames(self):
        args = SimpleNamespace(confirm=5, floor=0.0, queries=["book"],
                               on_change=None, port=None, restart=True,
                               restart_wait=0.0)
        calls = 0

        def run_once(_args, _queries, _sched, debounce, _sink):
            nonlocal calls
            calls += 1
            for _ in range(4):
                self.assertIsNone(debounce.push("book", 1.0))
            if calls == 1:
                return 1, None
            self.assertEqual(debounce.push("book", 1.0)[:2], ("book", None))
            raise KeyboardInterrupt

        with patch.object(watch, "run_once", side_effect=run_once), \
             patch.object(watch, "bootsel_note", return_value=None), \
             patch.object(watch.time, "sleep"), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(watch.supervise(args, [], None), 0)
        self.assertEqual(calls, 2)


class SpotLabelAndExpandTests(unittest.TestCase):
    def test_long_shared_prefix_sentences_get_distinct_labels(self):
        p1 = "A refrigerator vegetable drawer packed full of fresh tomatoes"
        p2 = "A refrigerator vegetable drawer completely empty and needing restock"
        labels, override = spot.make_labels([p1, p2])
        self.assertTrue(override)
        self.assertEqual(len(set(labels)), 2)
        for lb in labels:
            self.assertLessEqual(len(lb.encode("utf-8")), 23)

    def test_explicit_labels_override(self):
        labels, override = spot.make_labels(["long phrase one", "long phrase two"],
                                            explicit=["on", "off"])
        self.assertTrue(override)
        self.assertEqual(labels, ["on", "off"])

    def test_offline_expand_fallback(self):
        with patch.dict("os.environ", {}, clear=True):
            expanded, src = spot.expand_phrases(["lava lamp on", "lava lamp off"])
        self.assertEqual(src, "offline-template")
        self.assertEqual(len(expanded), 2)
        self.assertIn("lava lamp on", expanded[0])
        self.assertIn("lava lamp off", expanded[1])

    def test_erase_subspace_makes_queries_orthogonal_to_nuisance(self):
        import math
        nuis = [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]]
        q = [[0.8, 0.5, 0.3, 0.1], [0.8, 0.5, -0.3, 0.1]]
        erased = demo.erase_subspace(q, nuis)
        for v in erased:
            self.assertAlmostEqual(math.sqrt(sum(x * x for x in v)), 1.0, places=5)
            for n in nuis:
                self.assertLess(abs(sum(x * y for x, y in zip(v, n))), 1e-5)

    def test_calibrate_rgb565_and_emb_decode(self):
        import struct
        import calibrate
        raw_img = bytes([0xF8, 0x00] * 4)  # 2x2 pure red in RGB565 hi-first
        png = calibrate.rgb565_to_png_bytes(raw_img, w=2, h=2, hi_first=True)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        raw_emb = struct.pack("<512f", *[float(i) for i in range(512)])
        vec = calibrate.decode_emb_bytes(raw_emb)
        self.assertEqual(len(vec), 512)
        self.assertAlmostEqual(vec[10], 10.0, places=5)

    def test_calibrate_optimize_queries_erases_noisy_nuisance(self):
        import calibrate
        # Dim 0 = huge noisy nuisance (fluctuates wildly within both A and B)
        # Dim 1 = true semantic signal (+1 for A, -1 for B)
        # Dim 2 = shared book constant
        text_diff = [
            [0.7, 0.2, 0.7, 0.0],
            [0.7, -0.2, 0.7, 0.0],
        ]
        nuisances = [
            [1.0, 0.0, 0.0, 0.0],  # noisy lighting/hand -> should be erased!
            [0.0, 1.0, 0.0, 0.0],  # target signal itself -> must NOT be erased!
            [0.0, 0.0, 1.0, 0.0],  # shared object -> safe to erase
        ]
        student_a = [
            [0.8, 0.4, 0.5, 0.0],
            [-0.8, 0.4, 0.5, 0.0],
            [0.4, 0.35, 0.5, 0.0],
            [-0.4, 0.45, 0.5, 0.0],
        ]
        student_b = [
            [0.8, -0.4, 0.5, 0.0],
            [-0.8, -0.4, 0.5, 0.0],
            [0.4, -0.35, 0.5, 0.0],
            [-0.4, -0.45, 0.5, 0.0],
        ]
        res = calibrate.optimize_queries(
            text_diff=text_diff,
            img_teacher=None,
            nuisance_vecs=nuisances,
            nuisance_names=["noisy_hand", "target_signal", "shared_book"],
            student_a=student_a,
            student_b=student_b,
        )
        self.assertGreater(res["snr"], res["baseline_snr"])
        self.assertNotIn("target_signal", res["erased_names"])

    def test_build_gate_and_states_centers_decision_boundary(self):
        import calibrate
        # Empty at [1, 0, 0, 0]; A at [0.2, 0.9, 0.3, 0]; B at [0.2, 0.9, -0.3, 0]
        # Notice both A and B shift strongly in dim 1 relative to Empty, while dim 2 distinguishes A vs B.
        empty = [[1.0, 0.0, 0.0, 0.0], [0.99, 0.01, 0.0, 0.0], [0.99, -0.01, 0.0, 0.0]]
        sa = [[0.2, 0.9, 0.3, 0.0], [0.21, 0.89, 0.31, 0.0]]
        sb = [[0.2, 0.9, -0.3, 0.0], [0.21, 0.89, -0.31, 0.0]]
        # Asymmetric raw queries biased toward dim 1
        raw_q = [[0.0, 0.8, 0.6, 0.0], [0.0, 0.4, -0.6, 0.0]]
        gs = calibrate.build_gate_and_states(raw_q, sa, sb, empty)
        self.assertGreater(gs["z_gate_a"], gs["gate_thr"])
        self.assertGreater(gs["z_gate_b"], gs["gate_thr"])
        # Decision boundary must be centered: A positive, B negative!
        self.assertGreater(gs["z_margin_a"], 0.0)
        self.assertLess(gs["z_margin_b"], 0.0)

    def test_apply_text_mapper_zero_residual_is_identity(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed in stdlib test env")
        mapper = {
            "ln_w": np.ones(4, dtype=np.float32),
            "ln_b": np.zeros(4, dtype=np.float32),
            "fc1_w": np.ones((8, 4), dtype=np.float32) * 0.1,
            "fc1_b": np.zeros(8, dtype=np.float32),
            "fc2_w": np.zeros((4, 8), dtype=np.float32),
            "fc2_b": np.zeros(4, dtype=np.float32),
        }
        v = np.array([[0.6, 0.8, 0.0, 0.0]], dtype=np.float32)
        out = demo.apply_text_mapper(v, mapper)
        self.assertEqual(out.shape, (1, 4))
        self.assertTrue(np.allclose(out, v, atol=1e-5))


if __name__ == "__main__":
    unittest.main()
