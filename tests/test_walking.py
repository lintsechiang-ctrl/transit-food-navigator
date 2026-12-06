"""Real walking routes for food results: OSRM table parsing, caching, fallback, food wiring."""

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

import backend.services.food_service as fs  # noqa: E402
import backend.services.walking_service as ws  # noqa: E402

ORIGIN = (25.0378, 121.5072)
DESTS = [(25.0421, 121.5081), (25.0326, 121.5098), (25.0347, 121.5216)]


class _Resp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise ws.requests.HTTPError(str(self.status_code))

    def json(self) -> dict:
        return self._payload


def table(distances: list, durations: list) -> dict:
    return {"code": "Ok", "distances": [[0, *distances]], "durations": [[0, *durations]]}


class WalkingServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        patches = [
            mock.patch.object(ws, "ENABLED", True),
            mock.patch.object(ws, "_down_until", 0.0),
            mock.patch.object(ws.cache_store, "get", side_effect=lambda k: self.store.get(k)),
            mock.patch.object(ws.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_parses_table_and_caches(self) -> None:
        payload = table([557.2, 876.4, 1741.0], [400.0, 721.0, 1380.0])
        with mock.patch.object(ws.requests, "get", return_value=_Resp(payload)) as get:
            first = ws.walking_routes(*ORIGIN, DESTS)
            second = ws.walking_routes(*ORIGIN, DESTS)
        self.assertEqual(first, [(557, 400), (876, 721), (1741, 1380)])
        self.assertEqual(second, first)
        self.assertEqual(get.call_count, 1)  # second call served from cache
        url = get.call_args.args[0]
        self.assertTrue(url.startswith("https://routing.openstreetmap.de/routed-foot/table/v1/foot/121.507200,25.037800;"))

    def test_failure_falls_back_and_cools_down(self) -> None:
        with mock.patch.object(ws.requests, "get", side_effect=ws.requests.Timeout("slow")) as get:
            self.assertEqual(ws.walking_routes(*ORIGIN, DESTS), [None, None, None])
            self.assertEqual(ws.walking_routes(*ORIGIN, DESTS), [None, None, None])
        self.assertEqual(get.call_count, 1)  # cooldown: no retry storm while the service is down

    def test_unreachable_destination_keeps_estimate(self) -> None:
        payload = table([557.0, None, 900.0], [400.0, None, 700.0])
        with mock.patch.object(ws.requests, "get", return_value=_Resp(payload)):
            out = ws.attach_walking(
                [{"lat": la, "lon": lo, "walk_min": 9, "distance_m": 500} for la, lo in DESTS], *ORIGIN
            )
        self.assertEqual([p["walk_source"] for p in out], ["route", "estimate", "route"])
        self.assertEqual(out[0]["walk_min"], 7)  # ceil(400 s / 60)
        self.assertEqual(out[1]["walk_min"], 9)  # estimate untouched

    def test_disabled_never_calls_network(self) -> None:
        with mock.patch.object(ws, "ENABLED", False), mock.patch.object(ws.requests, "get") as get:
            self.assertEqual(ws.walking_routes(*ORIGIN, DESTS), [None, None, None])
        get.assert_not_called()

    def test_many_destinations_are_chunked(self) -> None:
        dests = [(25.03 + i * 0.0001, 121.50) for i in range(60)]

        def fake_get(url, **_kw):
            n = url.count(";")  # destinations in this request
            return _Resp(table([100.0] * n, [80.0] * n))

        with mock.patch.object(ws.requests, "get", side_effect=fake_get) as get:
            out = ws.walking_routes(*ORIGIN, dests)
        self.assertEqual(get.call_count, 2)
        self.assertTrue(all(r == (100, 80) for r in out))


class FoodWalkingWiringTests(unittest.TestCase):
    def test_food_search_attaches_routes(self) -> None:
        osm = {
            "mode": "osm_preview",
            "places": [{"name": "【測試資料】麵店", "lat": DESTS[0][0], "lon": DESTS[0][1], "distance_m": 487, "walk_min": 9}],
            "osm_error": None,
        }
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs.FoodService, "_search_osm_preview", return_value=osm),
            mock.patch.object(fs, "attach_walking", side_effect=lambda places, la, lo: [
                {**p, "walk_m": 557, "walk_min": 7, "walk_source": "route"} for p in places
            ]),
        ):
            res = fs.food_service.search_nearby_food(*ORIGIN, 850)
        self.assertEqual(res["walking_routed"], 1)
        self.assertEqual(res["places"][0]["walk_m"], 557)

    def test_food_search_survives_walking_errors(self) -> None:
        osm = {"mode": "osm_preview", "places": [{"name": "x", "lat": 25.0, "lon": 121.5, "distance_m": 100, "walk_min": 2}], "osm_error": None}
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(fs.FoodService, "_search_osm_preview", return_value=osm),
            mock.patch.object(fs, "attach_walking", side_effect=RuntimeError("boom")),
        ):
            res = fs.food_service.search_nearby_food(*ORIGIN, 850)
        self.assertEqual(res["walking_routed"], 0)
        self.assertEqual(res["places"][0]["walk_min"], 2)


if __name__ == "__main__":
    unittest.main()
