"""Tests for MRT LiveBoard formatting and TRTC upstream train estimation."""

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

from backend.services.mrt_service import MrtService, _format_metro_eta, tdx_service  # noqa: E402


class MrtArrivalTests(unittest.TestCase):
    def test_format_metro_eta_uses_minutes(self) -> None:
        self.assertEqual(_format_metro_eta(0)["status"], "arriving")
        self.assertEqual(_format_metro_eta(0)["label"], "進站中")

        one = _format_metro_eta(1)
        self.assertEqual(one["status"], "soon")
        self.assertEqual(one["label"], "1 分鐘")
        self.assertEqual(one["seconds"], 60)

        five = _format_metro_eta(5)
        self.assertEqual(five["status"], "eta")
        self.assertEqual(five["label"], "5 分鐘")
        self.assertEqual(five["seconds"], 300)

    def test_trtc_upstream_estimation_when_no_train_at_station(self) -> None:
        svc = MrtService()
        board = [
            {
                "LineID": "BL",
                "StationID": "BL10",
                "StationName": {"Zh_tw": "龍山寺"},
                "TripHeadSign": "往南港展覽館",
                "DestinationStationID": "BL23",
                "DestinationStationName": {"Zh_tw": "南港展覽館"},
                "EstimateTime": 0,
            },
            {
                "LineID": "BL",
                "StationID": "BL13",
                "StationName": {"Zh_tw": "善導寺"},
                "TripHeadSign": "往頂埔",
                "DestinationStationID": "BL01",
                "DestinationStationName": {"Zh_tw": "頂埔"},
                "EstimateTime": 0,
            },
            {
                "LineID": "G",
                "StationID": "G10",
                "StationName": {"Zh_tw": "中正紀念堂"},
                "TripHeadSign": "往松山",
                "DestinationStationID": "G19",
                "DestinationStationName": {"Zh_tw": "松山"},
                "EstimateTime": 0,
            },
        ]
        with (
            mock.patch.object(type(tdx_service), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(tdx_service, "get_metro_liveboard", return_value=board),
            mock.patch("backend.services.mrt_service.bus_service.get_nearby_physical_stops", return_value=[]),
        ):
            detail = svc.get_station_detail("TRTC", "BL11")  # 西門 (BL11 + G12)

        self.assertIsNotNone(detail)
        arrivals = detail["arrivals"]
        self.assertEqual(len(arrivals), 3)
        by_dest = {a["dest_id"]: a for a in arrivals}
        self.assertEqual(by_dest["BL23"]["stops_away"], 1)
        self.assertEqual(by_dest["BL23"]["train_station"], "龍山寺")
        self.assertTrue(by_dest["BL23"]["estimated"])
        self.assertEqual(by_dest["BL01"]["stops_away"], 2)
        self.assertEqual(by_dest["G19"]["stops_away"], 2)

    def test_trtc_orange_line_luzhou_branch_topology(self) -> None:
        svc = MrtService()
        board = [
            {
                "LineID": "O",
                "StationID": "O51",
                "StationName": {"Zh_tw": "三和國中"},
                "TripHeadSign": "往南勢角",
                "DestinationStationID": "O01",
                "DestinationStationName": {"Zh_tw": "南勢角"},
                "EstimateTime": 0,
            },
            {
                "LineID": "O",
                "StationID": "O19",
                "StationName": {"Zh_tw": "輔大"},
                "TripHeadSign": "往迴龍",
                "DestinationStationID": "O21",
                "DestinationStationName": {"Zh_tw": "迴龍"},
                "EstimateTime": 0,
            },
        ]
        with (
            mock.patch.object(type(tdx_service), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(tdx_service, "get_metro_liveboard", return_value=board),
            mock.patch("backend.services.mrt_service.bus_service.get_nearby_physical_stops", return_value=[]),
        ):
            o12 = svc.get_station_detail("TRTC", "O12")  # 大橋頭: O51 -> O12 -> O01 passes through
            o52 = svc.get_station_detail("TRTC", "O52")  # 徐匯中學: neither train approaches O52

        self.assertEqual(len(o12["arrivals"]), 1)
        self.assertEqual(o12["arrivals"][0]["train_station"], "三和國中")
        self.assertEqual(o12["arrivals"][0]["stops_away"], 2)
        self.assertEqual(len(o52["arrivals"]), 0)

    def test_official_travel_times_and_tymc_loaded(self) -> None:
        svc = MrtService()
        self.assertIn("TRTC", svc._official_hops)
        self.assertGreater(len(svc._official_hops["TRTC"]), 100)
        # Official TRTC hop BL12(台北車站) -> BL11(西門) should exist in seconds
        self.assertIn("BL12>BL11", svc._official_hops["TRTC"])
        # TYMC should have full 22 stations
        self.assertGreaterEqual(len(svc._by_system.get("TYMC", [])), 22)

    def test_tdx_429_serves_stale_cache_and_backs_off(self) -> None:
        import time
        from backend.services.tdx_service import TdxService

        svc = TdxService()
        # Seed a stale cache entry (expired 45s > 20s live TTL, within 180s stale max)
        stale_data = [{"StationID": "BL11", "EstimateTime": 1}]
        svc._board_cache["TRTC"] = (time.time() - 45.0, stale_data)

        resp_429 = mock.MagicMock()
        resp_429.status_code = 429
        resp_429.raise_for_status.side_effect = Exception("429 Too Many Requests")

        with (
            mock.patch.object(type(svc), "is_configured", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(svc, "_get_access_token", return_value="tok"),
            mock.patch("backend.services.tdx_service.requests.get", return_value=resp_429) as get_mock,
        ):
            res1 = svc.get_metro_liveboard("TRTC")
            # Second call during backoff window should not hit requests.get again
            res2 = svc.get_metro_liveboard("TRTC")

        self.assertEqual(res1, stale_data)
        self.assertEqual(res2, stale_data)
        self.assertEqual(get_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
