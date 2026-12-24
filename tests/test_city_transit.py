"""In-city planning outside Greater Taipei: compact TDX stop sequences, metro graphs, direct / transfer search."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import city_transit_service as ct  # noqa: E402
from backend.services.bus_service import bus_service  # noqa: E402
from backend.services.planner_service import PlannerService  # noqa: E402

LAT = 22.6600  # synthetic east-west road in Kaohsiung (inside the KHH box)


def _stops(prefix: str, lons: list[float], lat: float = LAT, names: list[str] | None = None, boarding=None) -> list[dict]:
    out = []
    for i, lon in enumerate(lons):
        out.append(
            {
                "StopUID": f"KHH{prefix}{i}",
                "StopName": {"Zh_tw": (names[i] if names else f"{prefix}站{i}")},
                "StopSequence": i + 1,
                "StopBoarding": (boarding or {}).get(i, 0),
                "StopPosition": {"PositionLat": lat, "PositionLon": lon},
            }
        )
    return out


def _row(uid: str, name: str, direction: int, stops: list[dict]) -> dict:
    return {
        "RouteUID": uid,
        "RouteName": {"Zh_tw": name},
        "SubRouteUID": uid + str(direction),
        "SubRouteName": {"Zh_tw": name},
        "Direction": direction,
        "Stops": stops,
    }


# Route 10 runs west along LAT from 120.3100 to 120.2700 (direction 0) and back (direction 1).
WEST = [round(120.3100 - 0.003 * i, 4) for i in range(14)]  # 14 stops, ~300 m apart
ROWS = [
    _row("KHH10", "10", 0, _stops("A", WEST)),
    _row("KHH10", "10", 1, _stops("B", list(reversed(WEST)), lat=LAT + 0.0003)),
    # Duplicate sub-route + direction must be ignored
    _row("KHH10", "10", 0, _stops("Z", WEST[:3])),
    # TDX sometimes lists test routes: never offer them
    _row("KHH99", "測試路線", 0, _stops("T", WEST)),
]

# Transfer world: route 20 goes north from the origin to a hub; route 30 goes from the hub east.
NORTH = [round(22.7000 + 0.003 * i, 4) for i in range(8)]  # lat 22.7000 .. 22.7210 along lon 120.3500
HUB_LAT = NORTH[-1]


def _north_stops() -> list[dict]:
    out = []
    for i, lat in enumerate(NORTH):
        out.append(
            {
                "StopUID": f"KHHN{i}",
                "StopName": {"Zh_tw": "轉運站" if i == len(NORTH) - 1 else f"北{i}"},
                "StopSequence": i + 1,
                "StopBoarding": 0,
                "StopPosition": {"PositionLat": lat, "PositionLon": 120.3500},
            }
        )
    return out


EAST = [round(120.3502 + 0.003 * i, 4) for i in range(10)]
ROWS_XFER = [
    _row("KHH20", "20", 0, _north_stops()),
    _row("KHH30", "30", 0, _stops("E", EAST, lat=HUB_LAT, names=["轉運站"] + [f"東{i}" for i in range(1, 10)])),
]


class CompactAndIndexTests(unittest.TestCase):
    def test_compact_dedupes_and_index_skips_test_routes(self) -> None:
        data = ct.compact_stop_of_route(ROWS)
        self.assertEqual(len(data["routes"]), 3)  # duplicate (sub-route, direction) dropped
        idx = ct.CityBusIndex("KHH", data)
        names = {p["name"] for p in idx.patterns}
        self.assertEqual(names, {"10"})
        self.assertEqual(idx.patterns[0]["headsign"], "A站13")

    def test_boarding_flags_respected(self) -> None:
        rows = [_row("KHH40", "40", 0, _stops("Q", WEST[:5], boarding={1: -1, 3: 1}))]
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(rows))
        self.assertFalse(idx.can_board(0, 1))  # alight only
        self.assertFalse(idx.can_alight(0, 3))  # board only
        self.assertFalse(idx.can_board(0, 4))  # last stop
        self.assertTrue(idx.can_board(0, 0))

    def test_ride_time_grows_with_distance_and_stops(self) -> None:
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(ROWS))
        short = idx.ride_min(0, 0, 2)
        long = idx.ride_min(0, 0, 12)
        self.assertGreater(long, short)
        self.assertTrue(8 <= long <= 20, long)  # ~3.7 km at ~20 km/h plus stops

    def test_loop_detour_rejected(self) -> None:
        loop = WEST[:6] + list(reversed(WEST[:5]))  # goes out 1.5 km and comes back
        rows = [_row("KHH50", "50", 0, _stops("L", loop))]
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(rows))
        self.assertFalse(idx.is_sane_ride(0, 0, 10))
        self.assertTrue(idx.is_sane_ride(0, 0, 4))


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ct.CityTransitService(cache_dir=Path(tempfile.mkdtemp()))

    def test_direct_only_in_right_direction(self) -> None:
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(ROWS))
        poles = self.svc.direct_poles(idx, LAT, WEST[0], LAT, WEST[-1], live={})
        self.assertTrue(poles)
        routes = [r for p in poles for r in p["routes"]]
        self.assertTrue(routes)
        self.assertTrue(all(r["go_back"] == "0" for r in routes))  # the eastbound twin is never offered
        r = routes[0]
        self.assertEqual(r["route_key"], "TDX:KHH10")
        self.assertTrue(r["nationwide"])
        self.assertEqual(r["via_stops"][0], poles[0]["name"])
        self.assertEqual(r["eta"]["status"], "unknown")
        # Going back east uses direction 1 only
        back = self.svc.direct_poles(idx, LAT, WEST[-1], LAT, WEST[0], live={})
        self.assertTrue(all(r["go_back"] == "1" for p in back for r in p["routes"]))

    def test_live_eta_is_attached_by_route_direction_and_stop(self) -> None:
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(ROWS))
        eta = {"seconds": 240, "status": "eta", "label": "4分", "sort_key": 240}
        live = {("KHH10", "0", "KHHA0"): (eta, "KHH-123")}
        poles = self.svc.direct_poles(idx, LAT, WEST[0], LAT, WEST[-1], live=live)
        r = next(r for p in poles for r in p["routes"] if r["stop_key"] == "TDX:KHHA0")
        self.assertEqual(r["eta"]["seconds"], 240)
        self.assertEqual(r["approaching_bus"], {"bus_id": "KHH-123"})

    def test_bus_to_bus_transfer_groups(self) -> None:
        idx = ct.CityBusIndex("KHH", ct.compact_stop_of_route(ROWS_XFER))
        o = (NORTH[0], 120.3500)
        d = (HUB_LAT, EAST[-1])
        self.assertFalse(self.svc.direct_poles(idx, *o, *d, live={}))
        reach = self.svc.reach_destination(idx, *d)
        groups = self.svc.transfer_groups(idx, *o, *d, live={}, reach=reach)
        self.assertTrue(groups)
        g = groups[0]
        self.assertEqual(g["xfer_pole"]["name"], "轉運站")
        self.assertEqual({r["route_name"] for r in g["leg1_routes"]}, {"20"})
        self.assertEqual({r["route_name"] for r in g["leg2_routes"]}, {"30"})

        plans = PlannerService()._bus_to_bus_from_groups(groups, set())
        self.assertTrue(plans)
        self.assertEqual(plans[0]["kind"], "bus_to_bus")
        self.assertEqual(plans[0]["transfers"], 1)
        bus_legs = [leg for leg in plans[0]["legs"] if leg["type"] == "bus_pole"]
        self.assertEqual([leg["best_route_name"] for leg in bus_legs], ["20", "30"])


class MetroGraphTests(unittest.TestCase):
    def test_code_order_handles_suffix_and_extension_codes(self) -> None:
        def order(codes: list[str]) -> list[str]:
            return sorted(codes, key=ct.code_order)

        self.assertEqual(order(["OT1", "O14", "O2"]), ["O2", "O14", "OT1"])
        self.assertEqual(order(["RK1", "R24", "R5", "R4A", "R4"]), ["R4", "R4A", "R5", "R24", "RK1"])
        self.assertEqual(order(["G9", "G8a", "G8"]), ["G8", "G8a", "G9"])

    def test_kaohsiung_metro_transfer_at_formosa_boulevard(self) -> None:
        g = ct.CityMetroGraph(("KRTC", "KLRT"))
        path = g.shortest_path("KRTC:R11", "KRTC:O2")
        self.assertIsNotNone(path)
        self.assertEqual([s["badge"] for s in path["segments"]], ["R", "O"])
        self.assertEqual(path["segments"][0]["to_name"], "美麗島")
        self.assertEqual(path["transfers"], 1)

    def test_light_rail_is_a_loop(self) -> None:
        g = ct.CityMetroGraph(("KRTC", "KLRT"))
        path = g.shortest_path("KLRT:C37", "KLRT:C1")
        self.assertIsNotNone(path)
        self.assertEqual(path["total_stops"], 1)
        self.assertIn("（", path["segments"][0]["headsign"])

    def test_out_of_station_transfer_hamasen(self) -> None:
        g = ct.CityMetroGraph(("KRTC", "KLRT"))
        path = g.shortest_path("KRTC:O2", "KLRT:C15")
        self.assertIsNotNone(path)
        self.assertEqual({s["line"] for s in path["segments"]}, {"KR_O", "KL_C"})

    def test_taichung_green_line_headsign(self) -> None:
        g = ct.CityMetroGraph(("TMRT",))
        path = g.shortest_path("TMRT:G9", "TMRT:G17")
        self.assertEqual(path["segments"][0]["headsign"], "高鐵臺中站")
        self.assertEqual(path["transfers"], 0)


class CityDetectionAndCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ct.CityTransitService(cache_dir=Path(tempfile.mkdtemp()))

    def test_candidates_by_box(self) -> None:
        self.assertEqual(ct.city_candidates(22.6394, 120.3025), ["KHH"])  # 高雄車站
        self.assertEqual(ct.city_candidates(24.1372, 120.6869, secondary=False), ["TXG"])  # 台中車站
        self.assertEqual(ct.city_candidates(24.1372, 120.6869)[0], "TXG")  # metro city before overlapping counties
        self.assertEqual(ct.city_candidates(22.9971, 120.2126), ["TNN"])  # 台南車站
        self.assertEqual(ct.city_candidates(24.9890, 121.3134), ["TAO"])  # 桃園車站
        self.assertEqual(ct.city_candidates(25.0478, 121.5170), [])  # 台北車站

    def test_bus_only_counties(self) -> None:
        self.assertEqual(ct.city_candidates(24.8016, 120.9716), ["HSZ", "HSQ"])  # 新竹車站
        self.assertIn("KEE", ct.city_candidates(25.1316, 121.7401))  # 基隆車站
        self.assertIn("ILA", ct.city_candidates(24.7546, 121.7584))  # 宜蘭車站
        self.assertIn("HUA", ct.city_candidates(23.9930, 121.6011))  # 花蓮車站
        self.assertEqual(ct.city_candidates(22.6697, 120.4862), ["KHH", "PIF"])  # 屏東車站: KHH box, PIF data

    def test_metro_city_with_stops_skips_overlapping_counties(self) -> None:
        self.svc.set_index("KHH", ct.compact_stop_of_route(ROWS))
        asked: list = []
        real = self.svc.get_index

        def spy(code, *a, **kw):
            asked.append(code)
            return real(code, *a, **kw)

        with mock.patch.object(self.svc, "get_index", side_effect=spy), mock.patch.object(
            ct, "city_candidates", return_value=["KHH", "PIF"]
        ):
            self.assertEqual(self.svc.detect_city(LAT, WEST[0], LAT, WEST[-1]), "KHH")
        self.assertNotIn("PIF", asked)  # no download for the county

    def test_detect_city_needs_both_ends_in_one_city(self) -> None:
        self.svc.set_index("KHH", ct.compact_stop_of_route(ROWS))
        self.assertEqual(self.svc.detect_city(LAT, WEST[0], LAT, WEST[-1]), "KHH")
        self.assertIsNone(self.svc.detect_city(25.0478, 121.5170, LAT, WEST[-1]))

    def test_taoyuan_border_points_served_by_taipei_data_stay_with_taipei(self) -> None:
        self.assertIsNone(self.svc.detect_city(24.99, 121.31, 25.01, 121.22, taipei_covered=lambda la, lo: True))

    def test_disk_cache_round_trip_and_stale_use(self) -> None:
        data = ct.compact_stop_of_route(ROWS)
        data["fetched_at"] = time.time() - 3 * 86400  # stale but within the 14-day limit
        self.svc._write_file("KHH", data)
        fresh = ct.CityTransitService(cache_dir=self.svc._dir)
        with mock.patch.object(fresh, "_refresh_in_background") as refresh, mock.patch.object(
            ct.tdx_service.__class__, "is_configured", new_callable=mock.PropertyMock, return_value=True
        ):
            idx = fresh.get_index("KHH")
        self.assertIsNotNone(idx)
        self.assertEqual(len(idx.patterns), 2)  # route 10 both ways; the test route is dropped
        refresh.assert_called_once_with("KHH")

    @mock.patch.object(ct.CityTransitService, "_bundled_index", new=lambda self, code: None)
    def test_no_credentials_no_cache_returns_none(self) -> None:
        self.assertIsNone(self.svc.get_index("TNN"))

    @mock.patch.object(ct.CityTransitService, "_bundled_index", new=lambda self, code: None)
    def test_failed_download_backs_off(self) -> None:
        with mock.patch.object(
            ct.tdx_service.__class__, "is_configured", new_callable=mock.PropertyMock, return_value=True
        ), mock.patch.object(self.svc, "_download", side_effect=RuntimeError("429")) as dl:
            self.assertIsNone(self.svc.get_index("TNN"))
            self.assertIsNone(self.svc.get_index("TNN"))
        self.assertEqual(dl.call_count, 1)


class PlanTripCityTests(unittest.TestCase):
    def test_plan_trip_uses_city_planner_outside_taipei(self) -> None:
        svc = ct.CityTransitService(cache_dir=Path(tempfile.mkdtemp()))
        svc.set_index("KHH", ct.compact_stop_of_route(ROWS))
        eta = {"seconds": 180, "status": "eta", "label": "3分", "sort_key": 180}
        inactive = {"seconds": None, "status": "last_passed", "label": "末班已過", "sort_key": 940000}
        live = {("KHH10", "0", "KHHA0"): (eta, ""), ("KHH10", "0", "KHHA1"): (inactive, "")}
        planner = PlannerService()
        with mock.patch.object(ct, "city_transit_service", svc), mock.patch.object(
            svc, "origin_live_etas", return_value=(live, None, True)
        ), mock.patch.object(bus_service, "plan_direct_buses") as taipei_direct:
            res = planner.plan_trip(LAT, WEST[0], LAT, WEST[-1])
        taipei_direct.assert_not_called()
        self.assertEqual(res["city"]["code"], "KHH")
        self.assertTrue(res["city"]["live_eta"])
        kinds = {p["kind"] for p in res["plans"]}
        self.assertIn("bus_direct", kinds)
        direct = next(p for p in res["plans"] if p["kind"] == "bus_direct")
        bus_leg = next(leg for leg in direct["legs"] if leg["type"] == "bus_pole")
        self.assertEqual(bus_leg["best_route_name"], "10")
        # The stop whose last bus has gone is not offered as a boarding point
        self.assertNotIn("TDX:KHHA1", [r["stop_key"] for r in bus_leg["routes"]])

    def test_plan_trip_metro_plan_in_kaohsiung(self) -> None:
        svc = ct.CityTransitService(cache_dir=Path(tempfile.mkdtemp()))
        svc.set_index("KHH", ct.compact_stop_of_route(ROWS))
        planner = PlannerService()
        with mock.patch.object(ct, "city_transit_service", svc), mock.patch.object(
            svc, "origin_live_etas", return_value=({}, None, False)
        ):
            # 高雄車站 → 駁二: no synthetic bus serves it, metro / light rail must
            # Fixed noon departure: at night the metro is closed and its plans are (rightly) dropped
            res = planner.plan_trip(22.6394, 120.3025, 22.6197, 120.2818, time_mode="depart", target_time="12:00")
        self.assertEqual(res["city"]["code"], "KHH")
        metro = [p for p in res["plans"] if p["kind"] == "mrt"]
        self.assertTrue(metro)
        leg = next(leg for leg in metro[0]["legs"] if leg["type"] == "mrt")
        self.assertEqual(leg["from_station"]["system"], "KRTC")
        self.assertTrue(all("badge" in s for s in leg["segments"]))
        self.assertNotIn("站站", " ".join(x.get("text", "") for x in metro[0]["legs"]))

    @mock.patch.object(ct.CityTransitService, "_bundled_index", new=lambda self, code: None)
    def test_unavailable_bus_data_still_answers_with_notice(self) -> None:
        svc = ct.CityTransitService(cache_dir=Path(tempfile.mkdtemp()))
        planner = PlannerService()
        with mock.patch.object(ct, "city_transit_service", svc):
            res = planner.plan_trip(22.9971, 120.2126, 23.0015, 120.1606)  # 台南, no metro
        self.assertEqual(res["city"]["code"], "TNN")
        self.assertTrue(any("暫時取不到" in n for n in res["city"]["notices"]))


if __name__ == "__main__":
    unittest.main()
