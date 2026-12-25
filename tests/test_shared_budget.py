"""Shared Firestore Places counter: one pool for both hosts, safe fallback when offline."""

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
from backend.shared_budget import next_counter  # noqa: E402


class FakeShared:
    """In-memory stand-in for shared_budget.SharedCounter using the real update rule."""

    def __init__(self, host: str = "home") -> None:
        self.docs: dict = {}
        self.is_online = True
        self.host = host

    def configured(self) -> bool:
        return True

    def online(self) -> bool:
        return self.is_online

    def last_error(self) -> str:
        return ""

    def consume(self, key, calls, **kw):
        if not self.is_online:
            return None
        allowed, doc, write = next_counter(self.docs.get(key), calls, host=self.host, **kw)
        if write:
            self.docs[key] = doc
        return allowed, doc

    def read(self, key):
        return self.docs.get(key) if self.is_online else None


class SharedBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        self.fake = FakeShared()
        patches = [
            mock.patch.object(pb.cache_store, "get", side_effect=lambda k: self.store.get(k)),
            mock.patch.object(pb.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)),
            mock.patch.object(pb, "shared_counter", self.fake),
            # Small numbers: shared pool 10/day, 20/month; this host's fixed share 4/day, 8/month
            mock.patch.object(config, "places_sku_total", side_effect=lambda f: (10, 20)),
            mock.patch.object(config, "places_sku_host_limits", side_effect=lambda f, r="": (4, 8)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.budget = pb.places_budget.skus["nearby_enterprise"]

    def test_online_host_can_use_whole_shared_pool(self) -> None:
        for _ in range(10):
            self.assertTrue(self.budget.try_consume(1))  # far past this host's share of 4
        self.assertFalse(self.budget.try_consume(1))  # shared daily cap 10
        st = self.budget.status()
        self.assertEqual((st["mode"], st["used_today"], st["daily_limit"]), ("shared", 10, 10))
        self.assertFalse(self.budget.blocked_here())  # the other host shares the same pool

    def test_both_hosts_count_on_one_counter(self) -> None:
        self.assertTrue(self.budget.try_consume(6))
        self.fake.host = "cloud"
        self.assertTrue(self.budget.try_consume(4))
        self.assertFalse(self.budget.try_consume(1))
        doc = self.fake.docs["places_nearby_enterprise"]
        self.assertEqual(doc["hosts"]["home"]["month_count"], 6)
        self.assertEqual(doc["hosts"]["cloud"]["month_count"], 4)

    def test_offline_falls_back_to_share_from_last_seen_total(self) -> None:
        self.assertTrue(self.budget.try_consume(3))  # shared now 3 today
        self.fake.is_online = False
        self.assertTrue(self.budget.try_consume(1))  # 3 + 1 <= share 4
        self.assertFalse(self.budget.try_consume(1))  # 3 + 1 + 1 > 4
        self.assertEqual(self.budget.status()["mode"], "shared_offline")
        # Back online: the offline call is added to the shared counter
        self.fake.is_online = True
        self.assertTrue(self.budget.try_consume(1))
        self.assertEqual(self.fake.docs["places_nearby_enterprise"]["day_count"], 5)

    def test_offline_block_is_not_reported_as_used_up(self) -> None:
        self.assertTrue(self.budget.try_consume(5))  # past this host's share, far below the shared 10
        self.fake.is_online = False
        self.assertFalse(self.budget.try_consume(1))  # can't check the total: still spends nothing
        self.assertEqual(self.budget.exhausted_message(), pb.OFFLINE_MESSAGE)
        self.fake.is_online = True
        self.assertTrue(self.budget.try_consume(5))
        self.fake.is_online = False
        self.assertFalse(self.budget.try_consume(1))
        self.assertIn("已用完", self.budget.exhausted_message())  # it really was full when last seen

    def test_one_slow_answer_retries_soon_repeated_ones_back_off(self) -> None:
        from backend import shared_budget as sb

        counter = sb.SharedCounter()
        waits = []
        for _ in range(2):
            counter.note_error(TimeoutError())
            waits.append(round(counter._offline_until - sb.time.time()))
        counter._run(lambda: None)  # an answer: healthy again
        counter.note_error(TimeoutError())
        waits.append(round(counter._offline_until - sb.time.time()))
        self.assertEqual(waits, [8, 60, 8])

    def test_new_counter_starts_from_existing_usage(self) -> None:
        with mock.patch.object(pb.places_budget, "method_usage", return_value={"today": 2, "month": 15}):
            self.assertTrue(self.budget.try_consume(1))
        doc = self.fake.docs["places_nearby_enterprise"]
        self.assertEqual((doc["day_count"], doc["month_count"]), (3, 16))

    def test_refund_gives_calls_back_to_shared_counter(self) -> None:
        self.assertTrue(self.budget.try_consume(3))
        self.budget.refund(2)
        self.assertEqual(self.fake.docs["places_nearby_enterprise"]["day_count"], 1)

    def test_without_credentials_behaves_like_fixed_share(self) -> None:
        with mock.patch.object(self.fake, "configured", return_value=False):
            for _ in range(4):
                self.assertTrue(self.budget.try_consume(1))
            self.assertFalse(self.budget.try_consume(1))
            self.assertEqual(self.budget.status()["mode"], "local")


class NextCounterTests(unittest.TestCase):
    def test_rollover_and_refusal_writes_nothing(self) -> None:
        kw = {"day": "2026-12-05", "month": "2026-12", "daily_limit": 5, "monthly_limit": 9}
        ok, doc, write = next_counter({"month": "2026-12", "day": "2026-12-04", "month_count": 9, "day_count": 5}, 1, **kw)
        self.assertEqual((ok, write, doc["day_count"]), (False, False, 0))
        ok, doc, write = next_counter({"month": "2026-11", "day": "2026-11-30", "month_count": 9, "day_count": 5}, 1, **kw)
        self.assertEqual((ok, write, doc["month_count"], doc["day_count"]), (True, True, 1, 1))


if __name__ == "__main__":
    unittest.main()
