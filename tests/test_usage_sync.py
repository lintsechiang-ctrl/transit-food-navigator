"""Official Google usage sync, combined two-host caps, host split, cache location, AI fields."""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.config as config  # noqa: E402
import backend.google_usage as gu  # noqa: E402
import backend.places_budget as pb  # noqa: E402
import backend.services.food_service as fs  # noqa: E402

TPE = timezone(timedelta(hours=8))


class CombinedCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        for name, fn in (("get", lambda k: self.store.get(k)), ("set", lambda k, v, ttl: self.store.__setitem__(k, v))):
            p = mock.patch.object(pb.cache_store, name, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)

    def budget(self, official):
        return pb.ApiBudget(
            "t:v1", lambda: 100, lambda: 500, "Google 地圖",
            official_usage=lambda: official, total_daily_limit=lambda: 210, total_monthly_limit=lambda: 850,
        )

    def test_official_total_blocks_even_if_this_host_has_room(self) -> None:
        b = self.budget({"today": 30, "month": 850, "as_of": 0})
        self.assertFalse(b.try_consume(1))  # the other host already used the month
        self.assertIn("兩台主機合計", b.exhausted_message())

    def test_official_daily_total(self) -> None:
        self.assertFalse(self.budget({"today": 210, "month": 300}).try_consume(1))
        self.assertTrue(self.budget({"today": 209, "month": 300}).try_consume(1))

    def test_no_official_data_falls_back_to_local_caps(self) -> None:
        b = self.budget(None)
        self.assertTrue(b.try_consume(1))
        status = b.status()
        self.assertIsNone(status["google"])
        self.assertEqual(status["total_monthly_limit"], 850)


class GoogleUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        patches = [
            mock.patch.dict(os.environ, {"GOOGLE_USAGE_SYNC": "1"}),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(config, "CLOUD_RUN_URL", "https://cloud.example.test"),
            mock.patch.object(gu, "_cached", None),
            mock.patch.object(gu, "_next_refresh", 0.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_home_reads_from_cloud_and_caches(self) -> None:
        now = int(datetime.now(timezone.utc).timestamp())
        payload = {"usage": {"places": {"google": {"today": 12, "month": 140, "as_of": now}}}}

        class _R:
            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return payload

        with mock.patch.object(config, "IS_CLOUD", False), mock.patch.object(gu.requests, "get", return_value=_R()) as get:
            first = gu.get_google_places_usage()
            second = gu.get_google_places_usage()
        self.assertEqual((first["today"], first["month"], first["source"]), (12, 140, "via_cloud"))
        self.assertEqual(second["month"], 140)
        self.assertEqual(get.call_count, 1)  # cached for 30 minutes

    def test_error_returns_none_and_backs_off(self) -> None:
        with mock.patch.object(config, "IS_CLOUD", False), mock.patch.object(gu.requests, "get", side_effect=gu.requests.Timeout()) as get:
            self.assertIsNone(gu.get_google_places_usage())
            self.assertIsNone(gu.get_google_places_usage())
        self.assertEqual(get.call_count, 1)
        self.assertIn("Timeout", gu.last_error())

    def test_monitoring_response_is_summed(self) -> None:
        class _S:
            def get(self, url, params=None, timeout=None):
                class _R:
                    def raise_for_status(self) -> None:
                        pass

                    def json(self) -> dict:
                        return {"timeSeries": [{"points": [{"value": {"int64Value": "7"}}, {"value": {"int64Value": "5"}}]}]}

                assert 'resource.labels.service="places.googleapis.com"' in params["filter"]
                return _R()

        now = datetime.now(timezone.utc)
        self.assertEqual(gu._sum_request_count(_S(), "p", now - timedelta(hours=1), now), 12)

    def test_rollover_zeroes_old_day_and_month(self) -> None:
        fetched = datetime(2026, 11, 30, 23, 50, tzinfo=TPE)
        data = {"today": 40, "month": 800, "as_of": int(fetched.timestamp())}
        next_day = gu._rolled_over(data, now=datetime(2026, 12, 1, 0, 10, tzinfo=TPE))
        self.assertEqual((next_day["today"], next_day["month"]), (0, 0))
        same_month = gu._rolled_over(data, now=datetime(2026, 11, 30, 23, 59, tzinfo=TPE))
        self.assertEqual((same_month["today"], same_month["month"]), (40, 800))


class HostSplitAndCacheTests(unittest.TestCase):
    def test_home_and_cloud_defaults_add_up_inside_free_tier(self) -> None:
        def role(env: dict) -> str:
            with mock.patch.dict(os.environ, env, clear=False):
                for k in ("PLACES_DAILY_LIMIT", "PLACES_MONTHLY_LIMIT"):
                    os.environ.pop(k, None)
                mod = importlib.reload(config)
                self.assertIsNone(mod.PLACES_MONTHLY_LIMIT)  # no extra ceiling by default
                return mod.HOST_ROLE

        try:
            self.assertEqual(role({"USE_FIRESTORE": "false", "K_SERVICE": ""}), "home")
            self.assertEqual(role({"K_SERVICE": "tw-transit-food"}), "cloud")
        finally:
            os.environ.pop("K_SERVICE", None)
            importlib.reload(config)
        # Every Places SKU: home + cloud stay within 80% of that SKU's own free allowance
        for _label, _method, free in pb.PLACES_SKUS.values():
            home = config.places_sku_host_limits(free, "home")
            cloud = config.places_sku_host_limits(free, "cloud")
            self.assertLessEqual(home[1] + cloud[1], free * 0.8)
            self.assertLessEqual(home[0] + cloud[0], config.places_sku_total(free)[0])
        self.assertEqual(config.places_sku_host_limits(1000, "home"), (140, 560))
        self.assertEqual(config.places_sku_host_limits(1000, "cloud"), (60, 240))

    def test_monitoring_split_by_method(self) -> None:
        series = [
            {"resource": {"labels": {"method": "google.maps.places.v1.Places.SearchNearby"}}, "points": [{"value": {"int64Value": "4"}}]},
            {"resource": {"labels": {"method": "google.maps.places.v1.Places.SearchNearby"}}, "points": [{"value": {"int64Value": "3"}}]},
            {"resource": {"labels": {"method": "google.maps.places.v1.Places.GetPlace"}}, "points": [{"value": {"int64Value": "2"}}]},
        ]

        class _S:
            def get(self, url, params=None, timeout=None):
                assert "aggregation.crossSeriesReducer" not in params  # keep the method label

                class _R:
                    def raise_for_status(self) -> None:
                        pass

                    def json(self) -> dict:
                        return {"timeSeries": series}

                return _R()

        now = datetime.now(timezone.utc)
        counts = gu._request_counts_by_method(_S(), "p", now - timedelta(hours=1), now)
        self.assertEqual(counts, {"SearchNearby": 7, "GetPlace": 2})

    def test_rollover_zeroes_by_method(self) -> None:
        fetched = datetime(2026, 12, 2, 23, 50, tzinfo=TPE)
        data = {"today": 9, "month": 90, "by_method": {"SearchNearby": {"today": 9, "month": 90}}, "as_of": int(fetched.timestamp())}
        out = gu._rolled_over(data, now=datetime(2026, 12, 3, 0, 5, tzinfo=TPE))
        self.assertEqual(out["by_method"]["SearchNearby"], {"today": 0, "month": 90})

    def test_legacy_cache_is_migrated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "legacy"
            legacy.mkdir()
            (legacy / "store.json").write_text('{"k": {"expires_at": 9999999999, "value": 5}}', encoding="utf-8")
            new_path = Path(tmp) / "appdata" / "store.json"
            with mock.patch.object(config, "LEGACY_CACHE_DIR", legacy):
                store = config.CacheStore.__new__(config.CacheStore)
                store._lock = config.threading.Lock()
                store._mem = {}
                store._firestore_client = None
                store._backend_name = "local"
                store._store_path = new_path
                store._load_local_file()
            self.assertTrue(new_path.exists())
            self.assertEqual(store.get("k"), 5)

    def test_firestore_failure_is_reported(self) -> None:
        store = config.CacheStore()

        class _Broken:
            def collection(self, _name):
                raise PermissionError("403 Missing or insufficient permissions")

        store._firestore_client = _Broken()
        store.set("x", 1, 60)
        status = store.firestore_status()
        self.assertFalse(status["ok"])
        self.assertIn("insufficient permissions", status["error"])


class AiFieldTests(unittest.TestCase):
    def test_complaints_are_cleaned(self) -> None:
        raw = [
            {"issue": "某位店員態度差", "period": "2022 年前後", "still_recent": False, "note": "近期評論稱已改善"},
            {"issue": "", "period": "x"},
            "garbage",
            {"issue": "等很久", "still_recent": "yes"},
            {"issue": "a"}, {"issue": "b"},
        ]
        out = fs._clean_complaints(raw)
        self.assertEqual([c["issue"] for c in out], ["某位店員態度差", "等很久", "a"])
        self.assertIsNone(out[1]["still_recent"])  # non-boolean -> unknown
        self.assertEqual(out[1]["period"], "時間不明")

    def test_discontinued_dishes_not_on_list_cards(self) -> None:
        ai = {
            "price_range_twd": "NT$150–300",
            "recommended_dishes": [
                {"name": "已停售套餐", "possibly_discontinued": True, "last_mentioned": "2022 年"},
                {"name": "招牌麵", "possibly_discontinued": False, "last_mentioned": "2026 年 10 月"},
            ],
        }
        note = fs.dish_note_from_analysis(ai)
        self.assertEqual([d["name"] for d in note["dishes"]], ["招牌麵"])


if __name__ == "__main__":
    unittest.main()
