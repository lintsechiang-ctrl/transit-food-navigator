"""本機 OpenStreetMap 餐飲店家索引（取代常掛掉的公開 Overpass 伺服器）。

資料檔 backend/data/osm_food_tw.json.gz 由 tools/build_osm_food.py 從 Geofabrik 台灣 PBF 產生
（© OpenStreetMap contributors，ODbL 1.0）。雲端只讀部署時一起上傳的檔案；家裡主機裝了 osmium 時
每 7 天在背景重建一次（`start_auto_rebuild`）。

`nearby()` 回傳與 Overpass `out center` 相同格式的元素，呼叫端不用改解析；沒有資料檔時回 None，
呼叫端再退回 Overpass。
"""
from __future__ import annotations

import gzip
import importlib.util
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from backend.config import DATA_DIR

logger = logging.getLogger(__name__)

DATA_FILE = Path(DATA_DIR) / "osm_food_tw.json.gz"
CELL_DEG = 0.01  # 約 1.1 km（緯度）× 1.0 km（經度，台灣）
RELOAD_CHECK_SECONDS = 60.0
REBUILD_MAX_AGE_DAYS = 7.0
REBUILD_CHECK_SECONDS = 6 * 3600
BUILD_TOOL = Path(__file__).resolve().parents[2] / "tools" / "build_osm_food.py"


