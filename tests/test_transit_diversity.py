"""Transfer-hub discovery, plan diversity, food-type filtering and walking estimates."""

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

import backend.services.new_shop_service as ns  # noqa: E402
import backend.services.planner_service as ps  # noqa: E402
from backend.geo import estimate_walk_minutes  # noqa: E402
from backend.services.food_service import is_food_place  # noqa: E402
from backend.services.mrt_service import mrt_service  # noqa: E402

XIMEN = (25.0421, 121.5081)
SHENKENG = (25.0020, 121.6150)


def station(name: str) -> dict:
    return next(s for s in mrt_service._by_system["TRTC"] if s["name"] == name)


def plan(kind: str, bus: str | None, pole: str = "P", routes: list[str] | None = None, mins: int = 50) -> dict:
    legs = []
    if bus:
        names = routes or [bus]
        legs.append(
            {
                "type": "bus_pole",
                "best_route_name": bus,
                "pole": {"name": pole},
                "routes": [{"route_name": n} for n in names],
            }
        )
    return {"id": f"{kind}:{bus}:{pole}", "kind": kind, "legs": legs, "total_min": mins, "transfers": 1}


class RouteFamilyTests(unittest.TestCase):
    def test_families(self) -> None:
        cases = {"666烏塗窟": "666", "666華梵大學": "666", "251區": "251", "212直": "212",
                 "棕18": "棕18", "藍2": "藍2", "795往十分寮(台灣好行-木柵平溪線)": "795", "912": "912"}
        for name, fam in cases.items():
            with self.subTest(name=name):
                self.assertEqual(ps._route_family(name), fam)


class DiversityTests(unittest.TestCase):
    def test_same_bus_line_capped_per_kind(self) -> None:
        plans = [
            plan("mrt_to_bus", "912", "捷運市政府站"),
            plan("mrt_to_bus", "912", "信義松仁路口"),
            plan("mrt_to_bus", "912", "市政府(松壽)"),  # third 912 via MRT: dropped
            plan("mrt_to_bus", "949", "捷運台電大樓站"),
            plan("bus_to_bus", "912", "興雅國中"),  # different kind: kept
        ]
        out = ps._select_diverse_plans(plans, limit=4)
        self.assertEqual([p["legs"][0]["pole"]["name"] for p in out],
                         ["捷運市政府站", "信義松仁路口", "捷運台電大樓站", "興雅國中"])

    def test_multi_line_hub_not_grouped_with_single_line(self) -> None:
        hub_routes = ["679", "660", "666烏塗窟", "819", "795"]
        plans = [
            plan("mrt_to_bus", "679", "南港展覽館"),
            plan("mrt_to_bus", "679", "捷運動物園站"),
            plan("mrt_to_bus", "679", "捷運木柵站", routes=hub_routes),  # hub: own group
        ]
        out = ps._select_diverse_plans(plans, limit=3)
        self.assertIn("捷運木柵站", [p["legs"][0]["pole"]["name"] for p in out])

    def test_tops_up_with_duplicates_in_rank_order(self) -> None:
        plans = [plan("mrt_to_bus", "912", f"P{i}") for i in range(4)]
        out = ps._select_diverse_plans(plans, limit=4)
        self.assertEqual([p["id"] for p in out], [p["id"] for p in plans])


class HubDiscoveryTests(unittest.TestCase):
    def test_hubs_come_from_bus_routes_not_distance(self) -> None:
        """古亭 is far from 深坑 but 949 runs from there; it must be found."""
        guting, shizhengfu = station("古亭"), station("市政府")
        reachable = {"POLE_GUTING": 37.0, "POLE_CITYHALL": 29.0}

        def near(lat, lon, radius):
            if (lat, lon) == (guting["lat"], guting["lon"]):
                return [(180.0, "POLE_GUTING")]
            if (lat, lon) == (shizhengfu["lat"], shizhengfu["lon"]):
                return [(160.0, "POLE_CITYHALL")]
            return [(100.0, "UNRELATED_POLE")]

        planner = ps.PlannerService()
        o_st = planner._nearest_mrt_stations(*XIMEN, max_dist_m=1050.0, limit=1)[0][1]
        with (
            mock.patch.object(ps.bus_service, "reachable_pole_rides", return_value=reachable),
            mock.patch.object(ps.bus_service, "pole_ids_near", side_effect=near),
        ):
            hubs = planner._bus_reachable_hubs(o_st, *XIMEN, *SHENKENG)
        self.assertEqual(sorted(h["name"] for h in hubs), ["古亭", "市政府"])

    def test_bus_to_bus_uses_matching_signature(self) -> None:
        """Regression: planner passed kwargs plan_bus_transfers didn't accept -> HTTP 500."""
        planner = ps.PlannerService()
        with mock.patch.object(ps.bus_service, "plan_bus_transfers", autospec=True, return_value=[]) as m:
            self.assertEqual(planner._build_bus_to_bus_plans(*XIMEN, *SHENKENG, {"660"}), [])
        self.assertEqual(m.call_args.kwargs["exclude_route_names"], {"660"})


class FoodTypeAndWalkTests(unittest.TestCase):
    def test_food_place_filter(self) -> None:
        self.assertTrue(is_food_place({"primaryType": "ramen_restaurant"}))
        self.assertTrue(is_food_place({"types": ["cafe", "point_of_interest"]}))
        self.assertFalse(is_food_place({"primaryType": "barber_shop", "types": ["barber_shop", "point_of_interest"]}))
        self.assertFalse(is_food_place({"types": ["hair_salon", "beauty_salon"]}))
        self.assertTrue(is_food_place({}))  # unknown types: don't hide

    def test_new_shop_scan_skips_barbers(self) -> None:
        area = {"id": "a1", "name": "家", "lat": 25.0, "lon": 121.6, "seen": {}, "baseline_at": None}
        barber = {"id": "B1", "displayName": {"text": "新開幕理髮"}, "location": {"latitude": 25.0005, "longitude": 121.6},
                  "userRatingCount": 5, "formattedAddress": "測試路 1 號", "types": ["barber_shop"], "primaryType": "barber_shop"}
        noodle = {**barber, "id": "N1", "displayName": {"text": "新開幕麵店"}, "types": ["restaurant"], "primaryType": "noodle_shop"}
        state: dict = {"areas": {}, "shops": {}}
        reported = ns.apply_scan_results(state, area, {"B1": barber, "N1": noodle}, {"B1", "N1"}, now=1_000_000)
        self.assertEqual(reported, ["N1"])

    def test_walk_minutes_include_street_detour(self) -> None:
        self.assertEqual(estimate_walk_minutes(30), 1)
        self.assertEqual(estimate_walk_minutes(750), 13)  # 750m x1.25 / 75 m/min = 12.5 -> 13


if __name__ == "__main__":
    unittest.main()
