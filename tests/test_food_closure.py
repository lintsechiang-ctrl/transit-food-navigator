"""Closure detection from review text, and closure flags carried onto nearby lists."""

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


def rv(text: str, days_ago: int, rating: int = 3) -> dict:
    # publish_time only needs to sort correctly: fewer days ago = later string
    return {"text": text, "days_ago": days_ago, "rating": rating, "publish_time": f"2026-{9999 - days_ago:04d}"}


class ReviewScanTests(unittest.TestCase):
    def test_detects_closure(self) -> None:
        res = fs.scan_reviews_for_closure([rv("今天特地來吃，結果店倒了，好可惜", 12, 1), rv("湯頭不錯", 40, 5)])
        self.assertEqual(res["level"], "closed")
        self.assertEqual(res["evidence"][0]["days_ago"], 12)
        self.assertIn("店倒了", res["evidence"][0]["snippet"])

    def test_negation_is_ignored(self) -> None:
        for text in ("還沒倒閉啦，生意很好", "以為倒了結果還在營業", "並非結束營業，只是換老闆"):
            with self.subTest(text=text):
                self.assertEqual(fs.scan_reviews_for_closure([rv(text, 5)])["level"], "none")

    def test_benign_phrase_before_keyword_still_counts(self) -> None:
        res = fs.scan_reviews_for_closure([rv("沒想到竟然倒了，吃了十年", 3, 2)])
        self.assertEqual(res["level"], "closed")

    def test_ordinary_words_do_not_trigger(self) -> None:
        texts = ["老闆不小心倒了醬油", "快關門前去還是很多人", "搬到附近後常來吃"]
        self.assertEqual(fs.scan_reviews_for_closure([rv(t, 5) for t in texts])["level"], "none")

    def test_newer_clean_review_supersedes_old_flag(self) -> None:
        res = fs.scan_reviews_for_closure([rv("重新開幕了，一樣好吃", 2, 5), rv("暫停營業整修中", 60, 3)])
        self.assertEqual(res["level"], "none")
        self.assertTrue(res["superseded"])
        self.assertEqual(len(res["evidence"]), 1)

    def test_moved_and_temporary_levels(self) -> None:
        self.assertEqual(fs.scan_reviews_for_closure([rv("已經搬遷到隔壁巷子", 10)])["level"], "moved")
        self.assertEqual(fs.scan_reviews_for_closure([rv("門口貼公告暫停營業", 10)])["level"], "temporary")

    def test_old_reviews_outside_window_ignored(self) -> None:
        res = fs.scan_reviews_for_closure([rv("店倒了", fs.REVIEW_CLOSURE_WINDOW_DAYS + 30)])
        self.assertEqual(res["level"], "none")
        self.assertEqual(res["checked_reviews"], 0)


class ClosureFlagStoreTests(unittest.TestCase):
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

    def test_flag_is_attached_to_list_and_cleared(self) -> None:
        self.svc._record_closure_flag("ChIJabc123", {"level": "closed", "snippet": "店倒了"})
        listed = self.svc._with_closure_flags({"places": [{"place_id": "ChIJabc123"}, {"place_id": "ChIJzzz999"}]})
        self.assertEqual(listed["places"][0]["closure_flag"]["level"], "closed")
        self.assertNotIn("closure_flag", listed["places"][1])

        self.svc._record_closure_flag("ChIJabc123", None)  # re-analysed, no longer flagged
        listed = self.svc._with_closure_flags({"places": [{"place_id": "ChIJabc123"}]})
        self.assertNotIn("closure_flag", listed["places"][0])

    def test_flag_from_reviews_beats_ai(self) -> None:
        signal = {
            "business_status": "OPERATIONAL",
            "review_closure": {"level": "moved", "evidence": [{"keyword": "搬遷", "snippet": "已搬遷", "days_ago": 9}]},
        }
        flag = fs.FoodService._closure_flag_from_analysis(signal, {"existence_verdict": "closed_risk"})
        self.assertEqual((flag["level"], flag["source"]), ("moved", "reviews"))

    def test_ai_only_flag(self) -> None:
        signal = {"business_status": "OPERATIONAL", "review_closure": {"level": "none", "evidence": []}}
        flag = fs.FoodService._closure_flag_from_analysis(
            signal, {"existence_verdict": "closed_risk", "existence_summary": "多篇新聞指出已於上月結束營業"}
        )
        self.assertEqual((flag["level"], flag["source"]), ("closed", "ai"))
        self.assertIsNone(fs.FoodService._closure_flag_from_analysis(signal, {"existence_verdict": "verified"}))


if __name__ == "__main__":
    unittest.main()
