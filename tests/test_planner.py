"""Planner ranking tests: inactive-route filtering, special-route avoidance, detour rejection."""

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

from backend.services.bus_service import bus_service  # noqa: E402
import backend.services.planner_service as ps  # noqa: E402
from backend.services.mrt_service import mrt_service  # noqa: E402
from backend.services.planner_service import (  # noqa: E402
    TRANSFER_PENALTY_MIN,
    PlannerService,
    _is_forward_hub,
    _rank_score,
    _usable_routes,
)

# 小南門 → 捷運台北車站 (the demo commute)
FROM = (25.0378, 121.5072)
TO = (25.0463, 121.5175)


def _route(name: str, eta_sec, status: str = "eta", ride_min: int = 6) -> dict:
    return {
        "route_key": f"TPE:{name}",
        "route_name": name,
        "go_back": "0",
        "headsign": "測試",
        "eta": {"seconds": eta_sec, "status": status, "label": "", "sort_key": eta_sec or 900000},
        "est_ride_min": ride_min,
        "stops_count": 3,
        "dest_stop_name": "下車站",
        "dest_distance_m": 120,
    }


def _station(code: str) -> dict:
    for st in mrt_service._by_system["TRTC"]:
        if any(c["code"] == code for c in st.get("codes", [])):
            return st
    raise KeyError(code)


class RouteFilteringTests(unittest.TestCase):
    def test_usable_routes_drops_inactive(self) -> None:
        routes = [
            _route("307", 240),
            _route("246預", None, status="not_operating"),
            _route("212夜", None, status="not_departed"),
            _route("604", None, status="last_passed"),
        ]
        names = [r["route_name"] for r in _usable_routes(routes)]
        self.assertEqual(names, ["307", "212夜"])

    def test_pick_avoids_tourist_bus_when_regular_exists(self) -> None:
        routes = [_route("965(台灣好行-九份金瓜石線)", 60), _route("307", 300)]
        _, best = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=1)
        self.assertEqual(best["route_name"], "307")

    def test_pick_falls_back_to_tourist_bus_if_only_option(self) -> None:
        routes = [_route("臺北觀光巴士紅線", 300)]
        _, best = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=1)
        self.assertEqual(best["route_name"], "臺北觀光巴士紅線")

    def test_pick_prefers_earliest_arrival_not_earliest_bus(self) -> None:
        # Bus A comes in 3 min but rides 20 min; bus B comes in 5 min and rides 6 min.
        routes = [_route("A", 180, ride_min=20), _route("B", 300, ride_min=6)]
        _, best = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=1)
        self.assertEqual(best["route_name"], "B")

    def test_pick_ignores_bus_that_leaves_before_rider_reaches_pole(self) -> None:
        # Rider reaches the pole in 10 minutes; a bus 2 minutes away is not catchable.
        routes = [_route("A", 120), _route("B", 900)]
        wait_min, best = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=10)
        self.assertEqual(best["route_name"], "B")
        self.assertEqual(wait_min, 5)

    def test_pick_does_not_wait_hours_for_long_horizon_eta_outlier(self) -> None:
        # At a transfer stop reached in 20m, a 172m outlier (e.g. 660) must not beat
        # frequent routes (e.g. 819/666/679) whose current bus already passed.
        routes = [
            {**_route("660", 172 * 60, ride_min=20), "est_headway_min": 20},
            {**_route("819", 300, ride_min=20), "est_headway_min": 10},
            {**_route("679", 480, ride_min=20), "est_headway_min": 12},
        ]
        wait_min, best = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=20, multi_route_pool=True)
        self.assertLessEqual(wait_min, 10)
        self.assertIn(best["route_name"], {"819", "679", "660"})

    def test_low_frequency_route_trusts_live_countdown_up_to_an_hour(self) -> None:
        # 660 every ~40 min: a live 45-minute countdown is real, not an outlier.
        routes = [{**_route("660", 45 * 60, ride_min=20), "est_headway_min": 40}]
        wait_min, _ = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=2)
        self.assertEqual(wait_min, 43)

    def test_frequent_route_long_countdown_still_treated_as_outlier(self) -> None:
        routes = [{**_route("307", 70 * 60, ride_min=20), "est_headway_min": 8}]
        wait_min, _ = PlannerService._pick_bus_wait_and_best(routes, reach_pole_min=2)
        self.assertEqual(wait_min, 8)


