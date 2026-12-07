"""本機 OSM 店家索引（backend/services/osm_local.py）與 Overpass 備援順序。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.services.enrich_service as es  # noqa: E402
import backend.services.food_service as fs  # noqa: E402
import backend.services.osm_local as ol  # noqa: E402

_spec = importlib.util.spec_from_file_location("build_osm_food", ROOT / "tools" / "build_osm_food.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)  # type: ignore[union-attr]

LAT, LON = 25.0400, 121.5100


def _row(kind, oid, lat, lon, name, amenity=None, shop=None, **tags):
    vals = {"name": name, "amenity": amenity, "shop": shop, **{k.replace("_", ":"): v for k, v in tags.items()}}
    return [kind, oid, lat, lon, *[vals.get(f) for f in build.TAG_FIELDS]]


ROWS = [
    _row("node", 1, 25.0401, 121.5101, "【測試資料】近的麵店", "restaurant", cuisine="noodle",
         addr_street="測試路", addr_housenumber="1號"),
    _row("way", 2, 25.0420, 121.5100, "【測試資料】美食街", "food_court"),
    _row("node", 3, 25.0405, 121.5100, "【測試資料】酒吧", "bar"),
    _row("way", 4, 25.0403, 121.5100, "【測試資料】麵包大樓", "bakery"),  # 原 Overpass 只收 node 的 bakery
    _row("node", 5, 25.0402, 121.5102, "【測試資料】手搖飲", None, "beverages", diet_vegan="yes"),
    _row("node", 6, 25.0600, 121.5100, "【測試資料】很遠的店", "restaurant"),  # 約 2.2 km
    _row("node", 7, 25.0399, 121.5099, "【測試資料】藥局", "pharmacy"),
]


class _TmpIndexMixin:
    def setUp(self) -> None:  # noqa: D401
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "osm_food_tw.json.gz"
        with contextlib.redirect_stdout(io.StringIO()):
            build.write(ROWS, self.path, None)
        self.index = ol.OsmLocalIndex(self.path)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class OsmLocalIndexTests(_TmpIndexMixin, unittest.TestCase):
    def test_nearby_returns_overpass_shaped_elements_sorted_by_distance(self) -> None:
        els = self.index.nearby(LAT, LON, 500, amenities=("restaurant", "food_court", "bar"))
        names = [e["tags"]["name"] for e in els]
        self.assertEqual(names, ["【測試資料】近的麵店", "【測試資料】酒吧", "【測試資料】美食街"])
        self.assertEqual(els[0]["lat"], 25.0401)
        self.assertEqual(els[0]["tags"]["addr:street"], "測試路")
        self.assertEqual(els[2]["center"], {"lat": 25.042, "lon": 121.51})  # way → center，同 Overpass
        self.assertNotIn("shop", els[0]["tags"])  # 空欄位不放進 tags

    def test_radius_and_category_filters(self) -> None:
        far = self.index.nearby(LAT, LON, 3000, amenities=("restaurant",))
        self.assertEqual([e["id"] for e in far], [1, 6])
        anything = self.index.nearby(LAT, LON, 500)
        self.assertIn("【測試資料】藥局", [e["tags"]["name"] for e in anything])  # amenities=None＝全部 amenity
        shops = self.index.nearby(LAT, LON, 500, amenities=(), shops=("beverages",))
        self.assertEqual([e["id"] for e in shops], [5])
        node_only = self.index.nearby(LAT, LON, 500, amenities=("bakery",), node_only_amenities=("bakery",))
        self.assertEqual(node_only, [])

    def test_limit_and_info(self) -> None:
        self.assertEqual(len(self.index.nearby(LAT, LON, 3000, limit=2)), 2)
        info = self.index.info()
        self.assertEqual(info["count"], len(ROWS))
        self.assertIn("OpenStreetMap", info["attribution"])

    def test_missing_or_broken_file_means_unavailable(self) -> None:
        self.assertIsNone(ol.OsmLocalIndex(Path(self._tmp.name) / "none.json.gz").nearby(LAT, LON, 500))
        self.assertIsNone(ol.OsmLocalIndex(None).nearby(LAT, LON, 500))
        bad = Path(self._tmp.name) / "bad.json.gz"
        bad.write_bytes(b"not gzip")
        self.assertIsNone(ol.OsmLocalIndex(bad).nearby(LAT, LON, 500))

    def test_default_index_is_disabled_in_tests(self) -> None:
        self.assertFalse(ol.osm_local_index.available())

    def test_auto_rebuild_only_on_home_outside_tests(self) -> None:
        self.assertFalse(ol.start_auto_rebuild("cloud"))
        self.assertFalse(ol.start_auto_rebuild("home"))  # TESTING=1


class FoodPreviewUsesLocalTests(_TmpIndexMixin, unittest.TestCase):
    def test_preview_uses_local_without_overpass_or_cache(self) -> None:
        with mock.patch.object(fs, "osm_local_index", self.index), \
                mock.patch.object(fs, "_fetch_overpass_elements") as overpass, \
                mock.patch.object(fs.cache_store, "set") as cache_set:
            res = fs.food_service._search_osm_preview(LAT, LON, 500, "")
        overpass.assert_not_called()
        cache_set.assert_not_called()
        self.assertEqual(res["osm_source"], "local")
        self.assertIsNone(res["osm_error"])
        names = [p["name"] for p in res["places"]]
        # 預覽類別不含酒吧、手搖飲、藥局；way 型 bakery 照原 Overpass 查詢排除
        self.assertEqual(names, ["【測試資料】近的麵店", "【測試資料】美食街"])
        self.assertEqual(res["places"][0]["address"], "測試路1號")
        self.assertEqual(res["places"][0]["source"], "osm_preview")

    def test_preview_keyword_filter(self) -> None:
        with mock.patch.object(fs, "osm_local_index", self.index):
            res = fs.food_service._search_osm_preview(LAT, LON, 500, "美食街")
        self.assertEqual([p["name"] for p in res["places"]], ["【測試資料】美食街"])

    def test_falls_back_to_overpass_without_local_file(self) -> None:
        el = {"type": "node", "lat": 25.0401, "lon": 121.5101, "tags": {"name": "【測試資料】Overpass 店", "amenity": "cafe"}}
        with mock.patch.object(fs, "osm_local_index", ol.OsmLocalIndex(None)), \
                mock.patch.object(fs, "_fetch_overpass_elements", return_value=[el]) as overpass, \
                mock.patch.object(fs.cache_store, "get", return_value=None), \
                mock.patch.object(fs.cache_store, "set"):
            res = fs.food_service._search_osm_preview(LAT, LON, 500, "")
        overpass.assert_called_once()
        self.assertNotIn("osm_source", res)
        self.assertEqual([p["name"] for p in res["places"]], ["【測試資料】Overpass 店"])


class EnrichUsesLocalTests(_TmpIndexMixin, unittest.TestCase):
    def test_osm_area_uses_local(self) -> None:
        with mock.patch.object(ol, "osm_local_index", self.index), \
                mock.patch.object(fs, "_fetch_overpass_elements") as overpass:
            entries, pending = es.osm_area(LAT, LON, 300)
        overpass.assert_not_called()
        self.assertFalse(pending)
        names = {e["names"][0] for e in entries}
        self.assertIn("【測試資料】酒吧", names)  # enrich 類別含酒吧
        self.assertIn("【測試資料】手搖飲", names)  # 與飲料店
        self.assertNotIn("【測試資料】藥局", names)
        drink = next(e for e in entries if e["names"][0] == "【測試資料】手搖飲")
        self.assertEqual(drink["veg"], "vegan")


if __name__ == "__main__":
    unittest.main()
