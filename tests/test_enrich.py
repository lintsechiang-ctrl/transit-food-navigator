"""Free extra shop info (hygiene grades, OSM facts) and the closed-shop registry. No network calls."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend.config as config  # noqa: E402
from backend.app import app  # noqa: E402
from backend.security import rate_limiter  # noqa: E402
from backend.services import enrich_service as es  # noqa: E402
from backend.services import food_service as fs  # noqa: E402

ROWS = [
    {"業者名稱店名": "【測試資料】阿明牛肉麵", "地址": "105台北市松山區測試路四段12號1樓", "評核結果": "優"},
    {"業者名稱店名": "【測試資料】好味便當", "地址": "台北市大安區測試路1段3巷5號", "評核結果": "良"},
    {"業者名稱店名": "【測試資料】不合格店", "地址": "台北市大安區測試路9號", "評核結果": "需改善"},
]


class MemoryCache:
    def __init__(self) -> None:
        self.data: dict = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ttl=None):
        self.data[key] = value


class AddressAndNameTests(unittest.TestCase):
    def test_address_key(self) -> None:
        self.assertEqual(es.address_key("105台灣台北市松山區民生東路五段234號2樓"), ("松山區", "民生東路五段234"))
        self.assertEqual(es.address_key("台北市大安區測試路4段12號"), ("大安區", "測試路四段12"))

    def test_name_similarity(self) -> None:
        self.assertEqual(es.name_similarity("阿明牛肉麵", "阿明牛肉麵"), 1.0)
        self.assertGreaterEqual(es.name_similarity("阿明牛肉麵 松山店", "阿明牛肉麵"), 0.9)
        self.assertLess(es.name_similarity("阿明牛肉麵", "好味便當"), 0.34)


class HygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.index = es.HygieneIndex()
        self.index.load_rows(ROWS)

    def test_match_by_address_and_name(self) -> None:
        hit = self.index.lookup("阿明牛肉麵", "台北市松山區測試路4段12號")
        self.assertEqual(hit["grade"], "優")
        self.assertEqual(self.index.lookup("好味便當", "台北市大安區測試路一段3巷5號2樓")["grade"], "良")

    def test_other_shop_at_same_address_is_not_matched(self) -> None:
        self.assertIsNone(self.index.lookup("隔壁咖啡", "台北市松山區測試路四段12號"))

    def test_failed_grades_are_not_listed(self) -> None:
        self.assertIsNone(self.index.lookup("不合格店", "台北市大安區測試路9號"))


class OsmTests(unittest.TestCase):
    ELEMENTS = [
        {
            "lat": 25.05,
            "lon": 121.55,
            "tags": {"name": "【測試資料】蔬食小館", "cuisine": "vegetarian;chinese", "diet:vegetarian": "only", "opening_hours": "Mo-Fr 11:00-20:00"},
        },
        {"lat": 25.0503, "lon": 121.5503, "tags": {"name": "【測試資料】別家", "website": "https://example.com"}},
    ]

    def test_match_and_facts(self) -> None:
        entries = es.osm_entries(self.ELEMENTS)
        hit = es.match_osm({"name": "【測試資料】蔬食小館", "lat": 25.05005, "lon": 121.55005}, entries)
        facts = es.osm_facts(hit)
        self.assertEqual(facts["veg"], "全素食")
        self.assertEqual(facts["osm_hours"], "Mo-Fr 11:00-20:00")
        self.assertIn("cuisine", facts)

    def test_slow_overpass_answers_later_from_cache(self) -> None:
        cache = MemoryCache()
        release = __import__("threading").Event()

        def slow(_query):
            release.wait(2)
            return self.ELEMENTS

        with mock.patch.object(es, "cache_store", cache), mock.patch.object(fs, "_fetch_overpass_elements", side_effect=slow):
            entries, pending = es.osm_area(25.05, 121.55, 400, wait=0.05)
            self.assertIsNone(entries)
            self.assertTrue(pending)
            release.set()
            for _ in range(100):
                if not es._osm_inflight:
                    break
                __import__("time").sleep(0.01)
            entries, pending = es.osm_area(25.05, 121.55, 400, wait=0.05)
        self.assertEqual(len(entries), 2)
        self.assertFalse(pending)

    def test_failed_area_is_not_retried_right_away(self) -> None:
        with mock.patch.object(es, "cache_store", MemoryCache()), mock.patch.object(
            fs, "_fetch_overpass_elements", side_effect=RuntimeError("down")
        ) as fetch:
            self.assertEqual(es.osm_area(25.1, 121.6, 400, wait=1), (None, False))
            self.assertEqual(es.osm_area(25.1, 121.6, 400, wait=1), (None, False))
        self.assertEqual(fetch.call_count, 1)
        es._osm_failed_until.clear()

    def test_far_or_different_name_does_not_match(self) -> None:
        entries = es.osm_entries(self.ELEMENTS)
        self.assertIsNone(es.match_osm({"name": "完全不同", "lat": 25.05, "lon": 121.55}, entries))
        self.assertIsNone(es.match_osm({"name": "【測試資料】蔬食小館", "lat": 25.06, "lon": 121.55}, entries))


class ClosedRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = MemoryCache()
        p = mock.patch.object(fs, "cache_store", self.cache)
        p.start()
        self.addCleanup(p.stop)
        self.svc = fs.FoodService()
        self.svc._remember_closed(
            [
                {
                    "id": "closed1",
                    "businessStatus": "CLOSED_PERMANENTLY",
                    "displayName": {"text": "老店"},
                    "location": {"latitude": 25.04, "longitude": 121.5},
                },
                {"id": "open1", "businessStatus": "OPERATIONAL", "location": {"latitude": 25.0, "longitude": 121.5}},
            ]
        )

    def test_only_closed_shops_are_remembered(self) -> None:
        self.assertEqual(set(self.svc._closed_store.load()), {"closed1"})

    def test_osm_results_drop_known_closed_shops(self) -> None:
        result = {
            "places": [
                {"place_id": None, "name": "老店", "lat": 25.0401, "lon": 121.5001},
                {"place_id": None, "name": "新潮咖啡", "lat": 25.0401, "lon": 121.5001},
            ]
        }
        out = self.svc._drop_known_closed(result)
        self.assertEqual([p["name"] for p in out["places"]], ["新潮咖啡"])
        self.assertEqual(out["hidden_closed"], 1)

    def test_google_shops_match_only_by_their_own_id(self) -> None:
        lookup = self.svc.closed_lookup()
        # A reopened shop / nearby branch with a different id and the same name stays open
        self.assertIsNone(lookup({"place_id": "new-id", "name": "老店", "lat": 25.04, "lon": 121.5}))
        self.assertIsNotNone(lookup({"place_id": "closed1", "name": "改名", "lat": 0, "lon": 0}))

    def test_shop_shown_open_again_is_forgotten(self) -> None:
        self.svc.note_business_status([{"id": "closed1", "businessStatus": "OPERATIONAL"}])
        self.assertEqual(self.svc._closed_store.load(), {})

    def test_details_flag_permanent_closure(self) -> None:
        flag = fs.FoodService._closure_flag_from_analysis({"business_status": "CLOSED_PERMANENTLY"}, None)
        self.assertEqual(flag["source"], "google")


class EnrichEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = MemoryCache()
        index = es.HygieneIndex()
        index.load_rows(ROWS)
        for p in (
            mock.patch.object(fs, "cache_store", self.cache),
            mock.patch.object(es, "hygiene_index", index),
            mock.patch.object(es, "osm_area", return_value=(es.osm_entries(OsmTests.ELEMENTS), False)),
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
        ):
            p.start()
            self.addCleanup(p.stop)
        rate_limiter.clear("food_enrich", "127.0.0.1")
        fs.food_service._remember_closed(
            [
                {
                    "id": "gone",
                    "businessStatus": "CLOSED_PERMANENTLY",
                    "displayName": {"text": "【測試資料】收藏的老店"},
                    "location": {"latitude": 25.03, "longitude": 121.51},
                }
            ]
        )
        self.client = app.test_client()

    def test_extras_for_listed_shops(self) -> None:
        res = self.client.post(
            "/api/food/enrich",
            json={
                "lat": 25.05,
                "lon": 121.55,
                "places": [
                    {"key": "a", "name": "阿明牛肉麵", "address": "台北市松山區測試路四段12號", "lat": 25.0, "lon": 121.0},
                    {"key": "b", "name": "【測試資料】蔬食小館", "lat": 25.05, "lon": 121.55},
                    {"key": "gone", "place_id": "gone", "name": "【測試資料】收藏的老店"},
                    {"key": "c", "name": "沒有資料的店"},
                ],
            },
        )
        self.assertEqual(res.status_code, 200)
        extras = res.get_json()["extras"]
        self.assertEqual(extras["a"]["hygiene"]["grade"], "優")
        self.assertEqual(extras["b"]["veg"], "全素食")
        self.assertEqual(extras["gone"]["closure_flag"]["source"], "google")
        self.assertNotIn("c", extras)

    def test_bad_input(self) -> None:
        self.assertEqual(self.client.post("/api/food/enrich", json={"places": "x"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
