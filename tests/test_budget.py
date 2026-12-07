"""Free-tier guard: Places / Gemini budgets, and every feature's free fallback when spent."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.config as config  # noqa: E402
import backend.places_budget as pb  # noqa: E402
import backend.services.food_service as fs  # noqa: E402
import backend.services.geocode_service as gs  # noqa: E402
import backend.services.new_shop_service as ns  # noqa: E402

TPE = timezone(timedelta(hours=8))


class _SharedStore(unittest.TestCase):
    """Route every cache read/write to an in-memory dict."""

    def setUp(self) -> None:
        self.store: dict = {}
        for target in (pb.cache_store,):
            for name, fn in (("get", lambda k: self.store.get(k)), ("set", lambda k, v, ttl: self.store.__setitem__(k, v))):
                p = mock.patch.object(target, name, side_effect=fn)
                p.start()
                self.addCleanup(p.stop)

    def limits(self, daily: int, monthly: int):
        return mock.patch.multiple(config, PLACES_DAILY_LIMIT=daily, PLACES_MONTHLY_LIMIT=monthly)


class BudgetCounterTests(_SharedStore):
    def test_daily_cap_and_next_day_reset(self) -> None:
        day1 = datetime(2026, 12, 1, 9, tzinfo=TPE)
        with self.limits(3, 100):
            self.assertTrue(pb.places_budget.try_consume(2, now=day1))
            self.assertFalse(pb.places_budget.try_consume(2, now=day1))  # would make 4 > 3
            self.assertTrue(pb.places_budget.try_consume(1, now=day1))
            self.assertFalse(pb.places_budget.try_consume(1, now=day1))
            self.assertTrue(pb.places_budget.try_consume(1, now=day1 + timedelta(days=1)))

    def test_monthly_cap_spans_days_and_resets_next_month(self) -> None:
        with self.limits(10, 5):
            for d in range(1, 6):
                self.assertTrue(pb.places_budget.try_consume(1, now=datetime(2026, 12, d, tzinfo=TPE)))
            self.assertFalse(pb.places_budget.try_consume(1, now=datetime(2026, 12, 20, tzinfo=TPE)))
            self.assertTrue(pb.places_budget.try_consume(1, now=datetime(2027, 1, 1, tzinfo=TPE)))

    def test_taiwan_midnight_not_utc(self) -> None:
        # 2026-12-01 23:30 Taipei and 2026-12-02 00:30 Taipei are different days
        with self.limits(1, 100):
            self.assertTrue(pb.places_budget.try_consume(1, now=datetime(2026, 12, 1, 23, 30, tzinfo=TPE)))
            self.assertTrue(pb.places_budget.try_consume(1, now=datetime(2026, 12, 2, 0, 30, tzinfo=TPE)))

    def test_status_and_require(self) -> None:
        with self.limits(1, 100):
            pb.places_budget.require(1)
            with self.assertRaises(pb.PlacesBudgetExceeded):
                pb.places_budget.require(1)
            self.assertTrue(pb.places_budget.status()["exhausted"])


class QuotaFailoverFlagTests(_SharedStore):
    """The app moves a food request to the other host only when THIS host's share is spent."""

    def test_blocked_here_when_own_share_spent_but_total_has_room(self) -> None:
        with self.limits(1, 10), mock.patch.object(pb.places_budget, "_official", return_value={"today": 5, "month": 50}):
            self.assertFalse(pb.places_budget.blocked_here())
            self.assertTrue(pb.places_budget.try_consume(1))
            self.assertTrue(pb.places_budget.blocked_here())

    def test_not_blocked_here_when_shared_total_is_spent(self) -> None:
        # SearchNearby's SKUs (2 Enterprise + Pro) together, both hosts: the method's whole daily cap
        cap_day = pb.places_budget.method_cap("SearchNearby")[0]
        official = {"today": cap_day, "month": cap_day + 100, "by_method": {"SearchNearby": {"today": cap_day, "month": cap_day + 100}}}
        with self.limits(1, 10), mock.patch.object(pb.places_budget, "_official", return_value=official):
            pb.places_budget.try_consume(1)
            self.assertFalse(pb.places_budget.blocked_here())  # the other host is out too
            # Another method's official usage doesn't block this one
            self.assertTrue(pb.places_budget.try_consume(1, sku="details_atmosphere"))


