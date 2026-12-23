"""Overpass mirror fallback and error reporting for the free OSM food search."""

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


class _Resp:
    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status_code = status
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise fs.requests.HTTPError(f"{self.status_code}")

    def json(self) -> dict:
        return self._payload


ONE_SHOP = {
    "elements": [
        {"type": "node", "lat": 25.038, "lon": 121.5075, "tags": {"name": "測試麵店", "amenity": "restaurant"}}
    ]
}


class OverpassFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        fs._overpass_down_until.clear()
        self._cache_get = mock.patch.object(fs.cache_store, "get", return_value=None)
        self._cache_set = mock.patch.object(fs.cache_store, "set")
        self._cache_get.start()
        self._cache_set.start()

    def tearDown(self) -> None:
        self._cache_get.stop()
        self._cache_set.stop()
        fs._overpass_down_until.clear()

    def test_falls_back_to_mirror_when_primary_fails(self) -> None:
        calls: list[str] = []

        def fake_get(url, **_kw):
            calls.append(url)
            return _Resp(502) if url == fs.OVERPASS_URLS[0] else _Resp(200, ONE_SHOP)

        with mock.patch.object(fs.requests, "get", side_effect=fake_get):
            res = fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")

        self.assertIsNone(res["osm_error"])
        self.assertEqual([p["name"] for p in res["places"]], ["測試麵店"])
        self.assertEqual(calls[:2], list(fs.OVERPASS_URLS[:2]))

    def test_failed_endpoint_is_tried_last_next_time(self) -> None:
        calls: list[str] = []

        def fake_get(url, **_kw):
            calls.append(url)
            return _Resp(502) if url == fs.OVERPASS_URLS[0] else _Resp(200, ONE_SHOP)

        with mock.patch.object(fs.requests, "get", side_effect=fake_get):
            fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")
            calls.clear()
            fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")

        self.assertEqual(calls, [fs.OVERPASS_URLS[1]])

    def test_all_endpoints_down_reports_error_not_empty(self) -> None:
        with mock.patch.object(fs.requests, "get", side_effect=fs.requests.Timeout("slow")):
            res = fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")

        self.assertEqual(res["places"], [])
        self.assertTrue(res["osm_error"])
        fs.cache_store.set.assert_not_called()

    def test_runtime_error_remark_counts_as_failure(self) -> None:
        calls: list[str] = []

        def fake_get(url, **_kw):
            calls.append(url)
            if url == fs.OVERPASS_URLS[0]:
                return _Resp(200, {"elements": [], "remark": "runtime error: open64: osm3s_osm_base"})
            return _Resp(200, ONE_SHOP)

        with mock.patch.object(fs.requests, "get", side_effect=fake_get):
            res = fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(res["places"]), 1)

    def test_all_down_serves_last_good_result_marked_stale(self) -> None:
        store: dict[str, dict] = {}
        fs.cache_store.get.side_effect = store.get
        fs.cache_store.set.side_effect = lambda k, v, _ttl: store.__setitem__(k, v)

        with mock.patch.object(fs.requests, "get", return_value=_Resp(200, ONE_SHOP)):
            fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")
        # Short cache expires; a slightly different spot in the same area, all servers down
        for k in [k for k in store if k.startswith("osm_food:")]:
            del store[k]
        with mock.patch.object(fs.requests, "get", side_effect=fs.requests.Timeout("slow")):
            res = fs.food_service._search_osm_preview(25.0379, 121.5073, 500.0, "")

        self.assertTrue(res["osm_stale"])
        self.assertEqual([p["name"] for p in res["places"]], ["測試麵店"])
        self.assertIn("較舊資料", res["osm_error"])

    def test_slow_last_resort_mirror_gets_longer_timeout(self) -> None:
        seen: dict[str, tuple] = {}

        def fake_get(url, **kw):
            seen[url] = kw["timeout"]
            return _Resp(502) if url != fs.OVERPASS_URLS[2] else _Resp(200, ONE_SHOP)

        with mock.patch.object(fs.requests, "get", side_effect=fake_get):
            res = fs.food_service._search_osm_preview(25.0378, 121.5072, 500.0, "")

        self.assertEqual(len(res["places"]), 1)
        self.assertGreater(seen[fs.OVERPASS_URLS[2]][1], fs.OVERPASS_TIMEOUT[1])

    def test_supplement_with_osm_dedupes_and_adds_missing_alley_shops(self) -> None:
        base = {
            "mode": "google_places",
            "places": [
                {"name": "微風麵店", "lat": 25.0342, "lon": 121.5663, "rating": 4.3},
            ],
        }
        osm_payload = {
            "places": [
                {"name": "微風麵店", "lat": 25.03421, "lon": 121.56631, "rating": None},
                {"name": "101 美食街牛肉麵", "lat": 25.0339, "lon": 121.5645, "rating": None},
            ]
        }
        with mock.patch.object(fs.food_service, "_search_osm_preview", return_value=osm_payload):
            merged = fs.food_service._supplement_with_osm(base, 25.0342, 121.5663, 750.0, "")

        self.assertEqual(merged["osm_supplemented"]["added"], 1)
        names = [p["name"] for p in merged["places"]]
        self.assertEqual(names, ["微風麵店", "101 美食街牛肉麵"])
        self.assertTrue(merged["places"][1]["osm_supplement"])



class OsmTypeLabelTests(unittest.TestCase):
    def test_labels_are_chinese(self) -> None:
        from backend.services.enrich_service import osm_type_label as label

        self.assertEqual(label({"amenity": "restaurant"}), "餐廳")
        self.assertEqual(label({"cuisine": "beef_noodle;noodle;chinese"}), "牛肉麵・麵食")
        self.assertEqual(label({"cuisine": "weird_value", "amenity": "fast_food"}), "小吃／速食")
        self.assertEqual(label({"cuisine": "中式料理"}), "中式料理")
        self.assertEqual(label({"shop": "bakery"}), "麵包店")
        self.assertEqual(label({}), "餐飲")


class BasicFallbackTests(unittest.TestCase):
    def _run(self, results):
        svc = fs.food_service
        with (
            mock.patch.object(fs, "GOOGLE_PLACES_API_KEY", "k"),
            mock.patch.object(svc, "_search_google_places", side_effect=results) as g,
            mock.patch.object(svc, "_search_osm_preview", return_value={"mode": "osm_preview", "places": []}) as osm,
        ):
            return svc._search_nearby_places(25.03, 121.56), g, osm

    def test_basic_google_search_before_free_maps(self) -> None:
        exc = fs.PlacesBudgetExceeded("額度用完", sku="nearby_enterprise")
        res, g, osm = self._run([exc, {"mode": "google_places", "places": []}])
        self.assertTrue(res["basic_fallback"])
        self.assertTrue(g.call_args.kwargs["force_pro"])
        osm.assert_not_called()

    def test_free_maps_when_basic_is_used_up_too(self) -> None:
        exc = fs.PlacesBudgetExceeded("額度用完", sku="nearby_enterprise")
        res, _, osm = self._run([exc, fs.PlacesBudgetExceeded("額度用完", sku="nearby_pro")])
        self.assertTrue(res["budget_exhausted"])
        osm.assert_called_once()


if __name__ == "__main__":
    unittest.main()
