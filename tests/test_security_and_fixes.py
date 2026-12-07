"""Additional unit and security tests covering audit fixes (Stages 1-3)."""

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

import backend.billing_export as billing_export  # noqa: E402
import backend.config as config  # noqa: E402
import backend.google_usage as google_usage  # noqa: E402
from backend.app import app  # noqa: E402
from backend.geo import estimate_walk_minutes  # noqa: E402
from backend.security import MAX_LIMITER_BUCKETS, RateLimiter, rate_limiter  # noqa: E402
from backend.services.alert_service import AlertService, _is_safe_push_endpoint  # noqa: E402
from backend.services.bus_service import _safe_azimuth  # noqa: E402
from backend.services.enrich_service import _could_be_taipei_city  # noqa: E402
from backend.services.geocode_service import search_address_or_shop  # noqa: E402
from backend.services.planner_service import PlannerService  # noqa: E402
from backend.services.tdx_service import TdxService  # noqa: E402


class PingHealthAndHeadersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = app.test_client()
        rate_limiter.clear("pin_fail", "all")
        rate_limiter.clear("pin_fail_global", "all")
        rate_limiter.clear("pin_fail", "127.0.0.1")

    def tearDown(self) -> None:
        rate_limiter.clear("pin_fail", "127.0.0.1")
        rate_limiter.clear("pin_fail_global", "all")

    def test_ping_is_pin_exempt_and_zero_io(self) -> None:
        with mock.patch.object(config, "APP_ACCESS_PIN", "123456"):
            resp = self.client.get("/api/ping")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True})

    def test_health_redacts_internal_details_without_pin(self) -> None:
        fake_billing = {"available": True, "net_cost": 1.23, "currency": "TWD", "fetched_at": 100}
        fake_places = {"google": {"configured": True, "available": True, "total": 5}, "text_pro": {"month_count": 1}}
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", "123456"),
            mock.patch("backend.app.places_budget.status", return_value=fake_places),
            mock.patch("backend.app.get_billing_usage", return_value=fake_billing),
            mock.patch("backend.app.reconcile", return_value={"status": "ok"}),
            mock.patch(
                "backend.app.config.get_feature_status",
                return_value={"firestore": {"ok": False, "error": "secret-err"}},
            ),
        ):
            unauth = self.client.get("/api/health").get_json()
            auth = self.client.get("/api/health", headers={"X-App-Pin": "123456"}).get_json()

        self.assertIsNone(unauth["usage"]["billing"])
        self.assertIsNone(unauth["usage"]["billing_check"])
        self.assertIsNone(unauth["usage"]["places"]["google"])
        self.assertEqual(unauth["features"]["firestore"]["error"], "")

        self.assertEqual(auth["usage"]["billing"], fake_billing)
        self.assertEqual(auth["usage"]["places"]["google"], fake_places["google"])
        self.assertEqual(auth["features"]["firestore"]["error"], "secret-err")

    def test_security_headers_and_csp(self) -> None:
        resp_html = self.client.get("/")
        self.assertEqual(resp_html.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp_html.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(resp_html.headers.get("Cache-Control"), "no-cache")
        csp = resp_html.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("'unsafe-inline'", csp.split("style-src")[0])

        resp_sw = self.client.get("/sw.js")
        self.assertEqual(resp_sw.headers.get("Cache-Control"), "no-cache")
        resp_sw.close()
        resp_html.close()

    def test_non_dict_json_does_not_500(self) -> None:
        resp = self.client.post("/api/alerts/alight", json=[1, 2, 3])
        self.assertEqual(resp.status_code, 400)


class PushAndAlertSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = app.test_client()

    def test_push_endpoint_ssrf_checks(self) -> None:
        self.assertFalse(_is_safe_push_endpoint("http://fcm.googleapis.com/fcm/send/a"))
        self.assertFalse(_is_safe_push_endpoint("https://127.0.0.1/push"))
        self.assertFalse(_is_safe_push_endpoint("https://169.254.169.254/latest/meta-data"))
        self.assertFalse(_is_safe_push_endpoint("https://user:pass@fcm.googleapis.com/push"))
        self.assertFalse(_is_safe_push_endpoint("https://evil.example.com/push"))

        with mock.patch("backend.services.alert_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("142.250.72.10", 443))]):
            self.assertTrue(_is_safe_push_endpoint("https://fcm.googleapis.com/fcm/send/abc"))

        with mock.patch("backend.services.alert_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            self.assertFalse(_is_safe_push_endpoint("https://fcm.googleapis.com/fcm/send/abc"))

    def test_delete_alert_requires_client_id(self) -> None:
        resp = self.client.delete("/api/alerts/alert123")
        self.assertEqual(resp.status_code, 400)

        svc = AlertService()
        svc._alerts["a1"] = {"id": "a1", "client_id": "owner-cid", "completed": False}
        with mock.patch.object(svc, "_save_persisted_locked"):
            self.assertFalse(svc.cancel_alert("a1", ""))
            self.assertFalse(svc.cancel_alert("a1", "wrong-cid"))
            self.assertTrue(svc.cancel_alert("a1", "owner-cid"))

    def test_alight_does_not_trigger_on_opposite_direction(self) -> None:
        svc = AlertService()
        alert = {
            "id": "a2",
            "client_id": "c1",
            "kind": "alight",
            "route_name": "307",
            "route_key": "TPE:307",
            "bus_id": "EAA-123",
            "dest_go_back": "1",
            "dest_stop_name": "捷運西門站",
            "dest_pos": 12,
            "dest_lat": 25.04,
            "dest_lon": 121.50,
            "lead_stops": 2,
            "expires_at": 9999999999.0,
            "completed": False,
            "pre_notified": False,
            "arrived_notified": False,
            "events": [],
            "subscription": None,
        }
        opposite_track = {
            "found": True,
            "current_go_back": "0",
            "stops_remaining": None,
            "distance_m": 120,
            "current_stop_name": "對面站牌",
        }
        with mock.patch("backend.services.alert_service.bus_service.track_bus_for_alighting", return_value=opposite_track):
            svc._eval_one(alert)
        self.assertFalse(alert["completed"])
        self.assertFalse(alert["arrived_notified"])

        same_dir_track = {
            "found": True,
            "current_go_back": "1",
            "stops_remaining": 1,
            "distance_m": 200,
            "current_stop_name": "小南門",
        }
        with (
            mock.patch("backend.services.alert_service.bus_service.track_bus_for_alighting", return_value=same_dir_track),
            mock.patch.object(svc.webpush, "send"),
        ):
            svc._eval_one(alert)
        self.assertTrue(alert["completed"])
        self.assertTrue(alert["arrived_notified"])


class PaidGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = app.test_client()

    def test_paid_endpoints_blocked_without_pin_when_required(self) -> None:
        with (
            mock.patch.object(config, "REQUIRE_PIN_FOR_PAID_API", True),
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "fake-key"),
        ):
            for path in (
                "/api/food/nearby?lat=25.04&lon=121.56",
                "/api/food/new-shops",
                "/api/geocode/search?q=台北101",
            ):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 503, f"Expected 503 for {path}")


class TransitAndGeoFixesTests(unittest.TestCase):
    def test_mrt_wait_uses_minutes_and_direction(self) -> None:
        planner = PlannerService()
        planner._graph._stations = {
            "BL12": {"uid": "BL12", "name": "台北車站", "lat": 25.0478, "lon": 121.517, "codes": [{"code": "BL12"}]},
        }
        liveboard = [
            {"StationID": "BL12", "LineID": "BL", "EstimateTime": 1, "DestinationStationID": "BL23"},
            {"StationID": "BL12", "LineID": "BL", "EstimateTime": 4, "DestinationStationID": "BL01"},
        ]

        def fake_line_path(system, line, src, dst):
            if src == "BL12" and dst == "BL01":
                return ["BL12", "BL11", "BL01"]
            if src == "BL12" and dst == "BL23":
                return ["BL12", "BL13", "BL23"]
            return []

        with (
            mock.patch.object(TdxService, "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch("backend.services.planner_service.tdx_service.get_metro_liveboard", return_value=liveboard),
            mock.patch("backend.services.planner_service.mrt_service._shortest_line_path", side_effect=fake_line_path),
        ):
            wait_min, text = planner._estimate_mrt_wait_min("BL12", "BL", from_code="BL12", to_code="BL01")
        self.assertEqual(wait_min, 4)
        self.assertEqual(text, "約 4 分進站")
        self.assertEqual(estimate_walk_minutes(1000), 17)

    def test_safe_azimuth_accepts_north_and_west(self) -> None:
        self.assertEqual(_safe_azimuth(0), 0.0)
        self.assertEqual(_safe_azimuth(275.5), 275.5)
        self.assertIsNone(_safe_azimuth(-5))
        self.assertIsNone(_safe_azimuth(361))

    def test_geocode_cache_isolated_by_bias_region(self) -> None:
        def fake_photon(q, bias_lat, bias_lon, limit):
            if (bias_lat or 0) > 24:
                return [{"name": "家樂福 桂林店", "lat": 25.038, "lon": 121.506, "address": "台北市"}]
            return [{"name": "家樂福 愛河店", "lat": 22.637, "lon": 120.289, "address": "高雄市"}]

        config.cache_store.set("geocode:v3:25.0:121.5:家樂福", None, 1)
        config.cache_store.set("geocode:v3:22.6:120.3:家樂福", None, 1)
        with (
            mock.patch("backend.services.geocode_service.GOOGLE_PLACES_API_KEY", ""),
            mock.patch("backend.services.geocode_service._safe_photon", side_effect=fake_photon),
            mock.patch("backend.services.geocode_service._safe_nominatim", return_value=[]),
        ):
            tpe = search_address_or_shop("家樂福", bias_lat=25.04, bias_lon=121.52)
            khh = search_address_or_shop("家樂福", bias_lat=22.62, bias_lon=120.30)
        self.assertEqual(tpe["places"][0]["name"], "家樂福 桂林店")
        self.assertEqual(khh["places"][0]["name"], "家樂福 愛河店")

    def test_could_be_taipei_city_accepts_osm_street_address(self) -> None:
        self.assertTrue(_could_be_taipei_city("台北市大安區忠孝東路四段"))
        self.assertTrue(_could_be_taipei_city("松壽路12號"))
        self.assertFalse(_could_be_taipei_city("新北市板橋區縣民大道"))
        self.assertFalse(_could_be_taipei_city("台中市西區公益路"))


class QuotaAndStorageFixesTests(unittest.TestCase):
    def test_billing_query_includes_partition_filter(self) -> None:
        sql = billing_export.build_query("my-proj", "my_ds", datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertIn("_PARTITIONTIME >= TIMESTAMP('2026-11-29 00:00:00')", sql)

    def test_google_usage_pagination(self) -> None:
        page1 = mock.Mock()
        page1.json.return_value = {
            "timeSeries": [{"resource": {"labels": {"method": "m.SearchNearby"}}, "points": [{"value": {"int64Value": "10"}}]}],
            "nextPageToken": "tok2",
        }
        page2 = mock.Mock()
        page2.json.return_value = {
            "timeSeries": [{"resource": {"labels": {"method": "m.SearchNearby"}}, "points": [{"value": {"int64Value": "5"}}]}],
        }
        sess = mock.Mock()
        sess.get.side_effect = [page1, page2]
        now = datetime.now(timezone.utc)
        counts = google_usage._request_counts_by_method(sess, "proj", now - timedelta(hours=1), now)
        self.assertEqual(counts, {"SearchNearby": 15})
        self.assertEqual(sess.get.call_count, 2)

    def test_cache_store_negative_cache_and_ttl(self) -> None:
        doc_ref = mock.Mock()
        doc_snap = mock.Mock()
        doc_snap.exists = False
        doc_ref.get.return_value = doc_snap

        col = mock.Mock()
        col.document.return_value = doc_ref
        client = mock.Mock()
        client.collection.return_value = col

        store = config.CacheStore()
        store._firestore_client = client
        store._backend_name = "firestore"
        self.assertIsNone(store.get("missing-key-xyz"))
        self.assertIsNone(store.get("missing-key-xyz"))
        self.assertEqual(doc_ref.get.call_count, 1)

        store.set("ttl-key", {"v": 1}, ttl_seconds=60)
        written = doc_ref.set.call_args[0][0]
        self.assertIn("expire_at", written)
        self.assertIsInstance(written["expire_at"], datetime)

    def test_rate_limiter_prunes_stale_buckets(self) -> None:
        lim = RateLimiter()
        for i in range(MAX_LIMITER_BUCKETS + 10):
            lim._events[(f"k{i}", "ip")] = [0.0]
        lim.record_failure("fresh", "ip", window_sec=60)
        self.assertLessEqual(len(lim._events), MAX_LIMITER_BUCKETS)


if __name__ == "__main__":
    unittest.main()