class PerSkuBudgetTests(_SharedStore):
    """Each Google billing item (SKU) has its own free allowance, so each has its own counter."""

    def test_skus_count_separately(self) -> None:
        with self.limits(1, 10):
            self.assertTrue(pb.places_budget.try_consume(1, sku="nearby_enterprise"))
            self.assertFalse(pb.places_budget.try_consume(1, sku="nearby_enterprise"))
            self.assertTrue(pb.places_budget.try_consume(1, sku="text_pro"))  # place search unaffected
            with self.assertRaises(pb.PlacesBudgetExceeded) as ctx:
                pb.places_budget.require(1, sku="nearby_enterprise")
            self.assertEqual(ctx.exception.sku, "nearby_enterprise")

    def test_default_caps_follow_each_skus_free_allowance(self) -> None:
        st = pb.places_budget.status()["skus"]
        home = config.HOST_ROLE == "home"
        self.assertEqual(st["nearby_enterprise"]["monthly_limit"], 560 if home else 240)
        self.assertEqual(st["text_pro"]["monthly_limit"], 2800 if home else 1200)

    def test_reserve_is_all_or_nothing(self) -> None:
        with mock.patch.object(config, "places_sku_host_limits", side_effect=lambda f, r="": (2, 100) if f == 1000 else (50, 500)):
            self.assertIsNone(pb.places_budget.reserve({"nearby_enterprise": 1, "text_enterprise": 1}))
            self.assertEqual(pb.places_budget.reserve({"text_pro": 3, "nearby_enterprise": 5}), "nearby_enterprise")
            # The text_pro calls reserved before the failure were given back
            self.assertEqual(pb.places_budget.status()["skus"]["text_pro"]["used_today"], 0)
            self.assertEqual(pb.places_budget.status()["skus"]["nearby_enterprise"]["used_today"], 1)

    def test_old_shared_counter_still_counts_this_month(self) -> None:
        day, month = pb._today()
        self.store[pb.LEGACY_PLACES_KEY] = {"month": month, "month_count": 300, "day": day, "day_count": 20}
        st = pb.places_budget.status()["skus"]["details_atmosphere"]
        self.assertEqual((st["used_month"], st["used_today"]), (300, 20))

    def test_sku_for_food_tiers(self) -> None:
        self.assertEqual(pb.places_sku_for("nearby", "full"), "nearby_enterprise")
        self.assertEqual(pb.places_sku_for("nearby", "group"), "nearby_atmosphere")
        self.assertEqual(pb.places_sku_for("text", "pro"), "text_pro")

    def test_nearby_response_carries_flag(self) -> None:
        from backend.app import app

        osm = {"places": [], "mode": "osm", "budget_exhausted": True}
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(fs.food_service, "search_nearby_food", return_value=osm),
            mock.patch.object(pb.places_budget, "blocked_here", return_value=True),
            app.test_client() as client,
        ):
            body = client.get("/api/food/nearby?lat=25.04&lon=121.51").get_json()
        self.assertTrue(body["quota_exhausted_here"])

    def test_normal_nearby_response_has_no_flag(self) -> None:
        from backend.app import app

        with (
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(fs.food_service, "search_nearby_food", return_value={"places": [], "mode": "google_places"}),
            app.test_client() as client,
        ):
            body = client.get("/api/food/nearby?lat=25.04&lon=121.51").get_json()
        self.assertFalse(body["quota_exhausted_here"])


class FallbackWhenSpentTests(_SharedStore):
    def setUp(self) -> None:
        super().setUp()  # every module shares backend.config.cache_store, already patched
        patches = [
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(gs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.multiple(config, PLACES_DAILY_LIMIT=0, PLACES_MONTHLY_LIMIT=0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_food_search_uses_osm_and_says_why(self) -> None:
        osm = {"mode": "osm_preview", "places": [], "osm_error": None, "needs_places_key": True}
        with (
            mock.patch.object(fs.requests, "post") as http,
            mock.patch.object(fs.FoodService, "_search_osm_preview", return_value=dict(osm)),
        ):
            res = fs.food_service.search_nearby_food(25.04, 121.51, 500)
        http.assert_not_called()  # no Google request at all
        self.assertTrue(res["budget_exhausted"])
        self.assertIn("免費額度已用完", res["places_error"])

    def test_geocode_falls_back_to_free_sources(self) -> None:
        with (
            mock.patch.object(gs.requests, "post") as google_http,
            mock.patch.object(gs, "_safe_photon", return_value=[]) as photon,
            mock.patch.object(gs, "_safe_nominatim", return_value=[]),
        ):
            res = gs.search_address_or_shop("台北101")
        google_http.assert_not_called()
        photon.assert_called()
        self.assertEqual(res["source"], "osm_free")

    def test_place_details_skipped(self) -> None:
        with (
            mock.patch.object(fs.requests, "get") as http,
            mock.patch.object(fs, "GEMINI_API_KEY", ""),
        ):
            res = fs.food_service.analyze_place(place_id="ChIJbudget1", name="測試店")
        http.assert_not_called()
        self.assertIn("免費額度已用完", res["places_error"])

    def test_new_shop_scan_paused(self) -> None:
        svc = ns.NewShopService()
        svc.add_area("公司", 25.042, 121.508)
        with mock.patch.object(ns, "_fetch_area_places") as fetch:
            res = svc.scan(min_interval=0)
        fetch.assert_not_called()
        self.assertIn("新店掃描暫停", res["scan_error"])

    def test_gemini_skipped_and_partial_result_cached_briefly(self) -> None:
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs, "GEMINI_API_KEY", "test-key"),
            # search mode, so the AI is attempted even without Places data and the budget decides
            mock.patch.multiple(config, GEMINI_DAILY_LIMIT=0, GEMINI_MONTHLY_LIMIT=0, GEMINI_USE_SEARCH=True),
            mock.patch.object(fs.FoodService, "_run_gemini_grounding") as gemini,
            mock.patch.object(fs.cache_store, "set") as cache_set,
        ):
            res = fs.food_service.analyze_place(place_id="ChIJbudget2", name="測試店")
        gemini.assert_not_called()
        self.assertIn("AI 分析", res["gemini_error"])
        cache_set.assert_not_called()  # nothing worth caching: no details, no AI


if __name__ == "__main__":
    unittest.main()
