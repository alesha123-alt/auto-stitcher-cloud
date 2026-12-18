import random
import sys
import types
import unittest
from pathlib import Path

sys.modules.setdefault("gdown", types.ModuleType("gdown"))
sys.modules.setdefault("requests", types.ModuleType("requests"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import process_videos as pv


def items(*rel_ids):
    return [{"rel_id": rel_id, "local_path": Path(rel_id)} for rel_id in rel_ids]


def ids(selected):
    return [item["rel_id"] for item in selected]


class NameResolutionTests(unittest.TestCase):
    def setUp(self):
        self.outros = items(
            "metoo/a.mp4",
            "metoo-mouthwash/a.mp4", "metoo-mouthwash/b.mp4",
            "metoo-mw3/a.mp4", "metoo-mw3/b.mp4",
            "metoo-mw5/a.mp4", "metoo-mw5/b.mp4",
            "reglow-peeling/a.mp4", "reglow-serum/a.mp4",
            "root.mp4",
        )
        self.mains = items(
            "bali/b1.mp4", "bali/b2.mp4", "bali/b3.mp4",
            "bali-2/b4.mp4",
            "dubai/d1.mp4", "dubai/d2.mp4",
        )

    def test_group_metoo_all_folders(self):
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "metoo", "outro"),
            ["metoo", "metoo-mouthwash", "metoo-mw3", "metoo-mw5"],
        )

    def test_unique_token_mw5(self):
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "mw5", "outro"),
            ["metoo-mw5"],
        )

    def test_group_bali_merges_bali_2_and_specific_bali_2(self):
        self.assertEqual(
            pv.resolve_requested_folders(self.mains, "bali", "utama"),
            ["bali", "bali-2"],
        )
        self.assertEqual(
            pv.resolve_requested_folders(self.mains, "bali-2", "utama"),
            ["bali-2"],
        )

    def test_other_brand_group_and_token(self):
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "reglow", "outro"),
            ["reglow-peeling", "reglow-serum"],
        )
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "peeling", "outro"),
            ["reglow-peeling"],
        )

    def test_normalization_case_space_underscore(self):
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "Metoo MW5", "outro"),
            ["metoo-mw5"],
        )
        self.assertEqual(
            pv.resolve_requested_folders(self.outros, "metoo_mw3", "outro"),
            ["metoo-mw3"],
        )

    def test_unknown_lists_available(self):
        with self.assertRaisesRegex(ValueError, "metoo-mw5"):
            pv.resolve_requested_folders(self.outros, "tidakada", "outro")

    def test_ambiguous_token(self):
        pool = items("metoo-peeling/a.mp4", "reglow-peeling/a.mp4")
        with self.assertRaisesRegex(ValueError, "ambigu"):
            pv.resolve_requested_folders(pool, "peeling", "outro")


class MainSelectionTests(unittest.TestCase):
    def test_default_sequential_unchanged(self):
        pool = items("bali/b1.mp4", "bali/b2.mp4", "dubai/d1.mp4", "root.mp4")
        self.assertEqual(ids(pv.plan_main_selection(pool, 3)), ids(pool[:3]))

    def test_utama_bali_group_only(self):
        pool = items(
            "bali/b1.mp4", "bali/b2.mp4", "bali-2/b3.mp4",
            "dubai/d1.mp4",
        )
        selected = pv.plan_main_selection(pool, 3, request="bali")
        self.assertEqual(
            ids(selected), ["bali/b1.mp4", "bali-2/b3.mp4", "bali/b2.mp4"]
        )

    def test_utama_campur_bali3_dubai2_request5(self):
        pool = items(
            "bali/b1.mp4", "bali/b2.mp4", "bali/b3.mp4",
            "dubai/d1.mp4", "dubai/d2.mp4",
        )
        self.assertEqual(
            ids(pv.plan_main_selection(pool, 5, request="campur")),
            ["bali/b1.mp4", "dubai/d1.mp4", "bali/b2.mp4",
             "dubai/d2.mp4", "bali/b3.mp4"],
        )

    def test_utama_campur_opening_shifts_with_used_count(self):
        pool = items(
            "bali/b1.mp4", "bali/b2.mp4", "dubai/d1.mp4", "dubai/d2.mp4"
        )
        self.assertEqual(
            ids(pv.plan_main_selection(pool, 2, request="campur", used_count=1)),
            ["dubai/d1.mp4", "bali/b1.mp4"],
        )

    def test_shortfall_no_borrow_other_theme_no_duplicate(self):
        pool = items("bali/b1.mp4", "dubai/d1.mp4", "dubai/d2.mp4")
        selected = pv.plan_main_selection(pool, 6, request="bali")
        self.assertEqual(ids(selected), ["bali/b1.mp4"])

    def test_single_theme_campur_like_sequential(self):
        pool = items("bali/b1.mp4", "bali/b2.mp4", "bali/b3.mp4")
        self.assertEqual(
            ids(pv.plan_main_selection(pool, 2, request="campur")),
            ["bali/b1.mp4", "bali/b2.mp4"],
        )

    def test_nested_batch_inside_theme_not_own_theme(self):
        pool = items(
            "bali/batch-1/b1.mp4", "bali/batch-2/b2.mp4",
            "dubai/d1.mp4", "dubai/d2.mp4",
        )
        self.assertEqual(
            ids(pv.plan_main_selection(pool, 4, request="campur")),
            ["bali/batch-1/b1.mp4", "dubai/d1.mp4",
             "bali/batch-2/b2.mp4", "dubai/d2.mp4"],
        )
        self.assertEqual(
            pv.main_theme_name(pool[0]), "bali"
        )

    def test_exhausted_theme_is_empty_not_unknown(self):
        all_pool = items("bali/b1.mp4", "dubai/d1.mp4")
        unused = items("dubai/d1.mp4")
        self.assertEqual(
            pv.plan_main_selection(
                unused, 6, request="bali", all_videos=all_pool
            ),
            [],
        )

    def test_unknown_main_request_raises_with_available(self):
        pool = items("bali/b1.mp4")
        with self.assertRaisesRegex(ValueError, "bali"):
            pv.plan_main_selection(pool, 1, request="jakarta")