class RankingTests(unittest.TestCase):
    def test_transfer_penalty_ranks_direct_first_on_near_tie(self) -> None:
        transfer_plan = {"total_min": 11, "transfers": 1}
        direct_plan = {"total_min": 12, "transfers": 0}
        self.assertGreater(_rank_score(transfer_plan), _rank_score(direct_plan))
        self.assertEqual(_rank_score(transfer_plan), 11 + TRANSFER_PENALTY_MIN)

    def test_detour_hub_rejected(self) -> None:
        longshan = _station("BL10")  # 龍山寺: south-west of 小南門, away from 台北車站
        ximen = _station("BL11")  # 西門: on the way
        self.assertFalse(_is_forward_hub(*FROM, longshan, *TO))
        self.assertTrue(_is_forward_hub(*FROM, ximen, *TO))

    def test_bus_to_mrt_never_routes_via_backward_hub(self) -> None:
        def fake_direct(from_lat, from_lon, to_lat, to_lon, **_kw):
            return {
                "poles": [
                    {
                        "pole_id": "P1",
                        "name": "小南門",
                        "address": "",
                        "compass": {"label": "往南", "short": "南", "arrow": "↓"},
                        "lat": FROM[0],
                        "lon": FROM[1],
                        "distance_m": 45,
                        "walk_min": 1,
                        "summary": "",
                        "routes": [_route("965(台灣好行-九份金瓜石線)", 120), _route("658", 120)],
                    }
                ]
            }

        planner = PlannerService()
        with mock.patch.object(bus_service, "plan_direct_buses", side_effect=fake_direct):
            plans = planner._build_bus_to_mrt_plans(*FROM, *TO)
        for plan in plans:
            self.assertNotIn("龍山寺", plan["kind_label"])
            bus_leg = next(leg for leg in plan["legs"] if leg["type"] == "bus_pole")
            self.assertEqual(bus_leg["best_route_name"], "658")

    def test_bus_only_excludes_bus_to_bus_transfers(self) -> None:
        planner = PlannerService()
        fake_b2b = [
            {
                "id": "b2b:P1:P2",
                "kind": "bus_to_bus",
                "kind_label": "🚌 公車轉乘公車",
                "total_min": 42,
                "transfers": 1,
                "total_walk_m": 250,
                "summary_text": "先搭 20 再轉 912",
                "legs": [],
            }
        ]
        with (
            mock.patch.object(bus_service, "plan_direct_buses", return_value={"poles": []}),
            mock.patch.object(planner, "_build_bus_to_bus_plans", return_value=fake_b2b) as b2b_mock,
        ):
            res = planner.plan_trip(25.042, 121.508, 25.001, 121.615, priority="bus_only")
        b2b_mock.assert_not_called()
        self.assertEqual(res["plans"], [])


class OppositeStopMatchingTests(unittest.TestCase):
    def _make_detail(self, opp_stop: dict) -> dict:
        from backend.services.bus_service import BusService, StaticBusIndex

        svc = BusService()
        idx = StaticBusIndex(built_at=0.0)
        rk = "TPE:912"
        idx.routes[rk] = {
            "route_key": rk,
            "city": "TPE",
            "id": "912",
            "name": "912",
            "departure": "深坑",
            "destination": "捷運市政府站",
        }
        s0 = {
            "stop_key": "TPE:S0",
            "city": "TPE",
            "stop_id": "S0",
            "route_key": rk,
            "route_id": "912",
            "name": "變電所",
            "go_back": "0",
            "seq": 1,
            "stop_no": 1,
            "lat": 25.0020,
            "lon": 121.6100,
            "address": "北深路三段",
            "compass": {"label": "往西", "short": "西", "arrow": "←"},
            "next_stops": [],
        }
        s1 = {
            "stop_key": "TPE:S1",
            "city": "TPE",
            "stop_id": "S1",
            "route_key": rk,
            "route_id": "912",
            "name": opp_stop["name"],
            "go_back": "1",
            "seq": 1,
            "stop_no": 1,
            "lat": opp_stop["lat"],
            "lon": opp_stop["lon"],
            "address": opp_stop.get("address", ""),
            "compass": {"label": "往東", "short": "東", "arrow": "→"},
            "next_stops": [],
        }
        idx.route_stops[rk] = {"0": [s0], "1": [s1]}
        with mock.patch.object(svc, "_ensure_ready", return_value=idx):
            return svc.get_route_detail(rk, user_lat=25.0020, user_lon=121.6100)

    def test_far_different_name_stop_is_not_paired_as_opposite(self) -> None:
        # ~350m away and different name -> should not show misleading opposite warning
        detail = self._make_detail({"name": "草地頭", "lat": 25.0052, "lon": 121.6100})
        self.assertIsNone(detail["directions"]["0"]["opposite_stop"])

    def test_nearby_same_name_stop_is_paired_as_opposite(self) -> None:
        # ~65m across road with same name -> paired as opposite
        detail = self._make_detail({"name": "變電所", "lat": 25.0026, "lon": 121.6100})
        opp = detail["directions"]["0"]["opposite_stop"]
        self.assertIsNotNone(opp)
        self.assertEqual(opp["name"], "變電所")


