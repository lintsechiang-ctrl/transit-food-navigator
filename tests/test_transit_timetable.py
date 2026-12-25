"""Metro first / last trains, bus and coach timetables, and disruption notices (no network)."""

from __future__ import annotations

import os
import unittest
from datetime import datetime
from unittest import mock

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SKIP_WARMUP", "1")

from backend.services import planner_service as ps
from backend.services.coach_service import CoachIndex
from backend.services.mrt_service import mrt_service
from backend.services.transit_alerts import TransitAlertService, feed_of, parse_alerts
from backend.services.transit_timetable import BusTimetable, service_time, to_clock, to_minute

THU = datetime(2026, 12, 24, 10, 0, tzinfo=ps.TAIPEI_TZ)


def bus_data(times=(), freq=()):
    stops = [["TXG1", "【測試資料】甲", 24.10, 120.60], ["TXG2", "【測試資料】乙", 24.12, 120.60], ["TXG3", "【測試資料】丙", 24.30, 120.60]]
    return {"stops": stops, "routes": [
        {"route": "TXG99", "n": "99", "d": 0, "s": [0, 1, 2], "t": [[t, 255] for t in times], "f": [list(f) for f in freq], "nb": [], "na": []}
    ]}


class TimetableTests(unittest.TestCase):
    def test_service_day(self) -> None:
        self.assertEqual(service_time(datetime(2026, 12, 25, 0, 30, tzinfo=ps.TAIPEI_TZ)), (1470, 8))  # Thursday's service
        self.assertEqual(to_clock(to_minute("00:10")), "00:10")

    def test_next_bus(self) -> None:
        table = BusTimetable(bus_data(["08:00", "10:30", "12:00"]))
        args = ("TXG99", 0, "TXG1", "TXG3")
        self.assertEqual(table.next_between(*args, 600, 8)["at"], 630)
        self.assertEqual(table.next_between(*args, 1000, 8), {"ended": True})
        self.assertIsNone(table.next_between("TXG99", 0, "TXG3", "TXG1", 600, 8))  # wrong way
        self.assertIsNone(BusTimetable(bus_data()).next_between(*args, 600, 8))  # no timetable
        gap = BusTimetable(bus_data(freq=[["06:00", "22:00", 10, 20, 255]])).next_between(*args, 600, 8)
        self.assertEqual(gap["gap"], 15)


class PlannerTimetableTests(unittest.TestCase):
    ROUTE = {"route_key": "TDX:TXG99", "go_back": "0", "stop_key": "TDX:TXG1", "dest_stop_key": "TDX:TXG3", "nationwide": True,
             "route_name": "99", "est_ride_min": 20, "est_headway_min": 15, "eta": {"seconds": None, "status": "unknown", "sort_key": 9}}

    def _usable(self, hh, mm, times, reach=0, scheduled=True):
        token = ps._plan_clock.set(ps.PlanClock(THU.replace(hour=hh, minute=mm), scheduled))
        try:
            with mock.patch.object(ps.transit_timetables, "city", return_value=BusTimetable(bus_data(times))):
                return ps._usable_routes([dict(self.ROUTE)], reach)
        finally:
            ps._plan_clock.reset(token)

    def test_real_departure_replaces_the_guess(self) -> None:
        for scheduled in (True, False):
            out = self._usable(10, 0, ["10:30"], reach=5, scheduled=scheduled)
            self.assertEqual((out[0]["eta"]["status"], out[0]["eta"]["seconds"]), ("timetable", 1800))
            wait, _ = ps.PlannerService._pick_bus_wait_and_best(out, 5)
            self.assertEqual(wait, 25)

    def test_ended_far_away_and_unknown(self) -> None:
        self.assertEqual(self._usable(12, 0, ["10:30"]), [])
        self.assertEqual(self._usable(7, 0, ["10:30"]), [])  # 3.5 hours to wait
        self.assertEqual(len(self._usable(12, 0, [])), 1)
        self.assertEqual(self._usable(23, 0, []), [])

    def test_arrive_by_leaves_just_before_the_bus(self) -> None:
        eta = {"seconds": 2400, "status": "timetable", "sort_key": 2400}
        plan = {"id": "a", "total_min": 65, "legs": [{"type": "walk"}, {"type": "bus_pole", "reach_min": 5, "wait_min": 35, "routes": [{"eta": eta}]}]}
        self.assertEqual(ps._trim_first_wait(plan), 30)
        self.assertEqual((plan["total_min"], plan["legs"][1]["wait_min"], plan["legs"][1]["routes"][0]["eta"]["seconds"]), (35, 5, 600))

    def test_coach_plan(self) -> None:
        index = CoachIndex(BusTimetable(bus_data(["10:30", "13:00"]), coach=True))
        with mock.patch.object(ps.coach_service, "index", return_value=index):
            now = ps.planner_service._build_coach_plans(24.10, 120.60, 24.30, 120.60, "depart", THU, THU)
            by = THU.replace(hour=14)
            arrive = ps.planner_service._build_coach_plans(24.10, 120.60, 24.30, 120.60, "arrive", by, by)
            back = ps.planner_service._build_coach_plans(24.30, 120.60, 24.10, 120.60, "depart", THU, THU)
        self.assertIn("10:30", now[0]["summary_text"])
        self.assertEqual(now[0]["fixed_departure_dt"], THU)
        self.assertEqual(arrive[0]["fixed_departure_dt"].strftime("%H:%M"), "12:55")
        self.assertLessEqual(arrive[0]["fixed_arrival_dt"], by)
        self.assertEqual(back, [])


