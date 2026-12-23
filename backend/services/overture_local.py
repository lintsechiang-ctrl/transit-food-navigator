"""本機 Overture Maps 餐飲店家索引：用來核對 OpenStreetMap 店家是否還在。

OSM 在台灣有不少店收了沒人刪。Overture Maps（Meta、Microsoft 等來源，每月更新）的店家多很多也比較新，
所以 OSM 店家在附近找不到同名的 Overture 店（或 Overture 標示已歇業）時，標成「可能已歇業」
（`maybe_closed`），前端排到「其他」、不讓「幫我抽一家」抽到。找不到不等於一定關了
（例如 OSM 寫中文、Overture 只有英文店名），所以只標示、不刪除。

資料檔 backend/data/overture_food_tw.json.gz 由 tools/build_overture_food.py 產生
（© Overture Maps Foundation，CDLA-Permissive-2.0）。沒有資料檔時 `check()` 回 None，呼叫端不標示。
"""
from __future__ import annotations

import difflib
import gzip
import json
import logging
import math
import os
import re
import threading
from collections import OrderedDict
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Optional

from backend.config import DATA_DIR

logger = logging.getLogger(__name__)

DATA_FILE = Path(DATA_DIR) / "overture_food_tw.json.gz"
CELL_DEG = 0.005
RELOAD_CHECK_SECONDS = 60.0
MATCH_RADIUS_M = 120.0
ATTRIBUTION = "© Overture Maps Foundation（CDLA-Permissive-2.0）"

# 異體字與常見寫法差異（OSM「丸亀製麺」對 Overture「丸龜製麵」）
_VARIANTS = str.maketrans({"亀": "龜", "麺": "麵", "麪": "麵", "臺": "台", "鷄": "雞", "舗": "鋪", "舖": "鋪", "珈": "咖", "琲": "啡"})
_PUNCT = re.compile(r"[\s\-_·・．.,，、()（）【】\[\]「」『』'\"’&＆/|｜:：!！?？~～]+")
_BRANCH = re.compile(r"(分店|總店|門市|旗艦店|直營店)$")


def norm_name(name: str) -> str:
    """Lower-case, half-width, variant-folded, punctuation-free name for matching."""
    s = unicodedata.normalize("NFKC", name or "").lower().translate(_VARIANTS)
    s = _PUNCT.sub("", s)
    return _BRANCH.sub("", s) or s


def names_match(a: str, b: str) -> bool:
    """Both already normalised. Same, one contains the other, or close enough."""
    if not a or not b:
        return False
    if a == b:
        return True
    # Two-character names ("小館", "麵屋") are inside many others, so containment needs three
    if min(len(a), len(b)) < 3:
        return False
    if a in b or b in a:
        return True
    sm = difflib.SequenceMatcher(None, a, b)
    return sm.real_quick_ratio() >= 0.75 and sm.quick_ratio() >= 0.75 and sm.ratio() >= 0.75


class OvertureLocalIndex:
    """Shops grouped in ~550m cells. Each cell is ONE string of lines "lat\tlon\tstatus\tname\x1fname"
    (about 20MB for all of Taiwan); only the few cells a query touches are split, and the last
    PARSED_CACHE of them are kept parsed. Keeps the 512MB Cloud Run instance well clear of its limit."""

    PARSED_CACHE = 256

    def __init__(self, path: Optional[Path] = DATA_FILE) -> None:
        self.path = Path(path) if path is not None else None  # None＝停用（測試預設）
        self._lock = threading.Lock()
        self._cells: dict[tuple[int, int], str] = {}
        self._parsed: "OrderedDict[tuple[int, int], list[tuple[float, float, str, tuple[str, ...]]]]" = OrderedDict()
        self._meta: dict[str, Any] = {}
        self._mtime: Optional[float] = None
        self._checked = 0.0

    def _load_locked(self) -> None:
        try:
            if self.path is None:
                raise OSError("disabled")
            mtime = self.path.stat().st_mtime
        except OSError:
            self._cells, self._meta, self._mtime = {}, {}, None
            self._parsed.clear()
            return
        if mtime == self._mtime:
            return
        try:
            groups: dict[tuple[int, int], list[str]] = {}
            count = 0
            with gzip.open(self.path, "rt", encoding="utf-8") as fh:
                meta = json.loads(fh.readline())
                if meta.get("format") != 2:
                    raise ValueError(f"不支援的格式 {meta.get('format')}")
                for line in fh:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    lat_s, lon_s, _ = line.split("\t", 2)
                    key = (math.floor(float(lat_s) / CELL_DEG), math.floor(float(lon_s) / CELL_DEG))
                    groups.setdefault(key, []).append(line)
                    count += 1
            cells = {k: "\n".join(v) for k, v in groups.items()}
            del groups
        except Exception as exc:  # 壞檔不影響服務：當作沒有資料
            logger.warning("Overture 本機資料讀取失敗：%s", str(exc)[:160])
            self._cells, self._meta, self._mtime = {}, {}, mtime
            self._parsed.clear()
            return
        self._cells, self._mtime = cells, mtime
        self._parsed.clear()
        self._meta = {k: meta.get(k) for k in ("generated", "release", "attribution", "license")}
        self._meta["count"] = count
        logger.info("Overture 本機資料載入 %s 家（%s）", count, self._meta.get("release"))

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

    def _cell(self, key: tuple[int, int]) -> list[tuple[float, float, str, tuple[str, ...]]]:
        with self._lock:
            hit = self._parsed.get(key)
            if hit is not None:
                self._parsed.move_to_end(key)
                return hit
            raw = self._cells.get(key)
        rows = []
        if raw:
            for line in raw.split("\n"):
                lat_s, lon_s, status, names = line.split("\t", 3)
                rows.append((float(lat_s), float(lon_s), status, tuple(names.split("\x1f"))))
        with self._lock:
            self._parsed[key] = rows
            while len(self._parsed) > self.PARSED_CACHE:
                self._parsed.popitem(last=False)
        return rows

    def check(self, names: Iterable[str], lat: float, lon: float) -> Optional[str]:
        """'open' when a same-name Overture shop is nearby, 'closed' when Overture marks that one
        closed, 'missing' when none is nearby; None without data."""
        if not self._ensure():
            return None
        wanted = [n for n in {norm_name(x) for x in names if x} if n]
        if not wanted:
            return None
        dlat = MATCH_RADIUS_M / 111_320.0
        coslat = max(0.2, math.cos(math.radians(lat)))
        dlon = MATCH_RADIUS_M / (111_320.0 * coslat)
        best: Optional[tuple[float, str]] = None
        for r in range(math.floor((lat - dlat) / CELL_DEG), math.floor((lat + dlat) / CELL_DEG) + 1):
            for c in range(math.floor((lon - dlon) / CELL_DEG), math.floor((lon + dlon) / CELL_DEG) + 1):
                for plat, plon, status, pnames in self._cell((r, c)):
                    d = math.hypot((plat - lat) * 111_320.0, (plon - lon) * 111_320.0 * coslat)
                    if d > MATCH_RADIUS_M:
                        continue
                    if any(names_match(w, p) for w in wanted for p in pnames):
                        if best is None or d < best[0]:
                            best = (d, status)
        if best is None:
            return "missing"
        return "closed" if best[1] in ("permanently_closed", "closed") else "open"


# 測試（TESTING=1）預設不讀真實資料檔；測試要用時自己建實例替換。
overture_local_index = OvertureLocalIndex(None if os.getenv("TESTING") == "1" else DATA_FILE)
