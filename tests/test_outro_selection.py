import random
import sys
import types
import unittest
from pathlib import Path

sys.modules.setdefault("gdown", types.ModuleType("gdown"))
sys.modules.setdefault("requests", types.ModuleType("requests"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import process_videos as pv


def outros(*rel_ids):
    return [{"rel_id": rel_id, "local_path": Path(rel_id)} for rel_id in rel_ids]


class OutroSelectionTests(unittest.TestCase):
    def setUp(self):
        random.seed(20261218)
        self.pool = outros(
            "metoo/a.mp4", "metoo/b.mp4", "metoo/c.mp4",
            "merek-b/a.mp4", "merek-b/b.mp4",
            "merek-c/a.mp4",
            "root.mp4",
        )

    def test_no_request_batch_unique_until_pool_exhausted(self):
        planned = pv.plan_outro_selection(self.pool, 7)
        self.assertEqual(len({o["rel_id"] for o in planned}), 7)

    def test_requested_subfolder_only_and_reuse_after_exhausted(self):
        planned = pv.plan_outro_selection(self.pool, 6, request="metoo")
        ids = [o["rel_id"] for o in planned]
        self.assertTrue(all(i.startswith("metoo/") for i in ids))
        self.assertEqual(len(set(ids[:3])), 3)
        self.assertEqual(len(set(ids[3:])), 3)
        self.assertNotEqual(ids[2], ids[3])

    def test_campur_rotates_products_and_ignores_root(self):
        planned = pv.plan_outro_selection(
            self.pool, 6, request="campur", prev_outro_id="metoo/a.mp4"
        )
        products = [pv.outro_product_name(o) for o in planned]
        self.assertEqual(
            products,
            ["merek-b", "merek-c", "metoo", "merek-b", "merek-c", "metoo"],
        )

    def test_request_matching_is_case_and_separator_tolerant(self):
        planned = pv.plan_outro_selection(self.pool, 2, request="Merek B")
        self.assertTrue(
            all(o["rel_id"].startswith("merek-b/") for o in planned)
        )

    def test_unknown_request_lists_available_products(self):
        with self.assertRaisesRegex(ValueError, "metoo"):
            pv.plan_outro_selection(self.pool, 1, request="tidakada")

    def test_product_label(self):
        self.assertEqual(
            pv.outro_product_label({"rel_id": "merek b/a.mp4"}), "MEREK-B"
        )
        self.assertEqual(pv.outro_product_label({"rel_id": "root.mp4"}), "")

    def test_cut_memory_forces_different_start_and_duration(self):
        for _ in range(50):
            start, duration = pv.pick_outro_clip(
                15.0,
                same_as_prev=True,
                prev_start=2.0,
                prev_duration=4.0,
                range_low=3.0,
                range_high=5.0,
            )
            self.assertGreaterEqual(abs(start - 2.0), 1.0)
            self.assertGreaterEqual(abs(duration - 4.0), 0.5)


if __name__ == "__main__":
    unittest.main()