class MetroTests(unittest.TestCase):
    def test_official_last_train(self) -> None:
        seg = {"line": "R", "system": "TRTC", "from_code": "R10", "to_code": "R28", "est_min": 40}
        leg = {"type": "mrt", "wait_min": 3, "ride_min": 40, "segments": [seg]}
        self.assertTrue(ps._metro_leg_runs(leg, THU, False))
        self.assertRegex(seg["last_train"], r"^\d\d:\d\d$")
        self.assertFalse(ps._metro_leg_runs(leg, THU.replace(day=25, hour=2), False))
        # on the platform before the last train leaves: the average wait must not rule it out
        last = to_minute(seg["last_train"])
        at = THU.replace(hour=0, minute=0) + ps.timedelta(minutes=last - 2)
        self.assertTrue(ps._metro_leg_runs(leg, at, False))
        self.assertFalse(ps._metro_leg_runs(leg, at + ps.timedelta(minutes=4), False))
        self.assertFalse(ps._metro_leg_runs(leg, THU.replace(hour=4), False))

    def test_transfers_and_new_lines(self) -> None:
        graph = ps.planner_service._graph
        code = {c["code"]: uid for uid, st in graph.stations.items() for c in st["codes"]}
        path = graph.shortest_path(code["R22A"], code["G03A"])  # 新北投 -> 小碧潭: both ends are shuttles
        self.assertEqual(path["transfers"], 3)
        self.assertEqual(graph.shortest_path(code["LB01"], code["LB12"])["transfers"], 0)
        self.assertTrue(graph.shortest_path(code["V01"], code["R10"]))

    def test_station_page_lists_first_and_last(self) -> None:
        st = next(s for s in mrt_service._by_system["TRTC"] if any(c["code"] == "R05" for c in s["codes"]))
        rows = [r for r in mrt_service.first_last_trains("TRTC", st, THU) if r["line_id"] == "R"]
        self.assertGreaterEqual(len(rows), 2)
        self.assertFalse(any(r["gone"] for r in rows))


class BundledStopsTests(unittest.TestCase):
    def test_city_still_plans_when_tdx_is_down(self) -> None:
        from backend.services import city_transit_service as ct

        svc = ct.CityTransitService()
        with mock.patch.object(ct, "transit_timetables") as tables, mock.patch.object(ct, "tdx_service") as tdx, \
                mock.patch.object(svc, "_read_file", return_value=None), \
                mock.patch.object(svc, "_download", side_effect=RuntimeError("429")):
            tables.city.return_value = BusTimetable(bus_data(["10:30"]))
            tdx.is_configured = True
            idx = svc.get_index("TXG")
        self.assertTrue(idx.bundled)
        self.assertEqual(idx.patterns[0]["route_uid"], "TXG99")