class V23CalibrationTests(unittest.TestCase):
    def test_mrt_graph_official_transfer_weights_differ_by_station(self) -> None:
        from backend.services.mrt_service import mrt_service
        from backend.services.planner_service import MrtGraph

        g = MrtGraph(mrt_service._by_system["TRTC"])
        # Cross-platform transfer at 古亭 (G09 <-> O05) must be faster than
        # elevated transfer at 忠孝復興 (BL15 <-> BR10) and out-of-gate 板橋 (BL07 <-> Y16)
        w_guting = g._transfer_minutes("G09", "O05")
        w_fuxing = g._transfer_minutes("BL15", "BR10")
        w_banqiao = g._transfer_minutes("BL07", "Y16")
        self.assertLess(w_guting, w_fuxing)
        self.assertLess(w_fuxing, w_banqiao)

    def test_bus_live_segment_calibration_and_headway_parsing(self) -> None:
        from backend.services.bus_service import BusService, StaticBusIndex, _parse_headway_min

        # Headway parsing from descriptive fields and timetables
        self.assertEqual(_parse_headway_min("", "", "尖峰10-15分 離峰20-30分", ""), 12)
        self.assertEqual(_parse_headway_min("", "", "", "0800 0830 0900 0930 1000"), 30)

        # Live ETA delta calibration
        svc = BusService()
        idx = StaticBusIndex(built_at=0.0)
        rk = "TPE:TEST1"
        stops = [
            {"stop_key": "TPE:A", "seq": 1, "lat": 25.000, "lon": 121.500, "static_seg_min": 0.0, "cum_min": 0.0},
            {"stop_key": "TPE:B", "seq": 2, "lat": 25.003, "lon": 121.500, "static_seg_min": 1.5, "cum_min": 1.5},
            {"stop_key": "TPE:C", "seq": 3, "lat": 25.006, "lon": 121.500, "static_seg_min": 1.5, "cum_min": 3.0},
        ]
        idx.route_stops[rk] = {"0": stops}

        # Simulate congested traffic: 3.5 min (210s) per hop instead of 1.5 min static
        # EMA: 0.70 * 3.5 + 0.30 * 1.5 = 2.9 min per hop -> 5.8 min total
        eta_map = {
            "TPE:A": 60,
            "TPE:B": 270,
            "TPE:C": 480,
        }
        svc._update_live_segment_times(idx, eta_map)
        dyn_total = svc.get_cum_min(rk, "0", 2, 3.0)
        self.assertGreater(dyn_total, 5.5)
        self.assertLess(dyn_total, 6.2)

    def test_routes_on_the_same_fast_road_share_live_speed(self) -> None:
        from backend.services.bus_service import BusService, StaticBusIndex, _long_gaps

        def stops(tag, lat):
            return [{"stop_key": f"{tag}:A", "lat": lat, "lon": 121.500, "static_seg_min": 0.0, "cum_min": 0.0},
                    {"stop_key": f"{tag}:B", "lat": lat + 0.034, "lon": 121.500, "static_seg_min": 5.6, "cum_min": 5.6}]

        svc = BusService()
        idx = StaticBusIndex(built_at=0.0)
        idx.route_stops = {"912": {"0": stops("912", 25.0)}, "915": {"0": stops("915", 25.002)}, "far": {"0": stops("far", 25.1)}}
        idx.long_gaps = _long_gaps(idx.route_stops)
        self.assertEqual(idx.long_gaps["912:B"][2], ["915:B"])
        svc._update_live_segment_times(idx, {"915:A": 60, "915:B": 60 + 540})  # 9 min on that road now
        self.assertAlmostEqual(svc.get_cum_min("912", "0", 1), 0.7 * 9 + 0.3 * 5.6, places=1)
        self.assertEqual(svc.get_cum_min("far", "0", 1), 5.6)
        # 3.8 km in 30 s: the two times are different buses, so ignore them
        svc2 = BusService()
        svc2._update_live_segment_times(idx, {"915:A": 60, "915:B": 90})
        self.assertEqual(svc2.get_cum_min("912", "0", 1), 5.6)

    def test_bus_hop_minutes(self) -> None:
        from backend.geo import bus_hop_min

        self.assertAlmostEqual(bus_hop_min(250), 1.0)
        self.assertLess(bus_hop_min(5500), 9)  # was 17 at a flat 20 km/h
        steps = [bus_hop_min(m) for m in range(0, 12000, 50)]
        self.assertEqual(steps, sorted(steps))



