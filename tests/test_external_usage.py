"""The mail-digest Apps Script reports its Gemini calls to /api/usage/gemini-external."""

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
import backend.places_budget as pb  # noqa: E402
from backend.app import app  # noqa: E402
from backend.security import rate_limiter  # noqa: E402

URL = "/api/usage/gemini-external"
REAL_HOST_LIMITS = config.gemini_mail_host_limits


class ExternalUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        patches = [
            mock.patch.object(pb.cache_store, "get", side_effect=lambda k: self.store.get(k)),
            mock.patch.object(pb.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)),
            mock.patch.object(config, "EXTERNAL_USAGE_TOKEN", "test-usage-token"),
            mock.patch.object(config, "APP_ACCESS_PIN", "123456"),  # the PIN gate must not apply here
            mock.patch.object(config, "gemini_mail_host_limits", return_value=(2, 10)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        rate_limiter.clear("usage_token_fail", "127.0.0.1")
        self.client = app.test_client()

    def post(self, token: str = "test-usage-token", **body):
        return self.client.post(URL, json=body or {"calls": 1}, headers={"X-Usage-Token": token} if token else {})

    def test_counts_calls_until_the_allowance_is_spent(self) -> None:
        first = self.post().get_json()
        self.assertTrue(first["allowed"])
        self.assertEqual((first["used_today"], first["daily_limit"]), (1, 2))
        self.assertTrue(self.post().get_json()["allowed"])
        spent = self.post().get_json()
        self.assertFalse(spent["allowed"])
        self.assertIn("AI 信件整理", spent["message"])
        # Food analysis keeps its own, untouched allowance
        self.assertEqual(pb.gemini_budget.status()["used_today"], 0)

    def test_wrong_or_missing_token_is_refused(self) -> None:
        self.assertEqual(self.post(token="").status_code, 401)
        self.assertEqual(self.post(token="nope").status_code, 401)
        with mock.patch.object(config, "EXTERNAL_USAGE_TOKEN", ""):
            self.assertEqual(self.post().status_code, 401)  # disabled until a token is set

    def test_health_reports_mail_usage(self) -> None:
        self.post()
        body = self.client.get("/api/health").get_json()
        self.assertEqual(body["usage"]["gemini_mail"]["used_today"], 1)

    def test_default_split_stays_within_totals(self) -> None:
        home, cloud = REAL_HOST_LIMITS("home"), REAL_HOST_LIMITS("cloud")
        self.assertLessEqual(home[0] + cloud[0], config.GEMINI_MAIL_DAILY_LIMIT)
        self.assertLessEqual(home[1] + cloud[1], config.GEMINI_MAIL_MONTHLY_LIMIT)


if __name__ == "__main__":
    unittest.main()