class StopSideTests(unittest.TestCase):
    def test_side_is_named_by_the_next_stop(self) -> None:
        from backend.geo import bearing_to_zh, strip_direction_hint, with_next_stop

        side = with_next_stop(bearing_to_zh(270), ["乙", "乙", "丙"], "甲")
        self.assertEqual((side["label"], side["next"], side["wrong_next"], side["deg"]), ("下一站 乙", "乙", "甲", 270))
        self.assertEqual(with_next_stop(bearing_to_zh(0), ["乙", "丙"])["label"], "下一站 乙／丙")
        self.assertNotIn("wrong_next", with_next_stop(bearing_to_zh(0), ["乙"], "乙"))
        self.assertNotIn("wrong_next", with_next_stop(bearing_to_zh(0), ["乙"], "乙／丁"))
        self.assertEqual(with_next_stop(bearing_to_zh(0), [])["label"], "終點站")
        self.assertEqual(strip_direction_hint("測試路 1 號(向南)"), "測試路 1 號")

    def test_wrong_side_outside_taipei(self) -> None:
        stops = [["TXG1", "甲", 24.0, 120.6], ["TXG2", "乙", 24.01, 120.6], ["TXG3", "丙", 24.02, 120.6], ["TXG4", "乙", 24.01, 120.6003]]
        table = BusTimetable({"stops": stops, "routes": [
            {"route": "TXG9", "n": "9", "d": 0, "s": [0, 1, 2]}, {"route": "TXG9", "n": "9", "d": 1, "s": [2, 3, 0]}]})
        self.assertEqual(table.side_check("TXG9", 0, "TXG2"), {"next": "丙", "wrong_next": "甲"})
        self.assertEqual(table.side_check("TXG9", 1, "TXG4"), {"next": "甲", "wrong_next": "丙"})
        self.assertIsNone(table.side_check("TXG9", 0, "TXG3"))


class CityPoleLabelTests(unittest.TestCase):
    def test_label_follows_the_suggested_routes(self) -> None:
        from backend.services.planner_service import _label_city_pole

        routes = [{"nationwide": True, "next_stop": n} for n in ("乙", "乙", "丙")]
        leg = {"pole": {"name": "甲", "compass": {"label": "下一站 丙", "arrow": "↑"}}, "routes": routes}
        plan = {"steps": [{"text": "步行至公車站「甲（下一站 丙）」"}]}
        _label_city_pole(plan, leg)
        self.assertEqual(leg["pole"]["compass"]["label"], "下一站 乙")
        self.assertEqual(plan["steps"][0]["text"], "步行至公車站「甲（下一站 乙）」")


class BusFeedTests(unittest.TestCase):
    ROUTES = [{"Id": 1, "nameZh": "【測試資料】1", "departureZh": "甲", "destinationZh": "乙"}]
    STOPS = [{"Id": i, "routeId": 1, "nameZh": f"【測試資料】{i}", "goBack": "0", "seqNo": i, "latitude": 25.0 + i / 100,
              "longitude": 121.5, "address": ""} for i in (1, 2)]

    def _feed(self, city, filename):
        if city == "TPE" and filename == "GetStop.gz":
            raise ValueError("a web page instead of data")
        return self.ROUTES if filename == "GetRoute.gz" else self.STOPS

    def test_last_good_copy_replaces_a_broken_feed(self) -> None:
        import tempfile
        from pathlib import Path

        from backend.services import bus_service as bs

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bs, "LOCAL_CACHE_DIR", Path(tmp)), \
                mock.patch.dict(os.environ, {"TESTING": "0"}), mock.patch.object(bs, "_fetch_gz_json") as fetch:
            fetch.return_value = self.STOPS
            bs._fetch_static("TPE", "GetStop.gz")
            fetch.side_effect = ValueError("broken")
            self.assertEqual(bs._fetch_static("TPE", "GetStop.gz"), self.STOPS)
            with self.assertRaises(ValueError):
                bs._fetch_static("NTPC", "GetStop.gz")  # never had a good copy

    def test_one_broken_city_does_not_stop_the_other(self) -> None:
        from backend.services import bus_service as bs

        svc = bs.BusService()
        with mock.patch.object(bs, "_fetch_static", side_effect=self._feed):
            idx = svc._get_static()
            self.assertEqual({r["city"] for r in idx.routes.values()}, {"NTPC"})
            self.assertEqual(idx.physical_stops[0]["compass"]["label"], "下一站 【測試資料】2")
            with self.assertRaises(ValueError):  # a complete index is never replaced by half of one
                svc._build_static_index()


