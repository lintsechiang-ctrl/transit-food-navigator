"""Both hosts use one list of watch areas, and an area is never scanned (paid for) twice."""

from __future__ import annotations

import copy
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
import backend.services.new_shop_service as ns  # noqa: E402
from backend import shared_state  # noqa: E402

A = {"id": "a1", "name": "【測試資料】甲", "lat": 24.1, "lon": 120.6, "seen": {}, "baseline_at": None}
B = {"id": "b1", "name": "【測試資料】乙", "lat": 24.2, "lon": 120.7, "seen": {}, "baseline_at": None}


class FakeCloudDoc:
    """The Firestore document, with the real merge / encode behaviour."""

    def __init__(self) -> None:
        self.data: dict | None = None
        self.exists = False

    def get(self, **_kw):
        snap = mock.Mock(exists=self.data is not None)
        snap.to_dict.return_value = copy.deepcopy(self.data)
        return snap

    def set(self, doc, merge=False, **_kw) -> None:
        self.data = {**(self.data or {}), **copy.deepcopy(doc)} if merge else copy.deepcopy(doc)


class SharedNewShopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = FakeCloudDoc()
        self.online = True
        self.local: dict[str, dict] = {"home": {}, "cloud": {}}
        self.svc = {"home": ns.NewShopService(), "cloud": ns.NewShopService()}
        client = mock.Mock()
        client.collection.return_value.document.return_value = self.doc
        client.transaction.return_value.set = lambda ref, d, merge: ref.set(d, merge=merge)
        counter = mock.Mock()
        counter.configured.return_value = True
        counter.client_and_runner.side_effect = lambda: (client, lambda fn: fn()) if self.online else None
        firestore = mock.Mock(transactional=lambda fn: fn)
        cloud_pkg = mock.Mock(firestore=firestore)
        for p in (
            mock.patch.object(shared_state, "shared_counter", counter),
            mock.patch.dict(sys.modules, {"google.cloud": cloud_pkg, "google.cloud.firestore": firestore}),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "k"),
            mock.patch.object(ns.places_budget, "reserve", return_value=None),
            mock.patch.object(ns.cache_store, "get", side_effect=lambda k: self.local[config.HOST_ROLE].get(k)),
            mock.patch.object(ns.cache_store, "set", side_effect=lambda k, v, ttl: self.local[config.HOST_ROLE].__setitem__(k, copy.deepcopy(v))),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.local["home"][ns.STATE_CACHE_KEY] = {"areas": {"a1": dict(A), "b1": dict(B)}, "shops": {}, "last_scan": ns.time.time()}
        self.local["cloud"][ns.STATE_CACHE_KEY] = {"areas": {"a1": dict(A)}, "shops": {}, "last_scan": ns.time.time()}

    def on(self, host: str, method: str, *args, **kwargs):
        with mock.patch.object(config, "HOST_ROLE", host):
            return getattr(self.svc[host], method)(*args, **kwargs)

    def names(self, host: str) -> list[str]:
        return [a["id"] for a in self.on(host, "get_new_shops", allow_scan=False)["areas"]]

    def test_home_starts_the_shared_list_and_cloud_follows(self) -> None:
        self.assertEqual(self.names("cloud"), ["a1"])  # nothing shared yet: cloud must not create it
        self.assertIsNone(self.doc.data)
        self.assertEqual(self.names("home"), ["a1", "b1"])
        self.assertEqual(self.names("cloud"), ["a1", "b1"])
        self.on("cloud", "remove_area", "b1")
        self.assertEqual(self.names("home"), ["a1"])

    def test_each_area_is_scanned_once_for_both(self) -> None:
        self.local["home"][ns.STATE_CACHE_KEY]["last_scan"] = 0
        self.names("home")
        with mock.patch.object(ns, "_fetch_area_places", return_value=({}, set())) as fetch:
            self.on("cloud", "get_new_shops")
            self.on("home", "get_new_shops")
        self.assertEqual(fetch.call_count, 2)  # two areas, once each

    def test_other_host_does_not_scan_during_a_scan(self) -> None:
        self.local["home"][ns.STATE_CACHE_KEY]["last_scan"] = 0
        self.names("home")
        calls: list[str] = []

        def fetch(area):
            calls.append(area["id"])
            if len(calls) == 1:
                self.assertIn("另一台", self.on("cloud", "get_new_shops")["scan_error"])
                self.on("cloud", "remove_area", "b1")  # edited meanwhile: must survive the scan
            return {}, set()

        with mock.patch.object(ns, "_fetch_area_places", side_effect=fetch):
            self.on("home", "get_new_shops")
        self.assertEqual(calls, ["a1", "b1"])
        self.assertEqual(self.names("cloud"), ["a1"])
        self.assertEqual(self.doc.data["claimed_at"], 0)

    def test_offline_shows_last_copy_but_spends_and_changes_nothing(self) -> None:
        self.names("home")
        self.names("cloud")
        self.online = False
        self.local["cloud"][ns.STATE_CACHE_KEY]["last_scan"] = 0
        with mock.patch.object(ns, "_fetch_area_places") as fetch:
            res = self.on("cloud", "get_new_shops")
        fetch.assert_not_called()
        self.assertEqual(len(res["areas"]), 2)
        with self.assertRaises(ValueError):
            self.on("cloud", "remove_area", "a1")


if __name__ == "__main__":
    unittest.main()
