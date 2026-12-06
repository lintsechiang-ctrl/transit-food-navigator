"""Free web search (Exa -> Tavily) used by the AI food analysis. No real network calls."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend.services.search_service as ss  # noqa: E402


def _resp(status: int, payload: dict):
    class _R:
        status_code = status

        def raise_for_status(self) -> None:
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")

        def json(self) -> dict:
            return payload

    return _R()


EXA_OK = {"results": [
    {"title": "【測試資料】巷口早餐", "url": "https://abc.pixnet.net/blog/1", "publishedDate": "2026-10-05T00:00:00Z", "highlights": ["蛋餅", "酥脆"]},
    {"title": "【測試資料】巷口早餐 2", "url": "https://ifoodie.tw/post/2", "highlights": ["奶茶"]},
]}
EXA_ONE = {"results": [{"title": "【測試資料】巷口早餐", "url": "https://www.ptt.cc/bbs/Food/1.html", "highlights": ["蛋餅"]}]}
EXA_WIDE = {"results": [
    {"title": "dup", "url": "https://www.ptt.cc/bbs/Food/1.html", "highlights": ["蛋餅"]},
    {"title": "【測試資料】部落格", "url": "https://www.example.com/x", "highlights": ["鍋貼"]},
]}
TAVILY_OK = {"results": [{"title": "【測試資料】巷口早餐 T", "url": "https://example.com/t", "content": "鍋貼好吃"}]}


class SearchServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        ss._down_until.clear()
        self.patches = [
            mock.patch.object(ss.config, "EXA_API_KEY", "exa-key"),
            mock.patch.object(ss.config, "TAVILY_API_KEY", "tv-key"),
            mock.patch.object(ss.cache_store, "get", return_value=None),
            mock.patch.object(ss.cache_store, "set"),
            mock.patch.object(ss.exa_budget, "try_consume", return_value=True),
            mock.patch.object(ss.tavily_budget, "try_consume", return_value=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        ss._down_until.clear()

    def test_query_uses_district(self) -> None:
        self.assertEqual(ss.build_query("巷口早餐", "台北市萬華區測試路 1 號"), "巷口早餐 台北市萬華區 食記 必點")

    def test_exa_first(self) -> None:
        with mock.patch.object(ss.requests, "post", return_value=_resp(200, EXA_OK)) as post:
            articles, provider = ss.search_food_articles("巷口早餐", "測試路 1 號")
        self.assertEqual(provider, "exa")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(articles[0]["snippet"], "蛋餅 酥脆")
        self.assertEqual(articles[0]["published"], "2026-10-05")
        self.assertEqual([a["site"] for a in articles], ["痞客邦", "愛食記"])
        self.assertIn("ifoodie.tw", post.call_args.kwargs["json"]["includeDomains"])

    def test_few_platform_hits_widen_once_without_duplicates(self) -> None:
        with mock.patch.object(ss.requests, "post", side_effect=[_resp(200, EXA_ONE), _resp(200, EXA_WIDE)]) as post:
            articles, _ = ss.search_food_articles("巷口早餐", "")
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("includeDomains", post.call_args.kwargs["json"])
        self.assertEqual([a["site"] for a in articles], ["PTT", "example.com"])

    def test_exa_failure_falls_back_to_tavily_and_cools_down(self) -> None:
        responses = [_resp(402, {}), _resp(200, TAVILY_OK), _resp(200, {"results": []})]
        with mock.patch.object(ss.requests, "post", side_effect=responses) as post:
            articles, provider = ss.search_food_articles("巷口早餐", "")
        self.assertEqual(provider, "tavily")
        self.assertEqual(post.call_count, 3)  # Exa fails; Tavily platforms-only, then wider
        self.assertIn("include_domains", post.call_args_list[1].kwargs["json"])
        self.assertIn("exa", ss._down_until)

    def test_spent_budget_skips_provider(self) -> None:
        with (
            mock.patch.object(ss.exa_budget, "try_consume", return_value=False),
            mock.patch.object(ss.requests, "post", return_value=_resp(200, TAVILY_OK)) as post,
        ):
            _, provider = ss.search_food_articles("巷口早餐", "")
        self.assertEqual(provider, "tavily")
        self.assertIn("tavily", post.call_args.args[0])

    def test_everything_spent_returns_empty_without_calls(self) -> None:
        with (
            mock.patch.object(ss.exa_budget, "try_consume", return_value=False),
            mock.patch.object(ss.tavily_budget, "try_consume", return_value=False),
            mock.patch.object(ss.requests, "post") as post,
        ):
            self.assertEqual(ss.search_food_articles("巷口早餐", ""), ([], None))
        post.assert_not_called()

    def test_nothing_found_is_remembered(self) -> None:
        with mock.patch.object(ss.requests, "post", return_value=_resp(200, {"results": []})):
            self.assertEqual(ss.search_food_articles("冷門小店", ""), ([], None))
        args = ss.cache_store.set.call_args.args
        self.assertEqual(args[1], {"articles": [], "provider": None})
        self.assertEqual(args[2], ss.EMPTY_CACHE_SECONDS)

    def test_cached_result_uses_no_budget(self) -> None:
        cached = {"articles": [{"title": "x", "url": "https://example.com", "published": "", "snippet": "y"}], "provider": "exa"}
        with (
            mock.patch.object(ss.cache_store, "get", return_value=cached),
            mock.patch.object(ss.exa_budget, "try_consume") as consume,
            mock.patch.object(ss.requests, "post") as post,
        ):
            articles, provider = ss.search_food_articles("巷口早餐", "")
        self.assertEqual(provider, "exa")
        self.assertEqual(len(articles), 1)
        consume.assert_not_called()
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