class OsmLocalIndex:
    def __init__(self, path: Optional[Path] = DATA_FILE) -> None:
        self.path = Path(path) if path is not None else None  # None＝停用（測試預設）
        self._lock = threading.Lock()
        self._cells: dict[tuple[int, int], list[tuple]] = {}
        self._fields: list[str] = []
        self._meta: dict[str, Any] = {}
        self._mtime: Optional[float] = None
        self._checked = 0.0

    # ---- 載入 ----
    def _load_locked(self) -> None:
        try:
            if self.path is None:
                raise OSError("disabled")
            mtime = self.path.stat().st_mtime
        except OSError:
            self._cells, self._fields, self._meta, self._mtime = {}, [], {}, None
            return
        if mtime == self._mtime:
            return
        try:
            with gzip.open(self.path, "rt", encoding="utf-8") as fh:
                payload = json.load(fh)
            fields = list(payload["fields"])
            i_lat, i_lon = fields.index("lat"), fields.index("lon")
            cells: dict[tuple[int, int], list[tuple]] = {}
            for row in payload["rows"]:
                key = (math.floor(row[i_lat] / CELL_DEG), math.floor(row[i_lon] / CELL_DEG))
                cells.setdefault(key, []).append(tuple(row))
        except Exception as exc:  # 壞檔不影響服務：當作沒有資料，退回 Overpass
            logger.warning("OSM 本機資料讀取失敗：%s", str(exc)[:160])
            self._cells, self._fields, self._meta, self._mtime = {}, [], {}, mtime
            return
        self._cells, self._fields, self._mtime = cells, fields, mtime
        self._meta = {k: payload.get(k) for k in ("generated", "source_time", "attribution", "license")}
        self._meta["count"] = len(payload["rows"])
        logger.info("OSM 本機資料載入 %s 家（%s）", self._meta["count"], self._meta.get("generated"))

    def _ensure(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._mtime is None or now - self._checked > RELOAD_CHECK_SECONDS:
                self._checked = now
                self._load_locked()
            return bool(self._cells)

    def available(self) -> bool:
        return self._ensure()

    def info(self) -> dict[str, Any]:
        self._ensure()
        return dict(self._meta) if self._cells else {}

    # ---- 查詢 ----
    def nearby(
        self,
        lat: float,
        lon: float,
        radius_m: float,
        *,
        amenities: Optional[Iterable[str]] = None,
        shops: Iterable[str] = (),
        node_only_amenities: Iterable[str] = (),
        limit: int = 400,
    ) -> Optional[list[dict[str, Any]]]:
        """半徑內有店名的餐飲 POI（近到遠，最多 limit 筆）；沒有資料檔時回 None。

        amenities：要的 amenity（None＝全部）；shops：另外要的 shop 類別；
        node_only_amenities：只收 node 的 amenity（對應原 Overpass 查詢 way 少列的類別）。
        """
        if not self._ensure():
            return None
        fields = self._fields
        idx = {name: i for i, name in enumerate(fields)}
        amen = set(amenities) if amenities is not None else None
        shop_set = set(shops)
        node_only = set(node_only_amenities)
        dlat = radius_m / 111_320.0
        dlon = radius_m / (111_320.0 * max(0.2, math.cos(math.radians(lat))))
        r0, r1 = math.floor((lat - dlat) / CELL_DEG), math.floor((lat + dlat) / CELL_DEG)
        c0, c1 = math.floor((lon - dlon) / CELL_DEG), math.floor((lon + dlon) / CELL_DEG)
        coslat = math.cos(math.radians(lat))
        hits: list[tuple[float, tuple]] = []
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                for row in self._cells.get((r, c), ()):
                    a = row[idx["amenity"]] if "amenity" in idx else None
                    s = row[idx["shop"]] if "shop" in idx else None
                    ok = (amen is None and bool(a)) or (amen is not None and a in amen) or (s in shop_set)
                    if not ok:
                        continue
                    if a in node_only and s not in shop_set and row[idx["type"]] != "node":
                        continue
                    # 等距圓柱近似，1~3 km 內誤差可忽略
                    dy = (row[idx["lat"]] - lat) * 111_320.0
                    dx = (row[idx["lon"]] - lon) * 111_320.0 * coslat
                    d = math.hypot(dx, dy)
                    if d <= radius_m:
                        hits.append((d, row))
        hits.sort(key=lambda h: h[0])
        out = []
        tag_names = [f for f in fields if f not in ("type", "id", "lat", "lon")]
        for _, row in hits[: max(0, limit)]:
            tags = {k: row[idx[k]] for k in tag_names if row[idx[k]]}
            el: dict[str, Any] = {"type": row[idx["type"]], "id": row[idx["id"]], "tags": tags}
            if el["type"] == "node":
                el["lat"], el["lon"] = row[idx["lat"]], row[idx["lon"]]
            else:
                el["center"] = {"lat": row[idx["lat"]], "lon": row[idx["lon"]]}
            out.append(el)
        return out


# 測試（TESTING=1）預設不讀真實資料檔，避免結果隨本機有沒有建置而不同；測試要用時自己建實例替換。
osm_local_index = OsmLocalIndex(None if os.getenv("TESTING") == "1" else DATA_FILE)


# ---- 家裡主機：每 7 天背景重建 ----
_rebuild_started = False


def _data_age_days() -> Optional[float]:
    try:
        return (time.time() - DATA_FILE.stat().st_mtime) / 86400
    except OSError:
        return None


def _rebuild_once() -> None:
    age = _data_age_days()
    if age is not None and age < REBUILD_MAX_AGE_DAYS:
        return
    logger.info("OSM 本機資料%s，背景重建中（下載約 330MB）", "不存在" if age is None else f"已 {age:.1f} 天")
    try:
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(BUILD_TOOL), "--if-older-than-days", str(REBUILD_MAX_AGE_DAYS)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=3600, env=env, cwd=str(BUILD_TOOL.parents[1]),
        )
        if proc.returncode != 0:
            logger.warning("OSM 本機資料重建失敗：%s", (proc.stderr or proc.stdout)[-300:])
        else:
            logger.info("OSM 本機資料重建完成：%s", (proc.stdout or "").strip()[-160:])
    except Exception as exc:
        logger.warning("OSM 本機資料重建失敗：%s", str(exc)[:160])


def _rebuild_loop() -> None:
    while True:
        _rebuild_once()
        time.sleep(REBUILD_CHECK_SECONDS)


def start_auto_rebuild(host_role: str) -> bool:
    """家裡主機且裝了 osmium、有建置工具時，啟動背景重建執行緒（雲端不做）。"""
    global _rebuild_started
    if _rebuild_started or host_role != "home" or os.getenv("TESTING") == "1":
        return False
    if os.getenv("OSM_LOCAL_REBUILD", "1") == "0":
        return False
    if not BUILD_TOOL.exists() or importlib.util.find_spec("osmium") is None:
        return False
    _rebuild_started = True
    threading.Thread(target=_rebuild_loop, name="osm-local-rebuild", daemon=True).start()
    return True
