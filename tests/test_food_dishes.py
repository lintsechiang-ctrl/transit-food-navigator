"""List-card dish/price summaries reused from earlier AI analyses (no new API calls)."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.services.food_service as fs  # noqa: E402

AI = {
    "existence_verdict": "verified",
    "price_range_twd": "約 NT$150–300 / 人",
    "recommended_dishes": [
        {"name": "紅燒牛肉麵", "price_hint": "約 NT$180"},
        {"name": "滷味拼盤", "price_hint": ""},
        {"name": "酸辣湯餃", "price_hint": "NT$90"},
        {"name": "第四道不會顯示", "price_hint": ""},
    ],
}


class PriceParseTests(unittest.TestCase):
    def test_ranges(self) -> None:
        cases = {
            "約 NT$150–300 / 人": (150, 300),
            "NT$1,200-1,800": (1200, 1800),
            "每人約 NT$450": (450, 450),
            "2–3 人分享約 NT$600～800": (600, 800),  # skips the "2–3 人" head-count
            "約百元內": (None, None),
            "": (None, None),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(fs._parse_twd_range(text), expected)


class DishNoteTests(unittest.TestCase):
    def test_note_keeps_top_three_and_price(self) -> None:
        note = fs.dish_note_from_analysis(AI)
        self.assertEqual([d["name"] for d in note["dishes"]], ["紅燒牛肉麵", "滷味拼盤", "酸辣湯餃"])
        self.assertEqual((note["price_from"], note["price_to"]), (150, 300))

    def test_empty_analysis_gives_no_note(self) -> None:
        self.assertIsNone(fs.dish_note_from_analysis(None))
        self.assertIsNone(fs.dish_note_from_analysis({"recommended_dishes": [], "price_range_twd": "請參考菜單"}))


class DishEvidenceTests(unittest.TestCase):
    MATERIALS = {"R1": "牛肉麵湯頭很棒", "R2": "The beef noodle was great", "A1": "必吃紅燒牛肉麵與滷味"}

    def test_counts_only_real_supporting_sources(self) -> None:
        raw = [
            {"name": "滷味", "evidence": ["A1", "R1", "R9"]},  # R1 never mentions it, R9 does not exist
            {"name": "紅燒牛肉麵", "evidence": ["R1", "[r2]", "A1", "A1"]},
            {"name": "不存在的菜", "evidence": []},
            "bad",
        ]
        out = fs._clean_dishes(raw, self.MATERIALS)
        self.assertEqual([d["name"] for d in out], ["紅燒牛肉麵", "滷味", "不存在的菜"])
        self.assertEqual([(d["review_mentions"], d["article_mentions"]) for d in out], [(2, 1), (0, 1), (0, 0)])
        note = fs.dish_note_from_analysis({"recommended_dishes": out})
        self.assertEqual([(d["name"], d["mentions"]) for d in note["dishes"]], [("紅燒牛肉麵", 3), ("滷味", 1)])

    def test_no_usable_citations_claims_nothing(self) -> None:
        out = fs._clean_dishes([{"name": "牛肉麵"}, {"name": "滷味", "evidence": "R1"}], self.MATERIALS)
        self.assertTrue(all("review_mentions" not in d for d in out))
        self.assertEqual(fs._clean_dishes(None), [])


class DishNoteStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        self._p_get = mock.patch.object(fs.cache_store, "get", side_effect=lambda k: self.store.get(k))
        self._p_set = mock.patch.object(
            fs.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)
        )
        self._p_get.start()
        self._p_set.start()
        self.svc = fs.FoodService()

    def tearDown(self) -> None:
        self._p_get.stop()
        self._p_set.stop()

    def test_list_gets_dish_note_and_closure_flag(self) -> None:
        self.svc._record_dish_note("ChIJaaa111", AI)
        self.svc._record_closure_flag("ChIJaaa111", {"level": "moved", "snippet": "已搬遷"})
        out = self.svc._with_place_notes({"places": [{"place_id": "ChIJaaa111"}, {"place_id": None}]})
        first = out["places"][0]
        self.assertEqual(first["dish_note"]["dishes"][0]["name"], "紅燒牛肉麵")
        self.assertEqual(first["closure_flag"]["level"], "moved")
        self.assertNotIn("dish_note", out["places"][1])

    def test_failed_reanalysis_keeps_previous_note(self) -> None:
        self.svc._record_dish_note("ChIJaaa111", AI)
        self.svc._record_dish_note("ChIJaaa111", None)  # e.g. Gemini errored this time
        out = self.svc._with_place_notes({"places": [{"place_id": "ChIJaaa111"}]})
        self.assertIn("dish_note", out["places"][0])

    def test_cached_analysis_backfills_note(self) -> None:
        self.store[f"{fs.FOOD_ANALYSIS_CACHE_PREFIX}ChIJbbb222"] = {"ai_analysis": AI, "analyzed_at": 1}
        res = self.svc.analyze_place(place_id="ChIJbbb222", name="測試店")
        self.assertTrue(res["cached"])
        self.assertEqual(res["dish_note"]["price_from"], 150)
        self.assertIn("ChIJbbb222", self.store[fs.DISH_NOTES_CACHE_KEY])


if __name__ == "__main__":
    unittest.main()
