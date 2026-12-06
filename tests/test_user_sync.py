"""Google sign-in sessions and merging personal data across devices (backend/user_sync.py)."""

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

import backend.config as config  # noqa: E402
from backend import user_sync  # noqa: E402
from backend.app import app  # noqa: E402
from backend.security import rate_limiter  # noqa: E402

NOW = 1_800_000_000_000  # ms


class MemoryStore:
    def __init__(self) -> None:
        self.docs: dict = {}

    def sync(self, sub, changes, now_ms):
        merged, _ = user_sync.merge_items(self.docs.get(sub, {}), changes, now_ms)
        self.docs[sub] = merged
        return merged


def _patch_secrets(test: unittest.TestCase, allow=frozenset()) -> None:
    for p in (
        mock.patch.object(config, "AUTH_SESSION_SECRET", "test-secret"),
        mock.patch.object(config, "GOOGLE_OAUTH_CLIENT_ID", "client.apps.googleusercontent.com"),
        mock.patch.object(config, "ALLOWED_LOGIN_EMAILS", allow),
        mock.patch.object(config, "APP_ACCESS_PIN", ""),
    ):
        p.start()
        test.addCleanup(p.stop)


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        _patch_secrets(self)

    def test_round_trip_and_expiry(self) -> None:
        token = user_sync.make_session({"sub": "123", "email": "a@gmail.com"}, now=1000)
        self.assertEqual(user_sync.read_session(token, now=2000)["sub"], "123")
        self.assertIsNone(user_sync.read_session(token, now=1000 + user_sync.SESSION_DAYS * 86400 + 1))

    def test_tampered_or_foreign_tokens_are_refused(self) -> None:
        token = user_sync.make_session({"sub": "123", "email": "a@gmail.com"})
        payload, sig = token.split(".")
        other = user_sync.make_session({"sub": "999", "email": "b@gmail.com"}).split(".")[0]
        self.assertIsNone(user_sync.read_session(f"{other}.{sig}"))
        self.assertIsNone(user_sync.read_session("garbage"))
        with mock.patch.object(config, "AUTH_SESSION_SECRET", "another-host-secret"):
            self.assertIsNone(user_sync.read_session(token))
        with mock.patch.object(config, "AUTH_SESSION_SECRET", ""):
            self.assertIsNone(user_sync.read_session(token))  # sign-in turned off

    def test_allowlist_applies_to_existing_sessions(self) -> None:
        token = user_sync.make_session({"sub": "123", "email": "a@gmail.com"})
        with mock.patch.object(config, "ALLOWED_LOGIN_EMAILS", frozenset({"b@gmail.com"})):
            self.assertIsNone(user_sync.read_session(token))


class MergeTests(unittest.TestCase):
    def test_newer_side_wins_per_item(self) -> None:
        stored = {"twtf_fav_routes": {"a": {"t": 10, "v": {"n": "old"}}, "b": {"t": 50, "v": {"n": "b"}}}}
        changes = {"twtf_fav_routes": {"a": {"t": 20, "v": {"n": "new"}}, "b": {"t": 40, "v": {"n": "stale"}}}}
        merged, changed = user_sync.merge_items(stored, changes, NOW)
        self.assertTrue(changed)
        self.assertEqual(merged["twtf_fav_routes"]["a"]["v"], {"n": "new"})
        self.assertEqual(merged["twtf_fav_routes"]["b"]["v"], {"n": "b"})

    def test_deletion_marks_win_when_newer_and_expire_later(self) -> None:
        t0 = NOW - 1000
        stored = {"twtf_fav_stops": {"p1": {"t": t0, "v": {"name": "x"}}}}
        merged, _ = user_sync.merge_items(stored, {"twtf_fav_stops": {"p1": {"t": t0 + 10, "v": None}}}, NOW)
        self.assertIsNone(merged["twtf_fav_stops"]["p1"]["v"])
        # An old device re-sending the item with its old time does not resurrect it
        merged, changed = user_sync.merge_items(merged, {"twtf_fav_stops": {"p1": {"t": t0 - 5, "v": {"name": "x"}}}}, NOW)
        self.assertFalse(changed)
        later = t0 + 10 + user_sync.TOMBSTONE_DAYS * 86400 * 1000 + 1
        merged, _ = user_sync.merge_items(merged, {}, later)
        self.assertNotIn("twtf_fav_stops", merged)

    def test_clean_changes_rejects_bad_input_and_future_times(self) -> None:
        out = user_sync.clean_changes(
            {"twtf_theme": {"_": {"t": 1, "v": "dark"}}, "twtf_food_notes": {"k": {"t": NOW * 2, "v": {"text": "好吃"}}}},
            NOW,
        )
        self.assertNotIn("twtf_theme", out)  # per-device setting, never synced
        self.assertEqual(out["twtf_food_notes"]["k"]["t"], NOW + user_sync.FUTURE_SLACK_MS)
        for bad in ([1], {"twtf_fav_routes": []}, {"twtf_fav_routes": {"": {"t": 1}}}, {"twtf_fav_routes": {"a": {"t": "x"}}}):
            with self.assertRaises(user_sync.SyncError):
                user_sync.clean_changes(bad, NOW)


class EndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        _patch_secrets(self)
        self.store = MemoryStore()
        p = mock.patch.object(user_sync, "store", self.store)
        p.start()
        self.addCleanup(p.stop)
        rate_limiter.clear("auth_login", "127.0.0.1")
        self.client = app.test_client()

    def login(self, sub="123", email="a@gmail.com") -> str:
        info = {"sub": sub, "email": email, "email_verified": True, "name": "測試"}
        with mock.patch("google.oauth2.id_token.verify_oauth2_token", return_value=info) as verify:
            res = self.client.post("/api/auth/google", json={"credential": "x.y.z"})
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(verify.call_args.args[2], config.GOOGLE_OAUTH_CLIENT_ID)
        self.assertEqual(verify.call_args.kwargs["clock_skew_in_seconds"], user_sync.CLOCK_SKEW_SECONDS)
        return res.get_json()["session"]

    def sync(self, session, changes=None):
        return self.client.post("/api/sync", json={"changes": changes or {}}, headers={"X-User-Session": session})

    def test_two_devices_share_one_account(self) -> None:
        phone = self.login()
        laptop = self.login()
        self.sync(phone, {"twtf_fav_routes": {"r1": {"t": 100, "v": {"route_key": "r1", "name": "660"}}}})
        self.sync(laptop, {"twtf_fav_routes": {"r2": {"t": 200, "v": {"route_key": "r2", "name": "912"}}}})
        data = self.sync(phone).get_json()["data"]
        self.assertEqual(set(data["twtf_fav_routes"]), {"r1", "r2"})

    def test_accounts_are_kept_apart(self) -> None:
        mine = self.login("123", "a@gmail.com")
        theirs = self.login("456", "b@gmail.com")
        self.sync(mine, {"twtf_fav_stops": {"p": {"t": 1, "v": {"name": "西門"}}}})
        self.assertEqual(self.sync(theirs).get_json()["data"], {})

    def test_sync_needs_a_valid_session(self) -> None:
        res = self.sync("bad.token")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.get_json()["code"], "LOGIN_EXPIRED")

    def test_rejected_google_tokens_and_allowlist(self) -> None:
        with mock.patch("google.oauth2.id_token.verify_oauth2_token", side_effect=ValueError("bad aud")):
            res = self.client.post("/api/auth/google", json={"credential": "x"})
            self.assertEqual(res.status_code, 401)
            self.assertEqual(res.get_json()["code"], "LOGIN_FAILED")  # not a PIN problem
        info = {"sub": "1", "email": "x@gmail.com", "email_verified": True}
        with mock.patch.object(config, "ALLOWED_LOGIN_EMAILS", frozenset({"a@gmail.com"})), mock.patch(
            "google.oauth2.id_token.verify_oauth2_token", return_value=info
        ):
            self.assertEqual(self.client.post("/api/auth/google", json={"credential": "x"}).status_code, 403)

    def test_login_off_without_configuration(self) -> None:
        with mock.patch.object(config, "GOOGLE_OAUTH_CLIENT_ID", ""):
            self.assertEqual(self.client.post("/api/auth/google", json={"credential": "x"}).status_code, 503)
            self.assertFalse(self.client.get("/api/health").get_json()["features"]["google_login"])


if __name__ == "__main__":
    unittest.main()