class ServiceHoursTests(unittest.TestCase):
    @staticmethod
    def _at(hh: int, mm: int, day: int = 24) -> "ps.datetime":
        return ps.datetime(2026, 12, day, hh, mm, tzinfo=ps.TAIPEI_TZ)

    def _route(self, sec, status="eta"):
        return {"route_key": "TPE:1", "stop_key": "TPE:s", "route_name": "912", "est_headway_min": 8,
                "eta": {"seconds": sec, "status": status, "label": "9分", "sort_key": 1}, "approaching_bus": {"bus_id": "X"}}

    def _usable(self, clock, route, reach=0):
        token = ps._plan_clock.set(clock)
        try:
            return ps._usable_routes([route], reach)
        finally:
            ps._plan_clock.reset(token)

    def test_scheduled_trip_ignores_live_data(self) -> None:
        clock = ps.PlanClock(self._at(8, 0), scheduled=True)
        with mock.patch.object(ps.bus_service, "runs_at", return_value=True):
            out = self._usable(clock, self._route(540))
            stopped_tonight = self._usable(clock, self._route(None, "last_passed"))
        self.assertIsNone(out[0]["eta"]["seconds"])
        self.assertIsNone(out[0]["approaching_bus"])
        self.assertEqual(len(stopped_tonight), 1)

    def test_routes_out_of_service_are_dropped(self) -> None:
        with mock.patch.object(ps.bus_service, "runs_at", return_value=False):
            self.assertEqual(self._usable(ps.PlanClock(self._at(1, 30), True), self._route(None)), [])
            now = ps.PlanClock(self._at(23, 0), False)
            self.assertEqual(len(self._usable(now, self._route(600), reach=5)), 1)  # a real bus is coming
            self.assertEqual(self._usable(now, self._route(600), reach=28), [])  # gone before we arrive
        with mock.patch.object(ps.bus_service, "runs_at", return_value=None):
            self.assertEqual(self._usable(ps.PlanClock(self._at(2, 0), True), self._route(None)), [])
            self.assertEqual(len(self._usable(ps.PlanClock(self._at(9, 0), True), self._route(None))), 1)

    def test_metro_hours(self) -> None:
        def plan(**kw):
            return {"legs": [{"type": "mrt", "reach_min": 5, "wait_min": 3, "wait_text": "約 3 分（預估班距）", "segments": [], **kw}]}
        for hh, mm, ok in ((1, 30, False), (5, 30, False), (5, 50, True), (12, 0, True), (23, 45, True), (23, 55, False)):
            self.assertEqual(ps._plan_runs(plan(), self._at(hh, mm), False), ok, (hh, mm))
        self.assertTrue(ps._plan_runs(plan(wait_text="約 4 分進站"), self._at(0, 5), True))
        late = plan()
        ps._plan_runs(late, self._at(23, 40), False)
        self.assertIn("末班", late["service_note"])

    def test_bus_window_past_midnight_and_weekend(self) -> None:
        from backend.services import bus_service as bs

        svc = bs.BusService()
        stop = {"go_back": "0", "pos": 0, "cum_min": 10.0}
        route = {"service_windows": {"0": bs._parse_window("0535", "0030"), "0h": bs._parse_window("0700", "2100")}}
        svc._static = bs.StaticBusIndex(built_at=0, routes={"r": route}, stop_lookup={"s": stop})
        self.assertTrue(svc.runs_at("r", "s", self._at(0, 35)))  # Thursday, Wednesday's last bus
        self.assertFalse(svc.runs_at("r", "s", self._at(2, 0)))
        self.assertFalse(svc.runs_at("r", "s", self._at(22, 0, day=26)))  # Saturday timetable
        self.assertIsNone(svc.runs_at("missing", "s", self._at(9, 0)))
        self.assertIsNone(bs._parse_window(" ", " "))


if __name__ == "__main__":
    unittest.main()
