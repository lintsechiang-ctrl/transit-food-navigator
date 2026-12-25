"""Tests for turnaround-loop bus boarding, exact-plate alighting alerts, boarding alerts, and Web Push crypto."""

from __future__ import annotations

import base64
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.config as config  # noqa: E402
from backend.app import app  # noqa: E402
from backend.services.alert_service import AlertService, WebPushSender  # noqa: E402
from backend.services.bus_service import BusService  # noqa: E402


class WebPushCryptoTests(unittest.TestCase):
    def test_vapid_and_aes128gcm_encryption(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        sender = WebPushSender()
        with mock.patch.object(config.cache_store, "get", return_value=None), mock.patch.object(
            config.cache_store, "set"
        ):
            pub = sender.ensure_keys()
        self.assertTrue(len(pub) >= 80)

        ua_priv = ec.generate_private_key(ec.SECP256R1())
        ua_pub = ua_priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        p256dh = base64.urlsafe_b64encode(ua_pub).rstrip(b"=").decode("ascii")
        auth = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")

        encrypted = sender.encrypt_aes128gcm("準備下車".encode("utf-8"), p256dh, auth)
        # 16B salt + 4B rs + 1B idlen + 65B pubkey = 86B header + ciphertext
        self.assertGreater(len(encrypted), 86)
        auth_hdr = sender._build_vapid_auth("https://fcm.googleapis.com/fcm/send/abc")
        self.assertTrue(auth_hdr.startswith("vapid t="))


class TurnaroundAndAlertTests(unittest.TestCase):
    def _build_loop_bus_service(self) -> BusService:
        svc = BusService()
        raw_routes = {
            "TPE": [
                {
                    "Id": "15173",
                    "nameZh": "912",
                    "departureZh": "深坑",
                    "destinationZh": "市政府",
                    "peakHeadway": "1215",
                    "offPeakHeadway": "1520",
                }
            ],
            "NTPC": [],
        }
        # Simulate 912: gb=0 ends at 市政府(市府) -> 捷運市政府站, gb=1 starts 420m away at 消防局(松仁) -> 深坑國小
        raw_stops = {
            "TPE": [
                {"routeId": "15173", "Id": "1", "nameZh": "深坑站", "seqNo": 0, "goBack": "0", "latitude": 25.001, "longitude": 121.618},
                {"routeId": "15173", "Id": "2", "nameZh": "風動石", "seqNo": 1, "goBack": "0", "latitude": 25.018, "longitude": 121.572},
                {"routeId": "15173", "Id": "3", "nameZh": "市政府(松壽)", "seqNo": 2, "goBack": "0", "latitude": 25.036, "longitude": 121.564},
                {"routeId": "15173", "Id": "4", "nameZh": "市政府(市府)", "seqNo": 3, "goBack": "0", "latitude": 25.0375, "longitude": 121.5638},
                {"routeId": "15173", "Id": "5", "nameZh": "捷運市政府站", "seqNo": 4, "goBack": "0", "latitude": 25.0412, "longitude": 121.5652},
                {"routeId": "15173", "Id": "6", "nameZh": "消防局(松仁)", "seqNo": 5, "goBack": "1", "latitude": 25.0378, "longitude": 121.5678},
                {"routeId": "15173", "Id": "7", "nameZh": "興雅國中", "seqNo": 6, "goBack": "1", "latitude": 25.0355, "longitude": 121.5682},
                {"routeId": "15173", "Id": "8", "nameZh": "萬順寮", "seqNo": 7, "goBack": "1", "latitude": 25.004, "longitude": 121.605},
                {"routeId": "15173", "Id": "9", "nameZh": "深坑國小", "seqNo": 8, "goBack": "1", "latitude": 25.0020, "longitude": 121.6150},
            ],
            "NTPC": [],
        }

        def fake_fetch(city: str, filename: str):
            if filename == "GetRoute.gz":
                return raw_routes[city]
            if filename == "GetStop.gz":
                return raw_stops[city]
            return []

        with mock.patch("backend.services.bus_service._fetch_gz_json", side_effect=fake_fetch):
            svc._static = svc._build_static_index()
        svc._eta_by_stop = {"TPE:4": 120, "TPE:5": 180, "TPE:6": 300}
        svc._buses_by_route_dir = {
            ("TPE:15173", "0"): [
                {
                    "bus_id": "KKA-0955",
                    "low_floor": True,
                    "crowd": None,
                    "nearest_seq": 3,
                    "nearest_pos": 3,
                    "nearest_name": "市政府(市府)",
                    "lat": 25.0375,
                    "lon": 121.5638,
                }
            ],
            ("TPE:15173", "1"): [],
        }
        svc._dynamic_at = 1796170000.0
        return svc

    def test_turnaround_loop_boards_at_6m_stop_instead_of_walking_450m(self) -> None:
        svc = self._build_loop_bus_service()
        with mock.patch.object(svc, "_ensure_ready", return_value=svc._static):
            res = svc.plan_direct_buses(25.03752, 121.56378, 25.0020, 121.6150)

        self.assertGreaterEqual(len(res["poles"]), 1)
        first_pole = res["poles"][0]
        # Must pick 市政府(市府) right next to the user (< 20m), NOT 消防局(松仁) 400m away!
        self.assertEqual(first_pole["name"], "市政府(市府)")
        self.assertLess(first_pole["distance_m"], 25)
        r912 = first_pole["routes"][0]
        self.assertEqual(r912["route_name"], "912")
        self.assertTrue(r912["via_turnaround"])
        self.assertEqual(r912["dest_stop_name"], "深坑國小")

    def test_exact_plate_alighting_alert_tracks_across_turnaround_and_fires(self) -> None:
        svc = self._build_loop_bus_service()
        alerts = AlertService()
        alerts._worker_started = True  # disable background thread in unit test

        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            created = alerts.create_alight_alert(
                client_id="u1",
                route_key="TPE:15173",
                route_name="912",
                bus_id="KKA-0955",
                dest_go_back="1",
                dest_stop_name="深坑國小",
                dest_pos=3,
                dest_lat=25.0020,
                dest_lon=121.6150,
                lead_stops=2,
            )
            # Still at 市政府(市府) (5 stops remaining across turnaround): no alarm yet
            self.assertEqual(created["stops_remaining"], 5)
            self.assertEqual(len(created["events"]), 0)

            # Bus moves onto gb=1 at 萬順寮 (pos=2, 1 stop before 深坑國小 pos=3) -> fires pre-alert!
            svc._buses_by_route_dir[("TPE:15173", "0")] = []
            svc._buses_by_route_dir[("TPE:15173", "1")] = [
                {
                    "bus_id": "KKA-0955",
                    "low_floor": True,
                    "crowd": None,
                    "nearest_seq": 7,
                    "nearest_pos": 2,
                    "nearest_name": "萬順寮",
                    "lat": 25.004,
                    "lon": 121.605,
                }
            ]
            alerts.evaluate_all()
            mid = alerts.list_for_client("u1")[0]
            self.assertEqual(len(mid["events"]), 1)
            self.assertIn("KKA-0955", mid["events"][0]["title"])
            self.assertFalse(mid["completed"])

            # Bus reaches 深坑國小 (pos=3) -> fires arrival alert & marks completed!
            svc._buses_by_route_dir[("TPE:15173", "1")][0].update(
                {"nearest_pos": 3, "nearest_name": "深坑國小", "lat": 25.0020, "lon": 121.6150}
            )
            alerts.evaluate_all()
            done = alerts.list_for_client("u1")[0]
            self.assertTrue(done["completed"])
            self.assertEqual(len(done["events"]), 2)

    def test_boarding_alert_notifies_each_distinct_approaching_bus(self) -> None:
        svc = self._build_loop_bus_service()
        alerts = AlertService()
        alerts._worker_started = True

        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            b = alerts.create_board_alert(
                client_id="u2",
                from_lat=25.03752,
                from_lon=121.56378,
                from_name="市政府",
                to_lat=25.0020,
                to_lon=121.6150,
                to_name="深坑國小",
                lead_minutes=6,
                duration_minutes=45,
            )
            # First bus KKA-0955 is 2 min away -> 1 event fired!
            self.assertEqual(len(b["events"]), 1)
            self.assertIn("912", b["events"][0]["title"])

            # Re-evaluating with same KKA-0955 must NOT spam duplicate notifications
            alerts.evaluate_all()
            b2 = alerts.list_for_client("u2")[0]
            self.assertEqual(len(b2["events"]), 1)

            # Next bus FAA-8888 enters window -> fires a 2nd notification!
            svc._buses_by_route_dir[("TPE:15173", "0")][0]["bus_id"] = "FAA-8888"
            alerts.evaluate_all()
            b3 = alerts.list_for_client("u2")[0]
            self.assertEqual(len(b3["events"]), 2)

    def test_alerts_api_endpoints(self) -> None:
        with mock.patch.object(config, "APP_ACCESS_PIN", ""):
            with app.test_client() as client:
                vk = client.get("/api/alerts/vapid-public-key").get_json()
                self.assertTrue(vk["ok"])
                self.assertTrue(vk["webpush_supported"])

    def test_push_check_sends_now_or_after_a_delay(self) -> None:
        from backend.services.alert_service import alert_service

        sub = {"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": "a", "auth": "b"}}
        with (
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(alert_service.webpush, "deliver_detail", return_value="rejected") as deliver,
            mock.patch("backend.services.alert_service.threading.Timer") as timer,
            app.test_client() as client,
        ):
            now = client.post("/api/alerts/test-push", json={"subscription": sub, "test_id": "check-1"})
            self.assertEqual(now.get_json()["push_state"], "rejected")
            self.assertEqual(deliver.call_args.args[1]["alert_id"], "check-1")
            later = client.post(
                "/api/alerts/test-push", json={"subscription": sub, "test_id": "check-2", "delay_seconds": 999}
            )
            self.assertEqual(later.get_json()["push_state"], "scheduled")
            self.assertEqual(timer.call_args.args[0], 30)
            self.assertEqual(deliver.call_count, 1)
            for bad in ({"test_id": "check-1"}, {"subscription": sub, "test_id": "alert-1"}):
                self.assertEqual(client.post("/api/alerts/test-push", json=bad).status_code, 400)
        with mock.patch.object(config, "APP_ACCESS_PIN", "123456"), app.test_client() as client:
            self.assertEqual(client.post("/api/alerts/test-push", json={}).status_code, 401)

    def test_wrong_server_key_is_told_apart_from_other_failures(self) -> None:
        sender = AlertService().webpush
        sub = {"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": "a", "auth": "b"}}
        with (
            mock.patch("backend.services.alert_service._is_safe_push_endpoint", return_value=True),
            mock.patch.object(sender, "ensure_keys", return_value="pub"),
            mock.patch.object(sender, "encrypt_aes128gcm", return_value=b""),
            mock.patch.object(sender, "_build_vapid_auth", return_value=""),
            mock.patch("backend.services.alert_service.pooled_post") as post,
        ):
            for status, detail, plain in (
                (201, "ok", "ok"), (403, "rejected", "failed"), (410, "gone", "gone"), (500, "failed", "failed"),
            ):
                post.return_value.status_code = status
                self.assertEqual(sender.deliver_detail(sub, {}), detail)
                self.assertEqual(sender.deliver(sub, {}), plain)

    def test_active_alerts_persist_and_reload(self) -> None:
        svc = self._build_loop_bus_service()
        mem: dict[str, object] = {}

        def fake_get(k: str):
            return mem.get(k)

        def fake_set(k: str, v: object, _ttl: int):
            mem[k] = v

        with (
            mock.patch("backend.services.alert_service.cache_store.get", side_effect=fake_get),
            mock.patch("backend.services.alert_service.cache_store.set", side_effect=fake_set),
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            alerts1 = AlertService(load_persisted=True)
            alerts1._worker_started = True
            created = alerts1.create_board_alert(
                client_id="persist-u",
                from_lat=25.03752,
                from_lon=121.56378,
                from_name="市政府",
                to_lat=25.0020,
                to_lon=121.6150,
                to_name="深坑國小",
                lead_minutes=6,
                duration_minutes=45,
            )
            self.assertEqual(len(created["events"]), 1)

            # Simulate process restart: new AlertService instance reloads active alert with set restored
            alerts2 = AlertService(load_persisted=True)
            alerts2._worker_started = True
            with alerts2._lock:
                reloaded_raw = alerts2._alerts.get(created["id"])
                self.assertIsNotNone(reloaded_raw)
                self.assertIsInstance(reloaded_raw["notified_tokens"], set)
            reloaded = alerts2.list_for_client("persist-u")
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0]["id"], created["id"])

            # Expired entries are ignored on reload
            mem["alerts_state:v1"][0]["expires_at"] = 1.0  # type: ignore[index]
            alerts3 = AlertService(load_persisted=True)
            self.assertEqual(alerts3.list_for_client("persist-u"), [])

    def test_stop_boarding_alert_two_stage_escalation(self) -> None:
        svc = self._build_loop_bus_service()
        # Start with bus 5 min (300s) away from 捷運市政府站 (TPE:5)
        svc._eta_by_stop["TPE:5"] = 300
        alerts = AlertService()
        alerts._worker_started = True

        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            a = alerts.create_stop_board_alert(
                client_id="u-stop",
                route_key="TPE:15173",
                route_name="912",
                go_back="0",
                stop_key="TPE:5",
                stop_name="捷運市政府站",
                lead_minutes=6,
                duration_minutes=45,
            )
            # Stage 1: 5 min away <= 6 min lead -> fires 1st lead-time alert
            self.assertEqual(len(a["events"]), 1)
            self.assertIn("912", a["events"][0]["title"])

            # Bus gets closer to 90s (<= 2 min) -> fires 2nd urgent follow-up alert!
            svc._eta_by_stop["TPE:5"] = 90
            alerts.evaluate_all()
            a2 = alerts.list_for_client("u-stop")[0]
            self.assertEqual(len(a2["events"]), 2)
            self.assertIn("即將進站", a2["events"][1]["title"])

    def _alight(self, svc: BusService, alerts: AlertService, **kw):
        args = dict(
            client_id="u1", route_key="TPE:15173", route_name="912", bus_id="KKA-0955", dest_go_back="1",
            dest_stop_name="深坑國小", dest_pos=3, dest_lat=25.0020, dest_lon=121.6150,
        )
        return alerts.create_alight_alert(**{**args, **kw})

    def test_urgent_push_repeats_until_acknowledged(self) -> None:
        svc = self._build_loop_bus_service()
        svc._dynamic_at = time.time()
        alerts = AlertService()
        alerts._worker_started = True
        sent: list[dict] = []
        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
            mock.patch.object(alerts.webpush, "deliver", side_effect=lambda _s, p: sent.append(p) or "ok"),
        ):
            pub = self._alight(svc, alerts, lead_stops=5, subscription={"endpoint": "x"})
            urgent = lambda: [p for p in sent if p["urgent"]]  # noqa: E731
            self.assertEqual(len(urgent()), 1)
            raw = alerts._alerts[pub["id"]]
            self.assertTrue(alerts.has_active_alerts())
            alerts.evaluate_all()
            self.assertEqual(len(urgent()), 1)  # not due yet
            raw["repeat"]["next_at"] = 0
            alerts.evaluate_all()
            self.assertEqual(len(urgent()), 2)
            self.assertFalse(alerts.acknowledge(pub["id"], "wrong"))
            self.assertTrue(alerts.acknowledge(pub["id"], urgent()[0]["ack_token"]))
            self.assertIsNone(raw["repeat"])
            alerts.evaluate_all()
            self.assertEqual(len(urgent()), 2)

    def test_arrival_push_keeps_repeating_after_completion_then_stops(self) -> None:
        svc = self._build_loop_bus_service()
        svc._dynamic_at = time.time()
        alerts = AlertService()
        alerts._worker_started = True
        bus = svc._buses_by_route_dir.pop(("TPE:15173", "0"))[0]
        svc._buses_by_route_dir[("TPE:15173", "1")] = [{**bus, "nearest_pos": 3, "lat": 25.002, "lon": 121.615}]
        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
            mock.patch.object(alerts.webpush, "deliver", return_value="ok"),
        ):
            pub = self._alight(svc, alerts, subscription={"endpoint": "x"})
            raw = alerts._alerts[pub["id"]]
            self.assertTrue(raw["completed"])
            for _ in range(2):
                self.assertTrue(alerts.has_active_alerts())
                raw["repeat"]["next_at"] = 0
                alerts.evaluate_all()
            self.assertIsNone(raw["repeat"])
            self.assertFalse(alerts.has_active_alerts())

    def test_dead_subscription_is_reported_and_not_retried(self) -> None:
        svc = self._build_loop_bus_service()
        alerts = AlertService()
        alerts._worker_started = True
        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
            mock.patch.object(alerts.webpush, "deliver", return_value="gone"),
        ):
            pub = self._alight(svc, alerts, lead_stops=5, subscription={"endpoint": "x"})
            self.assertEqual(alerts.list_for_client("u1")[0]["push_state"], "gone")
            self.assertIsNone(alerts._alerts[pub["id"]]["repeat"])

    def test_missing_bus_warns_once_and_reports_recovery(self) -> None:
        svc = self._build_loop_bus_service()
        svc._dynamic_at = time.time()
        alerts = AlertService()
        alerts._worker_started = True
        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            pub = self._alight(svc, alerts)
            raw = alerts._alerts[pub["id"]]
            gone = svc._buses_by_route_dir[("TPE:15173", "0")]
            svc._buses_by_route_dir[("TPE:15173", "0")] = []
            alerts.evaluate_all()
            self.assertEqual(raw["events"], [])  # a short gap is normal
            raw["lost_since"] -= 91
            alerts.evaluate_all()
            alerts.evaluate_all()
            self.assertEqual(len(raw["events"]), 1)
            self.assertIn("追蹤不到", raw["events"][0]["title"])
            svc._buses_by_route_dir[("TPE:15173", "0")] = gone
            alerts.evaluate_all()
            self.assertIn("恢復", raw["events"][1]["title"])

    def test_old_gps_record_fires_earlier(self) -> None:
        base = {"found": True, "current_go_back": "1", "stops_remaining": 2, "distance_m": 600, "current_stop_name": "x"}
        for age, arrived in ((0.0, False), (50.0, True)):
            svc = self._build_loop_bus_service()
            alerts = AlertService()
            alerts._worker_started = True
            with (
                mock.patch("backend.services.alert_service.bus_service", svc),
                mock.patch.object(svc, "track_bus_for_alighting", return_value={**base, "data_age_s": age}),
            ):
                self.assertEqual(self._alight(svc, alerts)["completed"], arrived)

    def test_expired_alert_says_it_ended(self) -> None:
        svc = self._build_loop_bus_service()
        alerts = AlertService()
        alerts._worker_started = True
        with (
            mock.patch("backend.services.alert_service.bus_service", svc),
            mock.patch.object(svc, "_ensure_ready", return_value=svc._static),
        ):
            pub = self._alight(svc, alerts)
            alerts._alerts[pub["id"]]["expires_at"] = time.time() - 1
            alerts.evaluate_all()
            done = alerts.list_for_client("u1")[0]
            self.assertTrue(done["completed"])
            self.assertIn("已結束", done["events"][-1]["title"])

    def test_ack_endpoint_needs_token_but_not_pin(self) -> None:
        with mock.patch.object(config, "APP_ACCESS_PIN", "123456"), app.test_client() as client:
            resp = client.post("/api/alerts/ack", json={"alert_id": "nope", "ack_token": "nope"})
            self.assertEqual(resp.status_code, 404)
            self.assertEqual(client.get("/api/alerts/ack").status_code, 401)

    def test_food_category_includes_food_court(self) -> None:
        from backend.services.food_service import CATEGORY_TYPES

        self.assertIn("food_court", CATEGORY_TYPES["all"])


if __name__ == "__main__":
    unittest.main()
