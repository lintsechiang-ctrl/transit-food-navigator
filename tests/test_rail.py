"""Tests for Taiwan High Speed Rail (THSR) and Taiwan Railways (TRA) service & endpoints."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.rail_service import RailService, _clean_tra_type, _duration_min  # noqa: E402


def _future_date(days: int = 3) -> str:
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


class RailServiceTests(unittest.TestCase):
    def test_station_catalog_loads_thsr_and_tra(self) -> None:
        svc = RailService()
        thsr = svc.list_stations("THSR", limit=20)
        tra = svc.list_stations("TRA", query="斗六")
        self.assertEqual(thsr["all_count"], 12)
        self.assertGreaterEqual(svc.list_stations("TRA")["all_count"], 200)
        self.assertTrue(any(s["name"] == "斗六" for s in tra["stations"]))

    def test_clean_tra_type_and_duration(self) -> None:
        self.assertEqual(_clean_tra_type("自強(3000)(EMU3000 型電車)"), "新自強(3000)")
        self.assertEqual(_clean_tra_type("普悠瑪(普悠瑪)"), "普悠瑪")
        self.assertEqual(_clean_tra_type("區間快"), "區間快")
        self.assertEqual(_duration_min("20:15", "21:05"), 50)
        self.assertEqual(_duration_min("23:50", "00:25"), 35)

    def test_thsr_od_timetable_and_fare_parsing(self) -> None:
        svc = RailService()
        fake_tt = [
            {
                "DailyTrainInfo": {"TrainNo": "0681"},
                "OriginStopTime": {"DepartureTime": "20:46"},
                "DestinationStopTime": {"ArrivalTime": "21:33"},
            }
        ]
        fake_fare = [
            {
                "Fares": [
                    {"TicketType": 1, "FareClass": 1, "CabinClass": 1, "Price": 700},
                    {"TicketType": 1, "FareClass": 1, "CabinClass": 3, "Price": 675},
                ]
            }
        ]

        def fake_get(url, cache_key, ttl, use_disk_cache=False, **_kwargs):
            return fake_fare if "ODFare" in url else fake_tt

        with (
            mock.patch.object(svc, "_get_thsr_daily_schedule", return_value=None),
            mock.patch.object(svc, "_tdx_get", side_effect=fake_get),
        ):
            res = svc.search_timetable("THSR", "1000", "1040", date_str=_future_date(), show_all=True)

        self.assertEqual(res["origin"]["name"], "台北")
        self.assertEqual(res["dest"]["name"], "台中")
        self.assertEqual(res["fares"]["standard"], 700)
        self.assertEqual(res["fares"]["non_reserved"], 675)
        self.assertEqual(len(res["trains"]), 1)
        self.assertEqual(res["trains"][0]["duration_min"], 47)

    def test_tra_express_filter_before_slice_and_show_all_no_40_cap(self) -> None:
        svc = RailService()
        # 45 local trains + 5 express trains = 50 total
        fake_tt = []
        for i in range(45):
            h = 6 + (i * 20) // 60
            m = (i * 20) % 60
            fake_tt.append(
                {
                    "TrainInfo": {"TrainNo": f"11{i:02d}", "TrainTypeName": {"Zh_tw": "區間"}},
                    "StopTimes": [
                        {"StationID": "1000", "DepartureTime": f"{h:02d}:{m:02d}"},
                        {"StationID": "3300", "ArrivalTime": f"{(h + 2) % 24:02d}:{m:02d}"},
                    ],
                }
            )
        for i in range(5):
            fake_tt.append(
                {
                    "TrainInfo": {"TrainNo": f"1{i + 1}5", "TrainTypeName": {"Zh_tw": "自強(3000)(EMU3000 型電車)"}},
                    "StopTimes": [
                        {"StationID": "1000", "DepartureTime": f"{18 + i:02d}:00"},
                        {"StationID": "3300", "ArrivalTime": f"{20 + i:02d}:00"},
                    ],
                }
            )

        def fake_get(url, cache_key, ttl, use_disk_cache=False, **_kwargs):
            if "ODFare" in url:
                return {"ODFares": [{"TrainType": 3, "Fares": [{"TicketType": 1, "FareClass": 1, "Price": 375}]}]}
            return {"TrainTimetables": fake_tt}

        with (
            mock.patch.object(svc, "_get_tra_daily_schedule", return_value=None),
            mock.patch.object(svc, "_tdx_get", side_effect=fake_get),
        ):
            # express_only must filter BEFORE slicing to 20
            exp = svc.search_timetable("TRA", "1000", "3300", date_str=_future_date(), show_all=False, express_only=True)
            self.assertEqual(len(exp["trains"]), 5)
            self.assertEqual(exp["fares"].get("tze_chiang"), 375)
            # show_all=True must NOT truncate at 40
            all_res = svc.search_timetable("TRA", "1000", "3300", date_str=_future_date(), show_all=True)
            self.assertEqual(len(all_res["trains"]), 50)
            self.assertEqual(all_res["total_trains"], 50)

    def test_tra_no_direct_trains_returns_zero_total(self) -> None:
        svc = RailService()
        with (
            mock.patch.object(svc, "_get_tra_daily_schedule", return_value=None),
            mock.patch.object(svc, "_tdx_get", return_value={"TrainTimetables": []}),
        ):
            res = svc.search_timetable("TRA", "1000", "7332", date_str=_future_date(), show_all=False)
        self.assertEqual(res["total_trains"], 0)
        self.assertEqual(res["trains"], [])


class NationwideBusTests(unittest.TestCase):
    def test_tdx_status_to_eta_mapping(self) -> None:
        from backend.services.tw_bus_service import _tdx_status_to_eta

        self.assertEqual(_tdx_status_to_eta({"StopStatus": 0, "EstimateTime": 120})["seconds"], 120)
        self.assertEqual(_tdx_status_to_eta({"StopStatus": 3})["status"], "last_passed")
        self.assertEqual(_tdx_status_to_eta({"StopStatus": 1})["status"], "not_departed")

    def test_nationwide_bus_clusters_stops_and_sorts_by_eta(self) -> None:
        from backend.services.tw_bus_service import NationwideBusService

        svc = NationwideBusService()
        stops_raw = [
            {
                "StopUID": "TXG1",
                "StopName": {"Zh_tw": "臺中車站(臺灣大道)"},
                "StopPosition": {"PositionLat": 24.1369, "PositionLon": 120.6850},
                "Bearing": "W",
                "AuthorityID": "TXG",
            }
        ]
        eta_raw = [
            {
                "StopUID": "TXG1",
                "RouteUID": "TXG300",
                "RouteName": {"Zh_tw": "300"},
                "Direction": 0,
                "StopStatus": 0,
                "EstimateTime": 180,
                "PlateNumb": "EAA-300",
            }
        ]

        routes_raw = [
            {
                "RouteUID": "TXG300",
                "DepartureStopNameZh": "臺中車站",
                "DestinationStopNameZh": "靜宜大學",
            }
        ]

        with (
            mock.patch.object(type(__import__("backend.services.tdx_service", fromlist=["tdx_service"]).tdx_service), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch("backend.services.tw_bus_service.cache_store.get", return_value=None),
            mock.patch("backend.services.tw_bus_service.cache_store.set"),
            mock.patch("backend.services.tw_bus_service.tdx_service.request_json", side_effect=[stops_raw, eta_raw, routes_raw]),
        ):
            poles, warn = svc.get_nearby_with_status(24.1369, 120.6850, radius_m=400)

        self.assertIsNone(warn)
        self.assertEqual(len(poles), 1)
        self.assertEqual(poles[0]["name"], "臺中車站(臺灣大道)")
        self.assertEqual(poles[0]["compass"]["short"], "西")
        self.assertEqual(poles[0]["routes"][0]["route_name"], "300")
        self.assertEqual(poles[0]["routes"][0]["headsign"], "靜宜大學")
        self.assertEqual(poles[0]["routes"][0]["approaching_bus"]["bus_id"], "EAA-300")

    def test_tw_bus_rate_limit_serves_stale_with_minutes_label(self) -> None:
        from backend.services.tdx_service import TdxRateLimitError
        from backend.services.tw_bus_service import NationwideBusService

        svc = NationwideBusService()
        ck = "twbus:24.137:120.685:400"
        now = __import__("time").time()
        svc._cache[ck] = (now - 180, now - 10, [{"pole_id": "TW:TXG1", "name": "臺中車站", "routes": []}])

        with (
            mock.patch.object(type(__import__("backend.services.tdx_service", fromlist=["tdx_service"]).tdx_service), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch("backend.services.tw_bus_service.cache_store.get", return_value={"TXG1": {"stop_uid": "TXG1", "name": "臺中車站", "lat": 24.137, "lon": 120.685, "address": "", "bearing": "W", "authority": "TXG"}}),
            mock.patch("backend.services.tw_bus_service.tdx_service.request_json", side_effect=TdxRateLimitError("429")),
        ):
            poles, warn = svc.get_nearby_with_status(24.1369, 120.6850, radius_m=400)

        self.assertEqual(len(poles), 1)
        self.assertIn("查詢太頻繁，稍等一下", warn or "")
        self.assertIn("3 分鐘前的資料", warn or "")


class LocalDailyScheduleAndThrottleTests(unittest.TestCase):
    def test_tra_ods_local_timetable_and_one_transfer(self) -> None:
        from backend.services.rail_service import RailService

        svc = RailService()
        # Mock full-day ODS schedule: 台北(1000) -> 瑞芳(7360) -> 平溪(7335)
        fake_daily = [
            {
                "no": "4148",
                "type": "區間車",
                "stops": [["1000", "08:25", "08:25"], ["7360", "09:10", "09:12"], ["7390", "09:30", "09:30"]],
            },
            {
                "no": "4816",
                "type": "區間車",
                "stops": [["7360", "09:25", "09:25"], ["7335", "10:02", "10:02"]],
            },
        ]
        with (
            mock.patch.object(svc, "_get_tra_daily_schedule", return_value=fake_daily),
            mock.patch.object(svc, "_get_tra_fares", return_value={"local": 86}),
        ):
            res = svc.search_timetable("TRA", "1000", "7335", date_str=_future_date(), show_all=True)

        self.assertEqual(res["data_source"], "tra_ods_local")
        self.assertEqual(res["total_trains"], 0)
        self.assertEqual(res["total_transfers"], 1)
        xf = res["transfers"][0]
        self.assertEqual(xf["transfer_station"]["id"], "7360")
        self.assertEqual(xf["wait_min"], 15)
        self.assertEqual(xf["leg1"]["train_no"], "4148")
        self.assertEqual(xf["leg2"]["train_no"], "4816")

    def test_thsr_daily_local_od_and_liveboard(self) -> None:
        from backend.services.rail_service import RailService

        svc = RailService()
        fake_daily = [
            {
                "no": "0805",
                "dir": 0,
                "end": "左營",
                "stops": [["1000", "07:11", "07:11"], ["1040", "08:09", "08:11"], ["1070", "09:15", "09:15"]],
            }
        ]
        with (
            mock.patch.object(svc, "_get_thsr_daily_schedule", return_value=fake_daily),
            mock.patch.object(svc, "_get_thsr_fares", return_value={"standard": 700}),
        ):
            res = svc.search_timetable("THSR", "1000", "1040", date_str=_future_date(), show_all=True)

        self.assertEqual(res["data_source"], "thsr_daily_local")
        self.assertEqual(res["total_trains"], 1)
        self.assertEqual(res["trains"][0]["train_no"], "0805")
        self.assertEqual(res["trains"][0]["dep_time"], "07:11")
        self.assertEqual(res["trains"][0]["arr_time"], "08:09")

    def test_tdx_sliding_window_throttle_blocks_6th_request(self) -> None:
        import time as _time
        from backend.services.tdx_service import TdxRateLimitError, TdxService

        svc = TdxService()
        now = _time.monotonic()
        for i in range(5):
            svc._req_timestamps.append(now - (10 - i))
        svc._last_req_at = now - 2.0
        with self.assertRaises(TdxRateLimitError):
            svc._acquire_slot(priority=1, max_wait=0.2)


class GeocodeAndIntercityPlannerTests(unittest.TestCase):
    def test_geocode_filters_china_and_deduplicates_nearby(self) -> None:
        from backend.services import geocode_service as gs

        fake_photon_resp = {
            "features": [
                {
                    "geometry": {"coordinates": [118.08, 24.47]},
                    "properties": {"name": "日月潭", "countrycode": "CN", "city": "厦门市", "state": "福建省"},
                },
                {
                    "geometry": {"coordinates": [120.9155, 23.8655]},
                    "properties": {"name": "日月潭", "countrycode": "TW", "city": "南投縣"},
                },
                {
                    "geometry": {"coordinates": [120.9157, 23.8656]},
                    "properties": {"name": "日月潭", "countrycode": "TW", "city": "南投縣"},
                },
            ]
        }

        class _R:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return fake_photon_resp

        with mock.patch("backend.services.geocode_service.requests.get", return_value=_R()):
            photon = gs._call_photon("日月潭", None, None, 6)
        self.assertEqual(len(photon), 2)
        self.assertTrue(all("廈門" not in p["address"] and "厦门" not in p["address"] for p in photon))

        with (
            mock.patch("backend.services.geocode_service.cache_store.get", return_value=None),
            mock.patch("backend.services.geocode_service.cache_store.set"),
            mock.patch("backend.services.geocode_service.GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(gs, "_call_photon", return_value=photon),
            mock.patch.object(gs, "_call_nominatim", return_value=[]),
        ):
            res = gs.search_address_or_shop("日月潭", limit=6)
        self.assertEqual(len(res["places"]), 1)

    def test_intercity_rail_planner_suggests_thsr_and_tra(self) -> None:
        from backend.services.planner_service import PlannerService

        plans = PlannerService._build_intercity_rail_plans(25.0478, 121.5170, 24.1369, 120.6850, 132000.0)
        self.assertGreaterEqual(len(plans), 2)
        modes = {p["legs"][0]["mode"] for p in plans}
        self.assertIn("THSR", modes)
        self.assertIn("TRA", modes)
        self.assertEqual(plans[0]["kind"], "intercity_rail")

    def test_planner_depart_and_arrive_time_modes(self) -> None:
        from backend.services.planner_service import PlannerService

        svc = PlannerService()
        d = _future_date(3)
        # Use intercity pair so it runs fast & deterministically without needing live Taipei bus stops
        with mock.patch("backend.services.planner_service.bus_service.plan_direct_buses", return_value={"poles": [], "total_direct_routes": 0}):
            dep_res = svc.plan_trip(
                25.0478, 121.5170, 24.1369, 120.6850,
                time_mode="depart", target_time=f"{d}T08:30",
            )
            arr_res = svc.plan_trip(
                25.0478, 121.5170, 24.1369, 120.6850,
                time_mode="arrive", target_time=f"{d}T10:00",
            )
        self.assertEqual(dep_res["time_mode"], "depart")
        self.assertEqual(dep_res["target_date"], d)
        p_dep = dep_res["plans"][0]
        self.assertEqual(p_dep["departure_time"], "08:30")
        self.assertEqual(p_dep["legs"][0]["target_date"], d)

        self.assertEqual(arr_res["time_mode"], "arrive")
        p_arr = arr_res["plans"][0]
        self.assertEqual(p_arr["arrival_time"], "10:00")
        self.assertNotEqual(p_arr["departure_time"], "10:00")
        self.assertFalse(p_arr["is_past_departure"])


if __name__ == "__main__":
    unittest.main()
