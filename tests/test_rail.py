"""Tests for Taiwan High Speed Rail (THSR) and Taiwan Railways (TRA) service & endpoints."""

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

from backend.services.rail_service import RailService, _clean_tra_type, _duration_min  # noqa: E402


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

        def fake_get(url, cache_key, ttl, use_disk_cache=False):
            return fake_fare if "ODFare" in url else fake_tt

        with mock.patch.object(svc, "_tdx_get", side_effect=fake_get):
            res = svc.search_timetable("THSR", "1000", "1040", date_str="2026-12-07", show_all=True)

        self.assertEqual(res["origin"]["name"], "台北")
        self.assertEqual(res["dest"]["name"], "台中")
        self.assertEqual(res["fares"]["standard"], 700)
        self.assertEqual(res["fares"]["non_reserved"], 675)
        self.assertEqual(len(res["trains"]), 1)
        self.assertEqual(res["trains"][0]["duration_min"], 47)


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

        class _R:
            def __init__(self, d):
                self._d = d
            def raise_for_status(self):
                pass
            def json(self):
                return self._d

        with (
            mock.patch("backend.services.tw_bus_service.tdx_service._get_access_token", return_value="tok"),
            mock.patch.object(type(__import__("backend.services.tdx_service", fromlist=["tdx_service"]).tdx_service), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch("backend.services.tw_bus_service.requests.get", side_effect=[_R(stops_raw), _R(eta_raw)]),
        ):
            poles = svc.get_nearby_physical_stops(24.1369, 120.6850, radius_m=400)

        self.assertEqual(len(poles), 1)
        self.assertEqual(poles[0]["name"], "臺中車站(臺灣大道)")
        self.assertEqual(poles[0]["compass"]["short"], "西")
        self.assertEqual(poles[0]["routes"][0]["route_name"], "300")
        self.assertEqual(poles[0]["routes"][0]["approaching_bus"]["bus_id"], "EAA-300")


if __name__ == "__main__":
    unittest.main()