class OutroGroupTests(unittest.TestCase):
    def setUp(self):
        random.seed(20261218)
        self.pool = items(
            "metoo/a.mp4", "metoo/b.mp4",
            "metoo-mouthwash/a.mp4", "metoo-mouthwash/b.mp4",
            "metoo-mw3/a.mp4", "metoo-mw3/b.mp4",
            "metoo-mw5/a.mp4", "metoo-mw5/b.mp4",
            "reglow-peeling/a.mp4", "reglow-serum/a.mp4",
            "root.mp4",
        )

    def test_outro_metoo_group_rotates_evenly(self):
        planned = pv.plan_outro_selection(
            self.pool, 8, request="metoo", prev_outro_id="metoo-mw5/a.mp4"
        )
        products = [pv.outro_product_name(o) for o in planned]
        self.assertEqual(
            products,
            ["metoo", "metoo-mouthwash", "metoo-mw3", "metoo-mw5"] * 2,
        )
        self.assertEqual(len({o["rel_id"] for o in planned}), 8)

    def test_outro_mw5_token_specific(self):
        planned = pv.plan_outro_selection(self.pool, 2, request="mw5")
        self.assertTrue(
            all(o["rel_id"].startswith("metoo-mw5/") for o in planned)
        )

    def test_outro_reglow_group_and_peeling_specific(self):
        planned = pv.plan_outro_selection(
            self.pool, 4, request="reglow",
            prev_outro_id="reglow-serum/a.mp4",
        )
        self.assertEqual(
            [pv.outro_product_name(o) for o in planned],
            ["reglow-peeling", "reglow-serum"] * 2,
        )
        planned = pv.plan_outro_selection(self.pool, 1, request="peeling")
        self.assertEqual(planned[0]["rel_id"], "reglow-peeling/a.mp4")

    def test_outro_campur_still_all_products(self):
        planned = pv.plan_outro_selection(
            self.pool, 6, request="campur", prev_outro_id="root.mp4"
        )
        products = [pv.outro_product_name(o) for o in planned]
        self.assertNotIn("", products)
        self.assertEqual(len(set(products)), 6)

    def test_outro_default_random_batch_unique(self):
        planned = pv.plan_outro_selection(self.pool, 6)
        self.assertEqual(len({o["rel_id"] for o in planned}), 6)

    def test_outro_exact_file_request_still_works(self):
        planned = pv.plan_outro_selection(
            self.pool, 1, request="metoo-mw5/a.mp4"
        )
        self.assertEqual(planned[0]["rel_id"], "metoo-mw5/a.mp4")

    def test_full_labels(self):
        self.assertEqual(
            pv.outro_product_label({"rel_id": "metoo-mw5/a.mp4"}),
            "METOO-MW5",
        )
        self.assertEqual(
            pv.main_theme_label({"rel_id": "bali/batch-1/a.mp4"}), "BALI"
        )


class OutputNamingTests(unittest.TestCase):
    def test_coded_name_without_main_request_unchanged(self):
        path = pv.build_output_path(
            {"rel_id": "bali/b1.mp4"}, {"rel_id": "metoo/a.mp4"},
            1, "20261218_101500", file_code="INF-A", main_request="",
        )
        self.assertEqual(path.name, "INF-A_METOO_20261218_101500_01.mp4")

    def test_coded_name_with_main_request_labels_after_stamp(self):
        path = pv.build_output_path(
            {"rel_id": "bali/batch-1/b1.mp4"},
            {"rel_id": "metoo-mw5/a.mp4"},
            1, "20261218_101500", file_code="INF-A",
            main_request="campur",
        )
        self.assertEqual(
            path.name, "INF-A_20261218_101500_01_BALI-METOO-MW5.mp4"
        )

    def test_coded_sort_order_preserved_across_labels(self):
        names = [
            pv.build_output_path(
                {"rel_id": theme}, {"rel_id": outro}, idx,
                "20261218_101500", file_code="INF-A",
                main_request="campur",
            ).name
            for idx, (theme, outro) in enumerate(
                [("dubai/d1.mp4", "metoo-mw5/a.mp4"),
                 ("bali/b1.mp4", "metoo-mouthwash/a.mp4")],
                start=1,
            )
        ]
        self.assertEqual(sorted(names), names)


if __name__ == "__main__":
    unittest.main()
