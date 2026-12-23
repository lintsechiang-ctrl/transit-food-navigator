"""Unit and Flask API security/validation tests for tw-transit-food."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.config as config  # noqa: E402
from backend.app import app  # noqa: E402
from backend.geo import (  # noqa: E402
    angular_diff,
    bearing_to_zh,
    extract_address_direction_hint,
    haversine_m,
)
from backend.security import (  # noqa: E402
    RateLimiter,
    is_valid_place_id,
    rate_limiter,
    verify_pin_constant_time,
)
from backend.services.bus_service import BusService, StaticBusIndex, format_crowd, format_eta  # noqa: E402
from backend.services.geocode_service import normalize_tw_address  # noqa: E402
from backend.services.mrt_service import mrt_service  # noqa: E402
from backend.services.planner_service import MrtGraph  # noqa: E402


class GeoAndFormatTests(unittest.TestCase):
    def test_haversine_and_bearing(self) -> None:
        d = haversine_m(25.0378, 121.5072, 25.0422, 121.5082)
        self.assertGreater(d, 400)
        self.assertLess(d, 600)
        self.assertEqual(bearing_to_zh(0)["label"], "往北")
        self.assertEqual(bearing_to_zh(180)["label"], "往南")
        self.assertAlmostEqual(angular_diff(350, 10), 20.0)

    def test_address_direction_hint(self) -> None:
        self.assertEqual(extract_address_direction_hint("中華路1段202號前(向南)"), 180.0)
        self.assertEqual(extract_address_direction_hint("忠孝東路(向東)"), 90.0)
        self.assertIsNone(extract_address_direction_hint("忠孝東路一段1號"))

    def test_format_eta_and_crowd(self) -> None:
        self.assertEqual(format_eta(-1)["status"], "not_departed")
        self.assertEqual(format_eta(35)["status"], "arriving")
        self.assertEqual(format_eta(240)["label"], "4分")
        self.assertEqual(format_crowd(0, 15)["label"], "舒適")
        self.assertEqual(format_crowd(1)["label"], "普通")
        self.assertEqual(format_crowd(2)["label"], "擁擠")
        self.assertIsNone(format_crowd(None))

    def test_normalize_tw_address(self) -> None:
        norm = normalize_tw_address("台北市信義區松壽路11號")
        self.assertIn("臺北市", norm)
        self.assertIn("信義區", norm)
        self.assertIn("松壽路", norm)


class SecurityAndCacheTests(unittest.TestCase):
    def test_place_id_validation(self) -> None:
        self.assertTrue(is_valid_place_id("ChIJN1t_tDeuEmsRUsoyG83frY4"))
        self.assertFalse(is_valid_place_id("../evil"))
        self.assertFalse(is_valid_place_id("abc"))
        self.assertFalse(is_valid_place_id("a b c"))

    def test_pin_constant_time_and_limiter(self) -> None:
        self.assertTrue(verify_pin_constant_time("1234", "1234"))
        self.assertFalse(verify_pin_constant_time("1234", "9999"))
        lim = RateLimiter()
        self.assertTrue(lim.allow("b", "ip1", 2, 60))
        self.assertTrue(lim.allow("b", "ip1", 2, 60))
        self.assertFalse(lim.allow("b", "ip1", 2, 60))

    def test_atomic_local_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = config.CacheStore()
            store._store_path = Path(tmp) / "store.json"
            store.set("k1", {"hello": "world"}, 60)
            self.assertTrue(store._store_path.exists())
            self.assertFalse(store._store_path.with_suffix(".json.tmp").exists())
            self.assertEqual(store.get("k1"), {"hello": "world"})


class ApiValidationAndAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_pin = config.APP_ACCESS_PIN
        self._orig_req_pin = config.REQUIRE_PIN_FOR_PAID_API
        self._orig_hops = config.TRUSTED_PROXY_HOPS
        config.APP_ACCESS_PIN = ""
        config.REQUIRE_PIN_FOR_PAID_API = False
        config.TRUSTED_PROXY_HOPS = 1
        rate_limiter.clear("pin_fail", "127.0.0.1")
        rate_limiter.clear("pin_fail", "203.0.113.9")
        rate_limiter.clear("pin_fail_global", "all")
        rate_limiter.clear("food_analyze", "127.0.0.1")
        rate_limiter.clear("transit_plan", "127.0.0.1")

    def tearDown(self) -> None:
        config.APP_ACCESS_PIN = self._orig_pin
        config.REQUIRE_PIN_FOR_PAID_API = self._orig_req_pin
        config.TRUSTED_PROXY_HOPS = self._orig_hops
        rate_limiter.clear("pin_fail", "127.0.0.1")
        rate_limiter.clear("pin_fail", "203.0.113.9")
        rate_limiter.clear("pin_fail_global", "all")
        rate_limiter.clear("food_analyze", "127.0.0.1")
        rate_limiter.clear("transit_plan", "127.0.0.1")

    def test_reject_non_finite_and_out_of_range_coords(self) -> None:
        with app.test_client() as client:
            for q in ("lat=nan&lon=121.5", "lat=inf&lon=121.5", "lat=999&lon=121.5"):
                r = client.get(f"/api/bus/nearby?{q}")
                self.assertEqual(r.status_code, 400, f"Expected 400 for {q}")
            r2 = client.get("/api/mrt/stations?lat=nan&lon=121.5")
            self.assertEqual(r2.status_code, 400)

    def test_reject_invalid_place_id(self) -> None:
        with app.test_client() as client:
            r = client.post("/api/food/analyze", json={"place_id": "../etc/passwd", "name": "test"})
            self.assertEqual(r.status_code, 400)

    def test_bad_numbers_and_half_coords_are_400_not_500(self) -> None:
        with app.test_client() as client:
            board = {"from_lat": 25.04, "from_lon": 121.5, "to_lat": 25.05, "to_lon": 121.51}
            for bad in ("abc", [], {"x": 1}):
                r = client.post("/api/alerts/board", json={**board, "lead_minutes": bad})
                self.assertEqual(r.status_code, 400, f"board lead_minutes={bad!r}")
                r = client.post(
                    "/api/alerts/board-stop",
                    json={"route_key": "x", "stop_key": "y", "duration_minutes": bad},
                )
                self.assertEqual(r.status_code, 400, f"board-stop duration={bad!r}")
                r = client.post("/api/alerts/alight", json={"route_key": "x", "lead_stops": bad})
                self.assertEqual(r.status_code, 400, f"alight lead_stops={bad!r}")
            r = client.post("/api/food/analyze", json={"name": "【測試資料】店", "lat": 25.04})
            self.assertEqual(r.status_code, 400)
        rate_limiter.clear("alerts_write", "127.0.0.1")
        rate_limiter.clear("alerts", "127.0.0.1")

    def test_pin_header_only_and_lockout(self) -> None:
        config.APP_ACCESS_PIN = "secret99"
        with app.test_client() as client:
            # Query param ?pin= must NOT be accepted
            r_qs = client.get("/api/mrt/stations?pin=secret99")
            self.assertEqual(r_qs.status_code, 401)
            # Health stays open
            self.assertEqual(client.get("/api/health").status_code, 200)
            # Valid header succeeds and clears failures
            r_ok = client.get("/api/mrt/stations", headers={"X-App-Pin": "secret99"})
            self.assertEqual(r_ok.status_code, 200)
            # 5 failures trigger 429 lockout
            for _ in range(5):
                r_bad = client.get("/api/mrt/stations", headers={"X-App-Pin": "wrong"})
                self.assertEqual(r_bad.status_code, 401)
            r_locked = client.get("/api/mrt/stations", headers={"X-App-Pin": "secret99"})
            self.assertEqual(r_locked.status_code, 429)

    def test_require_pin_for_paid_api(self) -> None:
        config.APP_ACCESS_PIN = ""
        config.REQUIRE_PIN_FOR_PAID_API = True
        with app.test_client() as client:
            r = client.post("/api/food/analyze", json={"name": "天天利"})
            self.assertEqual(r.status_code, 503)

    def test_transit_plan_rejects_nan(self) -> None:
        with app.test_client() as client:
            r = client.get("/api/transit/plan?from_lat=nan&from_lon=121.5&to_lat=25.04&to_lon=121.56")
            self.assertEqual(r.status_code, 400)

    def test_empty_pin_does_not_cause_lockout(self) -> None:
        config.APP_ACCESS_PIN = "secret99"
        with app.test_client() as client:
            for _ in range(10):
                r = client.get("/api/mrt/stations")
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.get_json().get("code"), "PIN_REQUIRED")
            # Subsequent valid PIN still succeeds immediately
            r_ok = client.get("/api/mrt/stations", headers={"X-App-Pin": "secret99"})
            self.assertEqual(r_ok.status_code, 200)

    def test_xff_spoofing_cannot_bypass_pin_lockout(self) -> None:
        config.APP_ACCESS_PIN = "secret99"
        config.TRUSTED_PROXY_HOPS = 1
        with app.test_client() as client:
            # Attacker rotates fake leftmost IP, while Cloud Run appends real client IP 203.0.113.9
            for i in range(5):
                r_bad = client.get(
                    "/api/mrt/stations",
                    headers={
                        "X-App-Pin": "wrong",
                        "X-Forwarded-For": f"10.0.0.{i + 1}, 203.0.113.9",
                    },
                )
                self.assertEqual(r_bad.status_code, 401)
            r_locked = client.get(
                "/api/mrt/stations",
                headers={
                    "X-App-Pin": "secret99",
                    "X-Forwarded-For": "10.0.0.99, 203.0.113.9",
                },
            )
            self.assertEqual(r_locked.status_code, 429)

    def test_dynamic_bus_backoff_on_failure(self) -> None:
        from unittest.mock import patch

        svc = BusService()
        svc._eta_by_stop = {"TPE:1": 120}
        svc._dynamic_at = 0.0  # force expired TTL
        dummy_idx = StaticBusIndex(built_at=1.0)
        with patch("backend.services.bus_service._fetch_gz_json", side_effect=RuntimeError("boom")) as mock_fetch:
            svc._refresh_dynamic(dummy_idx)
            self.assertGreater(svc._dynamic_retry_after, 0.0)
            first_count = mock_fetch.call_count
            self.assertGreater(first_count, 0)
            # Second call within backoff window must NOT attempt fetch
            svc._refresh_dynamic(dummy_idx)
            self.assertEqual(mock_fetch.call_count, first_count)

    def test_cors_preflight_allows_firebase_origin_without_pin(self) -> None:
        config.APP_ACCESS_PIN = "998877"
        origin = "https://example-project.web.app"
        with mock.patch.object(config, "CORS_ALLOWED_ORIGINS", frozenset({origin})), app.test_client() as client:
            res = client.options(
                "/api/food/analyze",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Content-Type, X-App-Pin",
                },
            )
            self.assertIn(res.status_code, (200, 204))
            self.assertEqual(res.headers.get("Access-Control-Allow-Origin"), origin)
            self.assertIn("X-App-Pin", res.headers.get("Access-Control-Allow-Headers", ""))

            bad = client.options(
                "/api/food/analyze",
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertIsNone(bad.headers.get("Access-Control-Allow-Origin"))

            ts_ok = client.options(
                "/api/bus/nearby",
                headers={"Origin": "https://home-pc.tail9999.ts.net"},
            )
            self.assertEqual(
                ts_ok.headers.get("Access-Control-Allow-Origin"),
                "https://home-pc.tail9999.ts.net",
            )
            ts_http = client.options(
                "/api/bus/nearby",
                headers={"Origin": "http://home-pc.tail9999.ts.net"},
            )
            self.assertIsNone(ts_http.headers.get("Access-Control-Allow-Origin"))


class MrtGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.graph = MrtGraph(mrt_service._by_system["TRTC"])

    def test_direct_line_ximen_to_city_hall(self) -> None:
        p = self.graph.shortest_path("BL11", "BL18")
        self.assertIsNotNone(p)
        self.assertEqual(p["transfers"], 0)
        self.assertEqual(p["total_stops"], 7)
        self.assertEqual(p["segments"][0]["line"], "BL")

    def test_one_transfer_xiaonanmen_to_city_hall(self) -> None:
        p = self.graph.shortest_path("G11", "BL18")
        self.assertIsNotNone(p)
        self.assertEqual(p["transfers"], 1)
        self.assertGreaterEqual(len(p["segments"]), 2)

    def test_luzhou_branch_line(self) -> None:
        p = self.graph.shortest_path("O12", "O54")
        self.assertIsNotNone(p)
        self.assertEqual(p["transfers"], 0)
        self.assertEqual(p["segments"][0]["headsign"], "蘆洲")


if __name__ == "__main__":
    unittest.main()
