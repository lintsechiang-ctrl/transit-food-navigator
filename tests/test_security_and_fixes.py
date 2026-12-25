"""Additional unit and security tests covering audit fixes (Stages 1-3)."""

from __future__ import annotations

import os
import sys
import time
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
        self.assertIsNone(unauth["usage"]["places"])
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

    def test_cache_store_firestore_encodes_nested_arrays(self) -> None:
        """Firestore rejects arrays inside arrays: values go in as JSON / gzip and round-trip."""
        docs: dict = {}

        class _Ref:
            def __init__(self, doc_id):
                self.doc_id = doc_id

            def set(self, data, timeout=None):
                for v in data.values():  # emulate Firestore's nested-array rule on top-level fields
                    if isinstance(v, list) and any(isinstance(x, list) for x in v):
                        raise ValueError("Cannot convert an array value in an array value")
                docs[self.doc_id] = dict(data)

            def get(self, timeout=None):
                snap = mock.Mock()
                snap.exists = self.doc_id in docs
                snap.to_dict.return_value = docs.get(self.doc_id)
                return snap

        client = mock.Mock()
        client.collection.return_value.document.side_effect = _Ref
        store = config.CacheStore()
        store._firestore_client = client
        store._backend_name = "firestore"

        small = {"hours": {"spans": [[600, 1290], [1320, 1440]]}}
        big = {"stops": [[f"S{i}", "08:00", "08:01"] for i in range(800)]}
        store.set("small-key", small, ttl_seconds=60)
        store.set("big-key", big, ttl_seconds=60)
        self.assertIn("value_json", docs[store._safe_doc_id("small-key")])
        self.assertIsInstance(docs[store._safe_doc_id("big-key")]["value_gz"], bytes)
        self.assertNotIn("value", docs[store._safe_doc_id("big-key")])
        self.assertTrue(store.firestore_status()["ok"])

        store._mem.clear()  # force reads back from "Firestore"
        self.assertEqual(store.get("small-key"), small)
        self.assertEqual(store.get("big-key"), big)

        # Documents written by older versions keep working
        docs[store._safe_doc_id("old-key")] = {"expires_at": time.time() + 60, "value": {"n": 3}}
        self.assertEqual(store.get("old-key"), {"n": 3})

    def test_rate_limiter_prunes_stale_buckets(self) -> None:
        lim = RateLimiter()
        for i in range(MAX_LIMITER_BUCKETS + 10):
            lim._events[(f"k{i}", "ip")] = [0.0]
        lim.record_failure("fresh", "ip", window_sec=60)
        self.assertLessEqual(len(lim._events), MAX_LIMITER_BUCKETS)


class RegressionHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = app.test_client()
        rate_limiter.clear("pin_fail", "all")
        rate_limiter.clear("pin_fail_global", "all")
        rate_limiter.clear("pin_fail", "127.0.0.1")

    def tearDown(self) -> None:
        rate_limiter.clear("pin_fail", "127.0.0.1")
        rate_limiter.clear("pin_fail_global", "all")

    def test_health_pin_rate_limit_and_shared_redaction(self) -> None:
        fake_places = {
            "google": {"total": 10},
            "shared": {"configured": True, "online": True, "error": "secret-shared-err"},
            "methods": {"nearby": {"daily_limit": 10, "monthly_limit": 100, "google": {"total": 7}}},
            "text_pro": {"month_count": 1},
        }
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", "654321"),
            mock.patch.object(config, "EXTERNAL_USAGE_TOKEN", ""),
            mock.patch("backend.app.places_budget.status", return_value=fake_places) as status_mock,
            mock.patch("backend.shared_budget.shared_counter.online", return_value=True),
            mock.patch("backend.shared_budget.shared_counter.read_many") as read_many_mock,
            mock.patch("backend.app.get_billing_usage", return_value={"available": False}),
            mock.patch("backend.app.reconcile", return_value={}),
        ):
            unauth = self.client.get("/api/health").get_json()
            self.assertIsNone(unauth["usage"]["places"])
            read_many_mock.assert_not_called()
            status_mock.assert_not_called()

            for _ in range(5):
                r = self.client.get("/api/health", headers={"X-App-Pin": "wrong"})
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.get_json()["code"], "PIN_INVALID")
            r6 = self.client.get("/api/health", headers={"X-App-Pin": "wrong"})
            self.assertEqual(r6.status_code, 429)
            self.assertEqual(r6.get_json()["code"], "PIN_LOCKED")

            rate_limiter.clear("pin_fail", "127.0.0.1")
            ok_resp = self.client.get("/api/health", headers={"X-App-Pin": "654321"})
            self.assertEqual(ok_resp.status_code, 200)
            read_many_mock.assert_called_once()
            keys_read = read_many_mock.call_args[0][0]
            self.assertNotIn("gemini", keys_read)
            self.assertNotIn("exa", keys_read)
            self.assertNotIn("tavily", keys_read)
            self.assertNotIn("gemini_mail", keys_read)

    def test_tailscale_cors_exact_host_match(self) -> None:
        from backend.app import _allowed_cors_origin

        with (
            mock.patch.object(config, "ALLOW_TAILSCALE_CORS", True),
            mock.patch.object(config, "TAILSCALE_CORS_SUFFIX", "pc.tail123.ts.net"),
        ):
            self.assertEqual(_allowed_cors_origin("https://pc.tail123.ts.net"), "https://pc.tail123.ts.net")
            self.assertEqual(_allowed_cors_origin("https://api.pc.tail123.ts.net"), "https://api.pc.tail123.ts.net")
            self.assertIsNone(_allowed_cors_origin("https://evilpc.tail123.ts.net"))

    def test_cloud_accepts_its_peer_home_pc_only(self) -> None:
        from backend.app import _allowed_cors_origin

        with (
            mock.patch.object(config, "ALLOW_TAILSCALE_CORS", False),
            mock.patch.object(config, "PEER_API_URL", "https://home.tail123.ts.net"),
        ):
            self.assertEqual(_allowed_cors_origin("https://home.tail123.ts.net/"), "https://home.tail123.ts.net")
            self.assertIsNone(_allowed_cors_origin("https://other.tail123.ts.net"))

    def test_cache_store_preserves_persistent_keys_under_eviction(self) -> None:
        store = config.CacheStore.__new__(config.CacheStore)
        import collections, threading, time
        store._lock = threading.Lock()
        store._mem = collections.OrderedDict()
        store._neg_until = {}
        store._firestore_client = None
        store._backend_name = "memory"

        now = time.time()
        with store._lock:
            store._mem_put_locked("places_budget:v1", now + 86400, {"used": 99}, now=now)
            store._mem_put_locked("expired:old", now - 10, {"x": 1}, now=now)
            for i in range(config.MEM_CACHE_MAX_ITEMS + 25):
                store._mem_put_locked(f"tmp:{i}", now + 600, i, now=now)

        self.assertIn("places_budget:v1", store._mem)
        self.assertNotIn("expired:old", store._mem)
        self.assertLessEqual(len(store._mem), config.MEM_CACHE_MAX_ITEMS)

    def test_rate_limiter_preserves_pin_buckets_on_flood(self) -> None:
        lim = RateLimiter()
        lim.record_failure("pin_fail", "1.2.3.4", window_sec=600)
        lim.record_failure("pin_fail_global", "all", window_sec=600)
        for i in range(MAX_LIMITER_BUCKETS + 50):
            lim.allow("other_bucket", f"ip-{i}", limit=5, window_sec=60)
        self.assertIn(("pin_fail", "1.2.3.4"), lim._events)
        self.assertIn(("pin_fail_global", "all"), lim._events)

    def test_bus_partial_city_failure_keeps_cached_city(self) -> None:
        from backend.services.bus_service import BusService, StaticBusIndex

        svc = BusService()
        idx = StaticBusIndex(built_at=1.0)
        svc._eta_by_stop = {"NTPC:stop1": 120, "TPE:stop1": 60}
        svc._buses_by_route_dir = {("NTPC:100", "0"): [{"bus_id": "OLD-N"}], ("TPE:307", "0"): [{"bus_id": "OLD-T"}]}
        svc._dynamic_at = 0.0

        def fake_fetch(city, filename):
            if city == "NTPC":
                raise RuntimeError("ntpc down")
            if filename == "GetEstimateTime.gz":
                return [{"StopID": "stop1", "EstimateTime": 30}]
            return []

        with mock.patch("backend.services.bus_service._fetch_gz_json", side_effect=fake_fetch):
            svc._refresh_dynamic(idx)

        self.assertEqual(svc._eta_by_stop.get("NTPC:stop1"), 120)
        self.assertEqual(svc._eta_by_stop.get("TPE:stop1"), 30)
        self.assertIn(("NTPC:100", "0"), svc._buses_by_route_dir)

    def test_review_growth_uses_taipei_day(self) -> None:
        from backend.services.food_service import FoodService

        # 2026-12-07 16:30 UTC == 2026-12-08 00:30 UTC+8
        now = datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc).timestamp()
        tpe_day = int((now + 8 * 3600) // 86400)
        growth = FoodService.review_growth([[tpe_day - 7, 100]], 114, now=now)
        self.assertIsNotNone(growth)
        self.assertEqual(growth["days"], 7)

    def test_new_shop_partial_grid_failure_keeps_ok_results(self) -> None:
        from backend.services.new_shop_service import _fetch_area_places

        calls = 0

        def fake_post(url, body):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("one grid tile blipped")
            return [{"id": f"p{calls}", "displayName": {"text": f"Shop {calls}"}}]

        with mock.patch("backend.services.new_shop_service._post_places", side_effect=fake_post):
            found, _ = _fetch_area_places({"lat": 25.04, "lon": 121.52})
        self.assertGreaterEqual(len(found), 4)

    def test_push_ssrf_blocks_non_fcm_googleapis_and_ports(self) -> None:
        self.assertFalse(_is_safe_push_endpoint("https://storage.googleapis.com/bucket"))
        self.assertFalse(_is_safe_push_endpoint("https://fcm.googleapis.com:8443/fcm/send/a"))
        self.assertFalse(_is_safe_push_endpoint("https://fcm.googleapis.com:99999/fcm/send/a"))
        self.assertFalse(_is_safe_push_endpoint("https://fcm.googleapis.com:abc/fcm/send/a"))
        with mock.patch(
            "backend.services.alert_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("100.64.0.1", 443))],
        ):
            self.assertFalse(_is_safe_push_endpoint("https://fcm.googleapis.com/fcm/send/cgnat"))

    def test_bus_partial_feed_keeps_buses_when_busdata_fails(self) -> None:
        from backend.services.bus_service import BusService, StaticBusIndex

        svc = BusService()
        idx = StaticBusIndex(built_at=1.0)
        svc._eta_by_stop = {"NTPC:stop1": 120, "TPE:stop1": 60}
        svc._buses_by_route_dir = {("NTPC:100", "0"): [{"bus_id": "OLD-N"}], ("TPE:307", "0"): [{"bus_id": "OLD-T"}]}
        svc._dynamic_at = 0.0

        def fake_fetch(city, filename):
            if city == "NTPC" and filename == "GetBusData.gz":
                raise RuntimeError("ntpc busdata down")
            if filename == "GetEstimateTime.gz":
                return [{"StopID": "stop1", "EstimateTime": 30}]
            return []

        with mock.patch("backend.services.bus_service._fetch_gz_json", side_effect=fake_fetch):
            svc._refresh_dynamic(idx)

        self.assertIn(("NTPC:100", "0"), svc._buses_by_route_dir)
        self.assertEqual(svc._eta_by_stop.get("NTPC:stop1"), 120)
        self.assertEqual(svc._eta_by_stop.get("TPE:stop1"), 30)

    def test_rate_limiter_prunes_expired_pin_entries_only_after_24h(self) -> None:
        lim = RateLimiter()
        lim._events[("pin_fail", "old-ip")] = lim._events.setdefault(("pin_fail", "old-ip"), __import__("collections").deque())
        lim._events[("pin_fail", "old-ip")].append(-100000.0)
        lim.record_failure("usage_token_fail", "1.1.1.1", window_sec=600)
        for i in range(MAX_LIMITER_BUCKETS + 20):
            lim.allow("other_bucket", f"ip-{i}", limit=5, window_sec=60)
        self.assertNotIn(("pin_fail", "old-ip"), lim._events)
        self.assertIn(("usage_token_fail", "1.1.1.1"), lim._events)

    def test_guest_pin_allows_transit_but_hides_billing_and_watch_areas(self) -> None:
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", "owner-pin"),
            mock.patch.object(config, "GUEST_ACCESS_PINS", ("guest-a", "guest-b")),
            mock.patch("backend.app.get_billing_usage", return_value={"available": True, "net_cost": 99}) as bill_mock,
        ):
            # Guest can query normal transit endpoints
            r_mrt = self.client.get("/api/mrt/stations?system=TRTC", headers={"X-App-Pin": "guest-a"})
            self.assertEqual(r_mrt.status_code, 200)

            # Guest /api/health hides billing, places usage, peer_url, and reports pin_role=guest
            r_health = self.client.get("/api/health", headers={"X-App-Pin": "guest-b"})
            self.assertEqual(r_health.status_code, 200)
            body = r_health.get_json()
            self.assertEqual(body["features"]["pin_role"], "guest")
            self.assertEqual(body["features"]["peer_url"], "")
            self.assertIsNone(body["usage"]["billing"])
            self.assertIsNone(body["usage"]["places"])
            bill_mock.assert_not_called()

            # Guest cannot see or modify owner's watch areas (home/office privacy)
            r_ns = self.client.get("/api/food/new-shops", headers={"X-App-Pin": "guest-a"})
            self.assertEqual(r_ns.status_code, 200)
            ns_json = r_ns.get_json()
            self.assertTrue(ns_json["restricted"])
            self.assertEqual(ns_json["areas"], [])
            self.assertEqual(ns_json["shops"], [])

            self.assertEqual(
                self.client.post("/api/food/new-shops/scan", headers={"X-App-Pin": "guest-a"}).status_code, 403
            )
            self.assertEqual(
                self.client.post(
                    "/api/food/watch-areas",
                    json={"name": "家", "lat": 25.04, "lon": 121.52},
                    headers={"X-App-Pin": "guest-a"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.delete("/api/food/watch-areas/area1", headers={"X-App-Pin": "guest-a"}).status_code, 403
            )

    def test_food_app_token_opens_food_only(self) -> None:
        token = "t" * 40
        head = {"X-Food-App-Token": token}
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", "owner-pin"),
            mock.patch.object(config, "FOOD_APP_TOKEN", token),
            mock.patch("backend.app.food_service.search_nearby_food", return_value={"places": []}),
        ):
            self.assertEqual(self.client.get("/api/food/nearby?lat=25&lon=121.5", headers=head).status_code, 200)
            usage = self.client.get("/api/food/usage", headers=head)
            self.assertEqual(usage.status_code, 200)
            self.assertIn("skus", usage.get_json()["places"])
            self.assertEqual(self.client.get("/api/food/usage").status_code, 401)
            self.assertEqual(self.client.get("/api/food/usage", headers={"X-Food-App-Token": "x" * 40}).status_code, 401)
            for path in ("/api/mrt/stations?system=TRTC", "/api/alerts", "/api/sync"):
                self.assertEqual(self.client.get(path, headers=head).status_code, 401, path)
            with mock.patch.object(config, "FOOD_APP_TOKEN", "short"):
                r = self.client.get("/api/food/usage", headers={"X-Food-App-Token": "short"})
                self.assertEqual(r.status_code, 401)

    def test_guest_pin_revoked_immediately_when_removed(self) -> None:
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", "owner-pin"),
            mock.patch.object(config, "GUEST_ACCESS_PINS", ()),
        ):
            resp = self.client.get("/api/mrt/stations?system=TRTC", headers={"X-App-Pin": "guest-a"})
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.get_json()["code"], "PIN_INVALID")


if __name__ == "__main__":
    unittest.main()