class OfficialHeadwayTests(unittest.TestCase):
    def _service(self):
        from backend.services import bus_service as bs

        def deps(day, *times):
            return [{"PathAttributeId": "900", "DateType": "0", "DateValue": day, "DepartureTime": t} for t in times]

        band = {"PathAttributeId": "2", "DateType": "0", "DateValue": "2", "LongHeadway": "20", "LowHeadway": "30"}
        semi = [{**band, "StartTime": "2200", "EndTime": "0000"}, {**band, "DateType": "1", "DateValue": "20261225"}]
        raw = {"TPE": (semi, deps("2", "0500", "0540", "0710", "0040") + deps("1", "0800", "1815"))}
        svc = bs.BusService()
        svc._static = bs.StaticBusIndex(built_at=0, headways=bs._official_headways(raw, {"TPE:900": "TPE:1"}))
        return svc

    def test_gap_between_departures_at_that_time(self) -> None:
        svc = self._service()
        monday = datetime(2026, 12, 21)
        self.assertEqual(svc.headway_at("TPE:1", "", monday.replace(hour=5, minute=20)), 40)
        self.assertEqual(svc.headway_at("TPE:1", "", monday.replace(hour=6)), 90)
        self.assertEqual(svc.headway_at("TPE:1", "", datetime(2026, 12, 20, 9)), 615)  # Sunday
        self.assertIsNone(svc.headway_at("TPE:1", "", datetime(2026, 12, 23, 9)))  # nothing published that day
        self.assertIsNone(svc.headway_at("TPE:404", "", monday))

    def test_band_that_ends_at_midnight(self) -> None:
        self.assertEqual(self._service().headway_at("TPE:2", "", datetime(2026, 12, 21, 23, 30)), 25)

    def test_rare_bus_is_not_a_short_wait(self) -> None:
        from backend.services.planner_service import PlannerService

        eta = {"seconds": None, "status": "scheduled"}
        rare = {"route_name": "【測試資料】1", "est_headway_min": 90, "est_ride_min": 10, "eta": eta}
        slower = {**rare, "route_name": "【測試資料】3", "est_headway_min": 10, "est_ride_min": 12}
        self.assertEqual(PlannerService._pick_bus_wait_and_best([rare, slower], 20, True)[1]["route_name"], "【測試資料】3")
        often = {"route_name": "【測試資料】2", "est_headway_min": 10, "est_ride_min": 20, "eta": eta}
        self.assertEqual(PlannerService._pick_bus_wait_and_best([rare], 20)[0], 50)
        self.assertEqual(PlannerService._pick_bus_wait_and_best([rare, often], 20)[1]["route_name"], "【測試資料】2")


class AlertTests(unittest.TestCase):
    NORMAL = {"Alerts": [{"Title": "正常營運", "Description": "正常營運", "Status": 1}]}
    BAD = {"Alerts": [{"Title": "【測試資料】紅線延誤", "Description": "號誌異常", "Status": 2, "UpdateTime": "2026-12-24T08:33:24+08:00"}]}

    def test_only_disruptions(self) -> None:
        self.assertEqual(parse_alerts("TRTC", self.NORMAL), [])
        self.assertEqual(parse_alerts("THSR", [{"Title": "全線營運正常(Normal)", "Status": ""}]), [])
        self.assertEqual(parse_alerts("TRTC", self.BAD)[0]["system_name"], "台北捷運")
        self.assertEqual((feed_of("ntdlrt"), feed_of("nope")), ("NTMC", ""))

    def test_cached_and_never_invents_all_clear(self) -> None:
        with mock.patch("backend.services.transit_alerts.tdx_service") as tdx:
            tdx.is_configured = True
            tdx.request_json.return_value = self.BAD
            svc = TransitAlertService()
            for _ in range(3):
                self.assertEqual(len(svc.get(["TRTC", "TRTC"])["alerts"]), 1)
            self.assertEqual(tdx.request_json.call_count, 1)
            tdx.request_json.side_effect = RuntimeError("down")
            self.assertEqual(svc.get(["TRA"]), {"alerts": [], "unavailable": ["台鐵"]})


if __name__ == "__main__":
    unittest.main()
