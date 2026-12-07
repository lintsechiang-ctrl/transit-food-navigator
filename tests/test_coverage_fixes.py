"""Bus plate numbers for sub-route vehicle IDs, and the food "scan more shops" sub-area search."""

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
import backend.services.bus_service as bsm  # noqa: E402
import backend.services.food_service as fs  # noqa: E402
from backend.services.bus_service import BusService, StaticBusIndex  # noqa: E402


def _stops(n: int, lat0: float) -> list[dict]:
    return [{"seq": i + 1, "pos": i, "name": f"站{i}", "lat": lat0 + i * 0.002, "lon": 121.5} for i in range(n)]


class BusPlateTests(unittest.TestCase):
    def _index(self) -> StaticBusIndex:
        go = _stops(5, 25.00)
        back = list(reversed([{**s, "seq": s["seq"] + 10} for s in _stops(5, 25.00)]))
        back = [{**s, "pos": i} for i, s in enumerate(back)]
        return StaticBusIndex(
            built_at=1.0,
            route_stops={"TPE:16111": {"0": go, "1": back}},
            path_routes={"TPE:157462": "TPE:16111"},
        )

    def _refresh(self, svc: BusService, idx: StaticBusIndex, buses: list[dict]) -> None:
        def fake_fetch(city: str, filename: str) -> list[dict]:
            if city == "TPE" and filename == "GetBusData.gz":
                return buses
            return []

        with mock.patch.object(bsm, "_fetch_gz_json", side_effect=fake_fetch):
            svc._refresh_dynamic(idx)

    def test_vehicle_reported_by_sub_route_id_is_matched(self) -> None:
        svc, idx = BusService(), self._index()
        bus = {"RouteID": "157462", "GoBack": "0", "BusID": "KKA-1191", "Latitude": "25.002", "Longitude": "121.5"}
        self._refresh(svc, idx, [bus])
        found = svc._find_approaching_bus(idx, "TPE:16111", "0", target_seq=4, target_pos=3)
        self.assertEqual(found["bus_id"], "KKA-1191")
        self.assertEqual(found["stops_away"], 2)

    def test_first_stop_of_return_trip_uses_bus_finishing_outbound(self) -> None:
        svc, idx = BusService(), self._index()
        bus = {"RouteID": "16111", "GoBack": "0", "BusID": "EAL-2087", "Latitude": "25.006", "Longitude": "121.5"}
        self._refresh(svc, idx, [bus])
        found = svc._find_approaching_bus(idx, "TPE:16111", "1", target_seq=15, target_pos=0)
        self.assertEqual(found["bus_id"], "EAL-2087")
        self.assertEqual(found["stops_away"], 2)  # outbound pos 3 -> end (pos 4) -> return pos 0

    def test_mid_route_stop_does_not_borrow_other_direction(self) -> None:
        svc, idx = BusService(), self._index()
        bus = {"RouteID": "16111", "GoBack": "0", "BusID": "EAL-2087", "Latitude": "25.006", "Longitude": "121.5"}
        self._refresh(svc, idx, [bus])
        self.assertIsNone(svc._find_approaching_bus(idx, "TPE:16111", "1", target_seq=14, target_pos=4))


def _place(pid: str, lat: float) -> dict:
    return {"id": pid, "displayName": {"text": f"【測試資料】{pid}"}, "formattedAddress": "測試路 1 號",
            "location": {"latitude": lat, "longitude": 121.51}}


class ScanMoreTests(unittest.TestCase):
    def _run(self, budget_left: int, more: bool = True):
        calls = {"n": 0}

        def fake_post(url, headers=None, json=None, **_kw):
            calls["n"] += 1
            n = calls["n"]

            class _Resp:
                def raise_for_status(self) -> None:
                    pass

                def json(self) -> dict:
                    if n <= 2:  # the normal popularity + distance tracks
                        return {"places": [_place("base", 25.04)]}
                    return {"places": [_place("base", 25.04), _place(f"tile{n}", 25.041), _place("far", 25.07)]}

            return _Resp()

        left = {"n": budget_left}

        def consume(_n: int = 1, **_kw) -> bool:
            if left["n"] <= 0:
                return False
            left["n"] -= 1
            return True

        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.cache_store, "get", return_value=None),
            mock.patch.object(fs.cache_store, "set") as cache_set,
            mock.patch.object(fs.places_budget, "require"),
            mock.patch.object(fs.places_budget, "try_consume", side_effect=consume),
            mock.patch.object(fs, "attach_walking", side_effect=lambda p, *_: p),
            mock.patch.object(fs.requests, "post", side_effect=fake_post),
        ):
            res = fs.food_service.search_nearby_food(25.04, 121.51, 850, "all", "", "all", more=more)
        return res, calls["n"], cache_set

    def test_scan_adds_sub_area_shops_inside_radius_only(self) -> None:
        res, n, cache_set = self._run(budget_left=10)
        self.assertEqual(n, 3 + fs.TILE_COUNT)  # popular + nearest + inner-ring popular, then tiles
        ids = [p["place_id"] for p in res["places"]]
        self.assertEqual(ids.count("base"), 1)
        self.assertNotIn("far", ids)  # ~3.3 km away, outside the 850 m radius
        self.assertEqual(res["expanded"]["added"], fs.TILE_COUNT)
        self.assertTrue(res["expanded"]["complete"])
        self.assertTrue(any(c.args[0].startswith("places_tiles:") for c in cache_set.call_args_list))

    def test_scan_stops_when_budget_runs_out_and_is_not_cached(self) -> None:
        res, n, cache_set = self._run(budget_left=3)  # distance + inner-ring tracks, then 1 tile
        self.assertEqual(n, 3 + 1)
        self.assertFalse(res["expanded"]["complete"])
        self.assertFalse(any(c.args[0].startswith("places_tiles:") for c in cache_set.call_args_list))

    def test_normal_search_does_not_scan(self) -> None:
        res, n, _ = self._run(budget_left=10, more=False)
        self.assertEqual(n, 3)  # 850 m range: popular + nearest + inner-ring popular
        self.assertNotIn("expanded", res)

    def test_unknown_category_cannot_create_new_cache_keys(self) -> None:
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(fs.FoodService, "_search_google_places", return_value={"places": []}) as g,
        ):
            fs.food_service._search_nearby_places(25.04, 121.51, 500, "x" * 50)
        self.assertEqual(g.call_args.args[3], "all")

    def test_endpoint_passes_more_flag(self) -> None:
        from backend.app import app

        with (
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(fs.food_service, "search_nearby_food", return_value={"places": []}) as search,
            app.test_client() as client,
        ):
            client.get("/api/food/nearby?lat=25.04&lon=121.51&more=1")
        self.assertTrue(search.call_args.kwargs["more"])


class GeocodeNearbyTests(unittest.TestCase):
    def test_far_results_dropped_when_nearby_ones_exist(self) -> None:
        from backend.services.geocode_service import prefer_nearby

        taipei = {"name": "西門町", "lat": 25.042, "lon": 121.507}
        tainan = {"name": "西門町", "lat": 23.05, "lon": 120.2}
        self.assertEqual(prefer_nearby([taipei, tainan], 25.0355, 121.511), [taipei])
        self.assertEqual(prefer_nearby([tainan], 25.0355, 121.511), [tainan])  # only match: keep it
        self.assertEqual(prefer_nearby([taipei, tainan], None, None), [taipei])


if __name__ == "__main__":
    unittest.main()
