"""Once the free allowance is used up, no endpoint may contact Google Places or Gemini."""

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

import requests  # noqa: E402

import backend.services.food_service as fs  # noqa: E402
import backend.services.geocode_service as geo  # noqa: E402
import backend.services.new_shop_service as shops  # noqa: E402
from backend import config  # noqa: E402
from backend import places_budget as pb  # noqa: E402
from backend.app import app  # noqa: E402

PAID_HOSTS = ("places.googleapis.com", "generativelanguage.googleapis.com")
AREA = {"id": "a1", "name": "【測試資料】", "lat": 24.111, "lon": 120.611}


class NoSpendWhenFullTests(unittest.TestCase):
    def _run_everything(self, *, full: bool, billing_stop: bool = False) -> list[str]:
        """Call every food / place endpoint and return the paid URLs that were contacted."""
        paid: list[str] = []

        def fake_request(_session, method, url, **_kw):
            if any(h in str(url) for h in PAID_HOSTS):
                paid.append(str(url))
            raise requests.ConnectionError("no network in tests")

        def consume(*args, **_kw):
            calls = args[0] if args else 1
            return calls <= 0 or not full

        patches = [
            mock.patch.object(requests.sessions.Session, "request", fake_request),
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "k"),
            mock.patch.object(fs, "GEMINI_API_KEY", "k"),
            mock.patch.object(geo, "GOOGLE_PLACES_API_KEY", "k"),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "k"),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set"),
            mock.patch.object(pb, "places_billing_stop", return_value=billing_stop),
            mock.patch.object(pb.gemini_budget, "try_consume", side_effect=consume),
            mock.patch.object(shops.new_shop_service, "_load", return_value={"areas": {"a1": dict(AREA)}, "shops": {}, "last_scan": 0}),
        ]
        patches += [mock.patch.object(b, "try_consume", side_effect=consume) for b in pb.places_budget.skus.values()]
        for p in patches:
            p.start()
        try:
            self._call_endpoints()
        finally:
            mock.patch.stopall()
        return paid

    def _call_endpoints(self) -> None:
        client = app.test_client()
        base = "/api/food/nearby?lat=24.111&lon=120.611&radius=800"
        for extra in ("", "&mode=gathering", "&mode=cheap&more=1", "&q=%E6%8B%89%E9%BA%B5", "&osm_extra=1"):
            self.assertLess(client.get(base + extra).status_code, 500, extra)
        for body in ({"place_id": "abcdefghijkl", "name": "【測試資料】"}, {"name": "【測試資料】", "lat": 24.111, "lon": 120.611}):
            client.post("/api/food/analyze", json=body)
        client.get("/api/food/new-shops")
        client.post("/api/food/new-shops/scan")
        client.get("/api/geocode/search?q=%E6%B8%AC%E8%A9%A6%E8%B7%AF")

    def test_no_google_call_once_the_allowance_is_used(self) -> None:
        self.assertEqual(self._run_everything(full=True), [])

    def test_no_places_call_after_a_charge_appears(self) -> None:
        paid = self._run_everything(full=False, billing_stop=True)
        self.assertEqual([u for u in paid if "places.googleapis.com" in u], [])

    def test_the_same_requests_do_call_google_while_there_is_room(self) -> None:
        paid = " ".join(self._run_everything(full=False))  # otherwise the tests above prove nothing
        for part in ("searchNearby", "searchText", "/v1/places/abcdefghijkl"):
            self.assertIn(part, paid)


if __name__ == "__main__":
    unittest.main()
