"""Google Places list fields: weekly hours, open-now recompute, price numbers, mode field mask."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.services.food_service as fs  # noqa: E402

# 11:00-21:00 every day (Google day 0 = Sunday)
DAILY_11_21 = {
    "periods": [
        {"open": {"day": d, "hour": 11, "minute": 0}, "close": {"day": d, "hour": 21, "minute": 0}}
        for d in range(7)
    ]
}
# Saturday 18:00 -> Sunday 02:00 (wraps the end of the week)
SAT_LATE = {"periods": [{"open": {"day": 6, "hour": 18, "minute": 0}, "close": {"day": 0, "hour": 2, "minute": 0}}]}
ALWAYS = {"periods": [{"open": {"day": 0, "hour": 0, "minute": 0}}]}


def mow(day: int, hour: int, minute: int = 0) -> int:
    return day * 1440 + hour * 60 + minute


class WeeklyHoursTests(unittest.TestCase):
    def test_daily_hours(self) -> None:
        hours = fs._normalize_weekly_hours(DAILY_11_21)
        self.assertTrue(fs.is_open_at(hours, mow(3, 12)))
        self.assertFalse(fs.is_open_at(hours, mow(3, 21)))
        self.assertFalse(fs.is_open_at(hours, mow(3, 10, 59)))

    def test_period_wrapping_past_saturday(self) -> None:
        hours = fs._normalize_weekly_hours(SAT_LATE)
        self.assertTrue(fs.is_open_at(hours, mow(6, 23)))
        self.assertTrue(fs.is_open_at(hours, mow(0, 1, 30)))  # Sunday 01:30
        self.assertFalse(fs.is_open_at(hours, mow(0, 3)))

    def test_always_open_and_unknown(self) -> None:
        self.assertTrue(fs.is_open_at(fs._normalize_weekly_hours(ALWAYS), mow(2, 4)))
        self.assertIsNone(fs._normalize_weekly_hours(None))
        self.assertIsNone(fs.is_open_at(None, mow(2, 4)))

    def test_taipei_minute_of_week(self) -> None:
        # 2026-12-01 is a Tuesday; 04:30 UTC = 12:30 in Taipei
        dt = datetime.fromisoformat("2026-12-01T04:30:00+00:00")
        self.assertEqual(fs._taipei_minute_of_week(dt), mow(2, 12, 30))


class PriceTests(unittest.TestCase):
    def test_price_range_and_level(self) -> None:
        place = {
            "priceLevel": "PRICE_LEVEL_MODERATE",
            "priceRange": {"startPrice": {"units": "200"}, "endPrice": {"units": "400"}},
        }
        self.assertEqual(fs._price_numbers(place), (2, 200, 400))
        self.assertEqual(fs._price_numbers({}), (None, None, None))


class CachedOpenNowTests(unittest.TestCase):
    def test_open_now_recomputed_from_hours(self) -> None:
        cached = {
            "places": [
                {"name": "A", "open_now": True, "hours": fs._normalize_weekly_hours(DAILY_11_21)},
                {"name": "B", "open_now": False, "hours": None},
            ]
        }
        with mock.patch.object(fs, "_taipei_minute_of_week", return_value=mow(3, 22)):
            out = fs.FoodService._with_open_now(cached)
        self.assertFalse(out["places"][0]["open_now"])  # closed at 22:00 despite stale True
        self.assertFalse(out["places"][1]["open_now"])  # no hours: keep Google's value


class ModeFieldMaskTests(unittest.TestCase):
    def _run(self, mode: str) -> str:
        captured: dict[str, str] = {}

        class _Resp:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"places": []}

        def fake_post(url, headers=None, json=None, **_kw):
            # The popularity track carries the mode's full fields (the closest-shops track is Pro)
            if (json or {}).get("rankPreference") != "DISTANCE":
                captured["mask"] = headers["X-Goog-FieldMask"]
            return _Resp()

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.config, "PLACES_PRO_ONLY_NEARBY", False),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            fs.food_service.search_nearby_food(25.04, 121.51, 500, "all", "", mode)
        return captured["mask"]

    def test_group_fields_only_for_gathering(self) -> None:
        self.assertNotIn("goodForGroups", self._run("cheap"))
        self.assertIn("places.goodForGroups", self._run("gathering"))
        self.assertIn("places.regularOpeningHours.periods", self._run("cheap"))

    def test_closest_track_uses_pro_sku(self) -> None:
        sku_calls: list = []
        real = fs.places_budget.try_consume

        def spy(calls=1, sku=None, now=None):
            sku_calls.append(sku)
            return real(calls, sku=sku, now=now)

        with mock.patch.object(fs.places_budget, "try_consume", side_effect=spy):
            self._run("gathering")
        self.assertIn("nearby_pro", sku_calls)

    def test_merge_prefers_full_fields_but_keeps_order(self) -> None:
        basic = [{"id": "a", "_basic": True}, {"id": "b", "_basic": True}]
        full = [{"id": "b", "rating": 4.5}, {"id": "c", "rating": 4.1}]
        merged = fs._merge_tracks(basic, [], full)
        self.assertEqual([p["id"] for p in merged], ["a", "b", "c"])
        self.assertEqual(merged[1].get("rating"), 4.5)
        self.assertTrue(merged[0].get("_basic"))
        items = fs.FoodService._places_to_items(
            [{"id": "a", "_basic": True, "displayName": {"text": "巷口麵"}, "location": {"latitude": 25.04, "longitude": 121.51}}],
            25.04, 121.51,
        )
        self.assertTrue(items[0]["basic_info"])

    def test_unknown_mode_falls_back_to_all(self) -> None:
        self.assertNotIn("goodForGroups", self._run("<script>"))


class DualTrackAndGeminiFallbackTests(unittest.TestCase):
    def test_dual_track_merges_popular_and_nearest_without_duplicates(self) -> None:
        def fake_post(url, headers=None, json=None, **_kw):
            rank = (json or {}).get("rankPreference")

            class _Resp:
                def raise_for_status(self) -> None:
                    pass

                def json(self) -> dict:
                    if rank == "POPULARITY":
                        return {
                            "places": [
                                {"id": "p1", "displayName": {"text": "名店A"}, "location": {"latitude": 25.04, "longitude": 121.51}},
                                {"id": "p2", "displayName": {"text": "名店B"}, "location": {"latitude": 25.041, "longitude": 121.511}},
                            ]
                        }
                    return {
                        "places": [
                            {"id": "p2", "displayName": {"text": "名店B"}, "location": {"latitude": 25.041, "longitude": 121.511}},
                            {"id": "p3", "displayName": {"text": "巷口早餐"}, "location": {"latitude": 25.0401, "longitude": 121.5101}},
                        ]
                    }

            return _Resp()

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.places_budget, "require"),
            mock.patch.object(fs.places_budget, "try_consume", return_value=True),
            mock.patch.object(fs.requests, "post", side_effect=fake_post) as post_mock,
        ):
            res = fs.food_service.search_nearby_food(25.04, 121.51, 500, "all", "", "all")

        self.assertEqual(post_mock.call_count, 2)
        self.assertEqual([p["place_id"] for p in res["places"]], ["p1", "p3", "p2"])

    def test_single_track_when_only_one_budget_call_left(self) -> None:
        class _Resp:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"places": [{"id": "p1", "displayName": {"text": "名店A"}, "location": {"latitude": 25.04, "longitude": 121.51}}]}

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.places_budget, "require"),
            mock.patch.object(fs.places_budget, "try_consume", return_value=False),
            mock.patch.object(fs.requests, "post", return_value=_Resp()) as post_mock,
        ):
            res = fs.food_service.search_nearby_food(25.04, 121.51, 500, "all", "", "all")

        self.assertEqual(post_mock.call_count, 1)
        self.assertEqual([p["place_id"] for p in res["places"]], ["p1"])

    def test_gemini_falls_back_to_lite_on_429(self) -> None:
        called_urls: list[str] = []

        def fake_post(url, **_kw):
            called_urls.append(url)

            class _Resp:
                status_code = 429 if len(called_urls) == 1 else 200

                def raise_for_status(self) -> None:
                    if self.status_code >= 400:
                        raise RuntimeError(f"HTTP {self.status_code}")

                def json(self) -> dict:
                    return {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": '{"existence_verdict":"verified","existence_summary":"正常營業","price_range_twd":"NT$120","recommended_dishes":[{"name":"蛋餅","price_hint":"NT$45","reason":"酥脆"}]}'
                                        }
                                    ]
                                }
                            }
                        ]
                    }

            return _Resp()

        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.config, "GEMINI_MODEL", "gemini-2.5-flash"),
            mock.patch.object(fs.config, "GEMINI_FALLBACK_MODEL", "gemini-2.5-flash-lite"),
            mock.patch.object(fs.gemini_budget, "try_consume", return_value=True),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            parsed, _ = fs.food_service._run_gemini_grounding("巷口早餐", "台北市", None, [])

        self.assertEqual(len(called_urls), 2)
        self.assertIn("gemini-2.5-flash:", called_urls[0])
        self.assertIn("gemini-2.5-flash-lite:", called_urls[1])
        self.assertEqual(parsed["existence_verdict"], "verified")


def _gemini_ok_resp(status: int):
    class _Resp:
        status_code = status

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict:
            return {
                "candidates": [
                    {"content": {"parts": [{"text": '{"existence_verdict":"verified","recommended_dishes":[]}'}]}}
                ]
            }

    return _Resp()


class GeminiFreeModeTests(unittest.TestCase):
    def test_retired_model_404_falls_back_and_counts_budget(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_post(url, json=None, **_kw):
            calls.append((url, json))
            return _gemini_ok_resp(404 if len(calls) == 1 else 200)

        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.config, "GEMINI_MODEL", "gemini-3.5-flash-lite"),
            mock.patch.object(fs.config, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite"),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", False),
            mock.patch.object(fs.gemini_budget, "try_consume", return_value=True) as consume,
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            parsed, sources = fs.food_service._run_gemini_grounding("巷口早餐", "台北市", None, [])

        self.assertEqual(len(calls), 2)
        self.assertIn("gemini-3.1-flash-lite:", calls[1][0])
        consume.assert_called_once_with(1)
        self.assertNotIn("tools", calls[0][1])  # free tier: no Google Search grounding
        self.assertEqual(parsed["analysis_mode"], "reviews_only")
        self.assertEqual(parsed["model"], "gemini-3.1-flash-lite")
        self.assertEqual(sources, [])

    def test_no_fallback_when_budget_spent(self) -> None:
        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.config, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite"),
            mock.patch.object(fs.gemini_budget, "try_consume", return_value=False),
            mock.patch.object(fs.requests, "post", return_value=_gemini_ok_resp(503)) as post,
        ):
            with self.assertRaises(RuntimeError):
                fs.food_service._run_gemini_grounding("巷口早餐", "台北市", None, [])
        self.assertEqual(post.call_count, 1)

    def test_search_mode_sends_google_search_tool(self) -> None:
        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", True),
            mock.patch.object(fs.requests, "post", return_value=_gemini_ok_resp(200)) as post,
        ):
            parsed, _ = fs.food_service._run_gemini_grounding("巷口早餐", "台北市", None, [])
        self.assertEqual(post.call_args.kwargs["json"]["tools"], [{"google_search": {}}])
        self.assertEqual(parsed["analysis_mode"], "web_search")

    def test_free_mode_skips_ai_without_google_data(self) -> None:
        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", False),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.search_service, "has_providers", return_value=False),
            mock.patch.object(fs.FoodService, "_run_gemini_grounding") as gemini,
        ):
            res = fs.food_service.analyze_place(name="【測試資料】巷口早餐", address="測試路 1 號")
        gemini.assert_not_called()
        self.assertIn("找不到網路食記", res["gemini_error"])

    def test_free_mode_uses_web_articles_without_google_data(self) -> None:
        article = {"title": "【測試資料】巷口早餐食記", "url": "https://example.com/a", "published": "2026-11-01", "snippet": "蛋餅酥脆"}
        captured: dict = {}

        def fake_post(url, json=None, **_kw):
            captured["prompt"] = json["contents"][0]["parts"][0]["text"]
            return _gemini_ok_resp(200)

        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", False),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.gemini_budget, "try_consume", return_value=True),
            mock.patch.object(fs.search_service, "has_providers", return_value=True),
            mock.patch.object(fs.search_service, "search_food_articles", return_value=([article], "exa")),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            res = fs.food_service.analyze_place(name="【測試資料】巷口早餐", address="測試路 1 號")
        self.assertIsNone(res["gemini_error"])
        self.assertIn("蛋餅酥脆", captured["prompt"])
        self.assertEqual(res["ai_analysis"]["analysis_mode"], "web_articles")
        self.assertEqual(res["sources"], [{"title": article["title"], "uri": article["url"], "site": "example.com"}])

    def test_no_articles_and_no_google_data_skips_ai(self) -> None:
        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", False),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.gemini_budget, "try_consume", return_value=True),
            mock.patch.object(fs.search_service, "has_providers", return_value=True),
            mock.patch.object(fs.search_service, "search_food_articles", return_value=([], None)),
            mock.patch.object(fs.FoodService, "_run_gemini_grounding") as gemini,
        ):
            res = fs.food_service.analyze_place(name="【測試資料】巷口早餐", address="測試路 1 號")
        gemini.assert_not_called()
        self.assertIn("找不到網路食記", res["gemini_error"])


class LateNightModeTests(unittest.TestCase):
    def test_late_night_is_a_known_mode_without_group_fields(self) -> None:
        self.assertIn("late_night", fs.FOOD_MODES)
        captured: dict[str, str] = {}

        class _Resp:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"places": []}

        def fake_post(url, headers=None, **_kw):
            captured["mask"] = headers["X-Goog-FieldMask"]
            return _Resp()

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.config, "PLACES_PRO_ONLY_NEARBY", False),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            res = fs.food_service.search_nearby_food(25.04, 121.51, 800, "all", "", "late_night")
        self.assertEqual(res["places"], [])
        self.assertIn("places.regularOpeningHours.periods", captured["mask"])  # needed for "還有 30 分鐘"
        self.assertNotIn("goodForGroups", captured["mask"])


class QuotaSavingTests(unittest.TestCase):
    def test_keyword_search_cache_ignores_category(self) -> None:
        keys = []
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.cache_store, "get", side_effect=lambda k: keys.append(k) or {"places": []}),
        ):
            for cat in ("all", "cafe"):
                fs.food_service._search_google_places(25.04, 121.51, 500, cat, "牛肉麵", "all")
        self.assertEqual(keys[0], keys[1])

    def test_analysis_waits_for_other_host_when_ai_share_spent(self) -> None:
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.gemini_budget, "blocked_here", return_value=True),
            mock.patch.object(fs.food_service, "_fetch_place_details") as details,
        ):
            res = fs.food_service.analyze_place(place_id="ChIJabcdefghij", name="店", defer_when_ai_blocked=True)
        details.assert_not_called()  # no Google details call on this host
        self.assertTrue(res["deferred"])

    def test_nearby_cache_is_shared_inside_a_grid_cell(self) -> None:
        store: dict = {}

        class _Resp:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"places": [
                    {"id": f"p{i}", "displayName": {"text": f"店{i}"}, "location": {"latitude": 25.040 + i * 0.0003, "longitude": 121.510}}
                    for i in range(25)
                ]}

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.cache_store, "get", side_effect=store.get),
            mock.patch.object(fs.cache_store, "set", side_effect=lambda k, v, ttl=None: store.__setitem__(k, v)),
            mock.patch.object(fs.places_budget, "require"),
            mock.patch.object(fs.places_budget, "try_consume", return_value=False),
            mock.patch.object(fs.requests, "post", return_value=_Resp()) as post,
        ):
            first = fs.food_service._search_google_places(25.0401, 121.5101, 1275, "all", "", "all")
            # ~90 m away, same cell: no new Google call, distances from the new spot
            moved = fs.food_service._search_google_places(25.0408, 121.5104, 1275, "all", "", "all")
            # smaller radius reuses the wider search while enough shops remain
            smaller = fs.food_service._search_google_places(25.0401, 121.5101, 850, "all", "", "all")
        self.assertEqual(post.call_count, 1)
        self.assertTrue(moved["cached"])
        self.assertNotEqual(first["places"][0]["distance_m"], moved["places"][0]["distance_m"])
        self.assertTrue(smaller["cached"])
        self.assertTrue(all(p["distance_m"] <= 850 for p in smaller["places"]))

    def test_free_tier_asks_gemini_for_json(self) -> None:
        sent = {}

        def fake_post(url, json=None, **_kw):
            sent.update(json)
            return _gemini_ok_resp(200)

        with (
            mock.patch.object(fs, "GEMINI_API_KEY", "gem-key"),
            mock.patch.object(fs.config, "GEMINI_USE_SEARCH", False),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            fs.food_service._run_gemini_grounding("巷口早餐", "台北市", None, [])
        self.assertEqual(sent["generationConfig"]["responseMimeType"], "application/json")



class CurrentHoursAndTrendTests(unittest.TestCase):
    def test_dated_hours_override_weekly_while_valid(self) -> None:
        # Sat 2026-12-05 open 10:00-14:00 only (holiday); weekly says 10:00-22:00 every day
        place = {
            "regularOpeningHours": {"periods": [{"open": {"day": d, "hour": 10}, "close": {"day": d, "hour": 22}} for d in range(7)]},
            "currentOpeningHours": {
                "periods": [
                    {
                        "open": {"day": 6, "hour": 10, "minute": 0, "date": {"year": 2026, "month": 12, "day": 5}},
                        "close": {"day": 6, "hour": 14, "minute": 0, "date": {"year": 2026, "month": 12, "day": 5}},
                    }
                ],
                "specialDays": [{"date": {"year": 2026, "month": 12, "day": 5}}],
            },
        }
        hours = fs.place_hours(place)
        sat_16 = 6 * 1440 + 16 * 60
        during = datetime(2026, 12, 5, 16, tzinfo=fs.TAIPEI_TZ).timestamp()
        self.assertFalse(fs.is_open_at(hours, sat_16, now=during))
        self.assertEqual(hours["current"]["special_dates"], ["2026-12-05"])
        later = datetime(2026, 12, 7, 16, tzinfo=fs.TAIPEI_TZ).timestamp()
        self.assertTrue(fs.is_open_at(hours, sat_16, now=later))  # dated part expired: weekly again

    def test_review_growth_needs_a_week_of_history(self) -> None:
        day = 86400
        self.assertIsNone(fs.FoodService.review_growth([[100, 50]], 60, now=103 * day))
        growth = fs.FoodService.review_growth([[100, 50], [110, 70]], 80, now=115 * day)
        self.assertEqual(growth, {"per_30d": 60, "days": 15})

    def test_review_counts_recorded_once_a_day(self) -> None:
        store: dict = {}
        raw = [{"id": "p1", "userRatingCount": 10}, {"id": "p2"}]
        with (
            mock.patch.object(fs.cache_store, "get", side_effect=store.get),
            mock.patch.object(fs.cache_store, "set", side_effect=lambda k, v, ttl=None: store.__setitem__(k, v)),
        ):
            svc = fs.FoodService()
            d0 = int(__import__("time").time() // 86400) - 8
            svc._record_review_counts(raw, now=d0 * 86400 + 10)
            svc._record_review_counts([{"id": "p1", "userRatingCount": 11}], now=d0 * 86400 + 500)
            svc._record_review_counts([{"id": "p1", "userRatingCount": 30}], now=(d0 + 8) * 86400)
            notes = svc._review_store.load()
        self.assertEqual(notes["p1"]["h"], [[d0, 10], [d0 + 8, 30]])
        self.assertNotIn("p2", notes)

    def test_card_note_carries_a_recent_complaint(self) -> None:
        note = fs.dish_note_from_analysis(
            {"complaints": [{"issue": "老問題", "still_recent": False}, {"issue": "等很久", "still_recent": True}]}
        )
        self.assertEqual(note["complaint"], "等很久")


if __name__ == "__main__":
    unittest.main()
