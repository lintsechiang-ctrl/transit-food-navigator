"""Overture 店家比對（backend/services/overture_local.py）：OSM 店家在附近找不到就標「可能已歇業」。"""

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

import backend.services.food_service as fs  # noqa: E402
import backend.services.osm_local as ol  # noqa: E402
import backend.services.overture_local as ov  # noqa: E402

_spec = importlib.util.spec_from_file_location("build_overture_food", ROOT / "tools" / "build_overture_food.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)  # type: ignore[union-attr]
_ospec = importlib.util.spec_from_file_location("build_osm_food", ROOT / "tools" / "build_osm_food.py")
osm_build = importlib.util.module_from_spec(_ospec)
_ospec.loader.exec_module(osm_build)  # type: ignore[union-attr]

LAT, LON = 25.0400, 121.5100


def _osm_row(oid, lat, lon, name, **tags):
    vals = {"name": name, "amenity": "restaurant", **{k.replace("_", ":"): v for k, v in tags.items()}}
    return ["node", oid, lat, lon, *[vals.get(f) for f in osm_build.TAG_FIELDS]]


class NameTests(unittest.TestCase):
    def test_variants_width_and_punctuation_fold(self) -> None:
        self.assertEqual(ov.norm_name("丸亀製麺"), ov.norm_name("丸龜製麵"))
        self.assertEqual(ov.norm_name("ＡＢＣ Cafe・咖啡"), "abccafe咖啡")
        self.assertEqual(ov.norm_name("路易莎咖啡 門市"), "路易莎咖啡")

    def test_match_by_containment_or_similarity(self) -> None:
        n = ov.norm_name
        self.assertTrue(ov.names_match(n("海底撈火鍋"), n("海底撈火鍋 西門店")))
        self.assertTrue(ov.names_match(n("阿桂排骨麵"), n("阿桂排骨麵店")))
        self.assertFalse(ov.names_match(n("阿桂排骨麵"), n("小南門豆花")))


class _TmpData:
    def setUp(self) -> None:  # noqa: D401
        self._tmp = tempfile.TemporaryDirectory()
        d = Path(self._tmp.name)
        self.ov_path = d / "overture_food_tw.json.gz"
        rows = [
            [25.0401, 121.5101, [ov.norm_name("【測試資料】還在的麵店 測試路店")]],
            [25.0405, 121.5100, [ov.norm_name("【測試資料】倒掉的咖啡")], "permanently_closed"],
            [25.0500, 121.5100, [ov.norm_name("【測試資料】搬走的飯館")]],  # 約 1.1 km 外
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            build.write(rows, self.ov_path, "2026-11-18.0")
        self.index = ov.OvertureLocalIndex(self.ov_path)
        self.osm_path = d / "osm_food_tw.json.gz"
        with contextlib.redirect_stdout(io.StringIO()):
            osm_build.write(
                [
                    _osm_row(1, 25.0402, 121.5102, "【測試資料】還在的麵店"),
                    _osm_row(2, 25.0404, 121.5101, "【測試資料】倒掉的咖啡"),
                    _osm_row(3, 25.0403, 121.5099, "【測試資料】搬走的飯館"),
                ],
                self.osm_path,
                None,
            )
        self.osm = ol.OsmLocalIndex(self.osm_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class CheckTests(_TmpData, unittest.TestCase):
    def test_open_closed_and_missing(self) -> None:
        self.assertEqual(self.index.check(["【測試資料】還在的麵店"], 25.0402, 121.5102), "open")
        self.assertEqual(self.index.check(["【測試資料】倒掉的咖啡"], 25.0404, 121.5101), "closed")
        self.assertEqual(self.index.check(["【測試資料】搬走的飯館"], 25.0403, 121.5099), "missing")
        self.assertEqual(self.index.info()["release"], "2026-11-18.0")

    def test_no_data_means_no_opinion(self) -> None:
        self.assertIsNone(ov.OvertureLocalIndex(None).check(["任何店"], LAT, LON))
        self.assertIsNone(ov.overture_local_index.check(["任何店"], LAT, LON))  # TESTING=1 不讀真實檔

    def test_osm_preview_flags_shops_overture_cannot_find(self) -> None:
        with mock.patch.object(fs, "osm_local_index", self.osm), mock.patch.object(fs, "overture_local_index", self.index):
            res = fs.food_service._search_osm_preview(LAT, LON, 500, "")
        flags = {p["name"]: p.get("maybe_closed") for p in res["places"]}
        self.assertEqual(
            flags,
            {"【測試資料】還在的麵店": None, "【測試資料】倒掉的咖啡": "closed", "【測試資料】搬走的飯館": "missing"},
        )

    def test_build_keeps_food_and_unclassified_taiwan_rows(self) -> None:
        row = {"names": {"primary": "【測試資料】麵店", "common": [("en", "Test Noodles")]}, "brand": {"names": {"primary": None}}}
        self.assertEqual(build._names(row), [ov.norm_name("【測試資料】麵店"), "testnoodles"])


if __name__ == "__main__":
    unittest.main()
