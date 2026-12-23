"""Free extra facts for shop cards, from sources other than Google (no paid API calls).

- Taipei City hygiene grading (臺北市衛生局「餐飲衛生管理分級評核」, government open data,
  updated yearly): "🧼 衛生評核 優/良". Downloaded once a month into the local cache folder.
- OpenStreetMap (Overpass): cuisine, vegetarian/vegan, website and OSM opening hours, matched
  to Google shops by name + distance. One query per ~200 m area, cached for 7 days.
- Shops Google has marked permanently closed (remembered by food_service) are reported so
  saved favourites / the OSM fallback list can flag or hide them.

Looked at but not used: the FDA national "優良餐飲業者" list stops at 2014, New Taipei only
publishes PDFs, and the tourism-bureau restaurant data has 42 shops in Taipei + New Taipei
(all on the north coast).
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

import requests

import backend.config as config
from backend.config import cache_store
from backend.geo import haversine_m
from backend.http_client import pooled_get

logger = logging.getLogger(__name__)

TAIPEI_HYGIENE_URL = (
    "https://data.taipei/api/dataset/59579c19-a561-4564-8c0f-545bfb32c0f6"
    "/resource/c5646d80-9118-4439-b924-075f96371d75/download"
)
HYGIENE_FILE = "taipei_hygiene.csv"
HYGIENE_REFRESH_SECONDS = 30 * 86400
HYGIENE_RETRY_SECONDS = 3600

OSM_ENRICH_CACHE_PREFIX = "osm_enrich:v1:"
OSM_ENRICH_CACHE_SECONDS = 7 * 86400
OSM_MATCH_METERS = 60.0
MAX_ENRICH_PLACES = 80

# OSM cuisine values -> short Chinese labels (unknown values are not shown)
CUISINE_LABELS: dict[str, str] = {
    "taiwanese": "台式", "chinese": "中式", "japanese": "日式", "korean": "韓式", "thai": "泰式",
    "vietnamese": "越南", "italian": "義式", "american": "美式", "indian": "印度", "french": "法式",
    "noodle": "麵食", "ramen": "拉麵", "udon": "烏龍麵", "dumpling": "水餃／鍋貼", "hot_pot": "火鍋",
    "barbecue": "燒烤", "bbq": "燒烤", "sushi": "壽司", "seafood": "海鮮", "beef_noodle": "牛肉麵",
    "breakfast": "早餐", "brunch": "早午餐", "burger": "漢堡", "pizza": "披薩", "sandwich": "三明治",
    "coffee_shop": "咖啡", "bubble_tea": "手搖飲", "tea": "茶飲", "dessert": "甜點", "cake": "蛋糕",
    "ice_cream": "冰品", "shaved_ice": "剉冰", "bakery": "麵包", "curry": "咖哩", "steak_house": "牛排",
    "chicken": "雞肉", "fried_chicken": "炸雞", "rice": "飯類", "congee": "粥", "vegetarian": "素食",
    "vegan": "純素", "bento": "便當", "teppanyaki": "鐵板燒", "dim_sum": "港點", "cantonese": "粵菜",
    "sichuan": "川菜", "hong_kong": "港式", "malaysian": "馬來", "mexican": "墨西哥", "spanish": "西班牙",
    "regional": "", "asian": "亞洲",
    "dumplings": "水餃／鍋貼", "hotpot": "火鍋", "noodles": "麵食", "pasta": "義大利麵", "beef_bowl": "牛丼",
    "steak": "牛排", "kebab": "沙威瑪", "donut": "甜甜圈", "fried_food": "炸物", "friture": "炸物", "juice": "果汁",
    "fish": "海鮮", "buffet": "自助餐", "coffee": "咖啡", "rice_dumpling": "粽子", "pancake": "煎餅", "soup": "湯品",
    "indonesian": "印尼", "cafe": "咖啡", "salad": "沙拉",
}
AMENITY_LABELS = {
    "restaurant": "餐廳", "cafe": "咖啡店", "fast_food": "小吃／速食", "ice_cream": "冰品", "bar": "酒吧",
    "pub": "酒吧", "food_court": "美食街", "beverages": "飲料店", "bakery": "麵包店", "pastry": "糕點",
    "tea": "茶飲", "confectionery": "甜點", "deli": "熟食", "coffee": "咖啡店",
}


def osm_type_label(tags: dict[str, Any]) -> str:
    """Chinese shop type from OSM tags; never shows raw English tag values."""
    labels = []
    for c in str(tags.get("cuisine") or "").replace(",", ";").split(";"):
        c = c.strip()
        label = CUISINE_LABELS.get(c.lower()) or (c if re.search(r"[\u4e00-\u9fff]", c) else "")
        if label and label not in labels:
            labels.append(label)
    if labels:
        return "・".join(labels[:2])
    return AMENITY_LABELS.get(tags.get("amenity") or "") or AMENITY_LABELS.get(tags.get("shop") or "") or "餐飲"

_COMPANY_SUFFIX_RE = re.compile(r"(股份有限公司|有限公司|企業社|商行|工作室|小吃部|小吃店)")
_NON_WORD_RE = re.compile(r"[\s\-‐–—_·・•．.,，、()（）\[\]【】「」『』'\"/\\&＆+＋:：!！?？#＃@]+")
_POSTAL_RE = re.compile(r"^\d{3,6}")
_CITY_RE = re.compile(r"(台北市|新北市|基隆市|桃園市)")
_DISTRICT_RE = re.compile(r"([一-鿿]{1,2}區)")
_SECTION_DIGITS = str.maketrans({"1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"})
_ROAD_NUM_RE = re.compile(
    r"([一-鿿]{1,8}?(?:路|街|大道)(?:[一二三四五六七八九十\d]{1,2}段)?)"
    r"(\d+巷)?(\d+弄)?(\d+)(?:之\d+|-\d+)?號"
)


# ---- Matching helpers (pure) ----
def normalize_name(name: str) -> str:
    s = str(name or "").lower().replace("臺", "台")
    s = _COMPANY_SUFFIX_RE.sub("", s)
    return _NON_WORD_RE.sub("", s)


def _bigrams(s: str) -> set[str]:
    return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def name_similarity(a: str, b: str) -> float:
    """0..1: 1 for equal / one contains the other, else bigram overlap (works for Chinese)."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    short, long_ = sorted((na, nb), key=len)
    if len(short) >= 2 and short in long_:
        return 0.9
    ba, bb = _bigrams(na), _bigrams(nb)
    return len(ba & bb) / max(1, min(len(ba), len(bb)))


def address_key(address: str) -> tuple[str, str]:
    """(district, road+lane+number) from a Taiwanese address; empty strings when not found.

    "105台灣台北市松山區民生東路5段234號2樓" -> ("松山區", "民生東路五段234")
    """
    s = str(address or "").replace("臺", "台").replace(" ", "").replace("台灣", "")
    s = s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    s = _POSTAL_RE.sub("", s)
    s = _CITY_RE.sub("", s)
    dm = _DISTRICT_RE.search(s)
    district = dm.group(1) if dm else ""
    if district:
        s = s.replace(district, "")  # some records repeat "台北市士林區" twice
    m = _ROAD_NUM_RE.search(s)
    if not m:
        return district, ""
    road = re.sub(r"(\d)段", lambda x: x.group(1).translate(_SECTION_DIGITS) + "段", m.group(1))
    return district, f"{road}{m.group(2) or ''}{m.group(3) or ''}{m.group(4)}"


_NON_TAIPEI_CITIES = (
    "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "台中市", "彰化縣",
    "南投縣", "雲林縣", "嘉義市", "嘉義縣", "台南市", "高雄市", "屏東縣", "宜蘭縣",
    "花蓮縣", "台東縣", "澎湖縣", "金門縣", "連江縣",
)


def is_taipei_city(address: str) -> bool:
    s = str(address or "").replace("臺", "台")
    return "台北市" in s


def _could_be_taipei_city(address: str) -> bool:
    """Return True if address is Taipei City or a city-less street address (like OSM tags)."""
    s = str(address or "").replace("臺", "台")
    if "台北市" in s:
        return True
    return not any(city in s for city in _NON_TAIPEI_CITIES)


# ---- Taipei hygiene grading ----
class HygieneIndex:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_addr: dict[str, list[dict[str, str]]] = {}
        self._by_district_name: dict[tuple[str, str], list[dict[str, str]]] = {}
        self._loaded_at = 0.0
        self._next_try = 0.0
        self._loading = False
        self.count = 0

    def _path(self) -> Path:
        return config.LOCAL_CACHE_DIR / HYGIENE_FILE

    def load_rows(self, rows: list[dict[str, str]]) -> None:
        by_addr: dict[str, list[dict[str, str]]] = {}
        by_dn: dict[tuple[str, str], list[dict[str, str]]] = {}
        for r in rows:
            name = (r.get("業者名稱店名") or "").strip()
            grade = (r.get("評核結果") or "").strip()
            addr = (r.get("地址") or "").strip()
            if not name or grade not in ("優", "良"):
                continue
            entry = {"name": name, "grade": grade, "address": addr}
            district, road = address_key(addr)
            if road:
                by_addr.setdefault(road, []).append(entry)
            by_dn.setdefault((district, normalize_name(name)), []).append(entry)
        with self._lock:
            self._by_addr, self._by_district_name = by_addr, by_dn
            self.count = sum(len(v) for v in by_addr.values()) or len(rows)
            self._loaded_at = time.time()

    def _load_file(self) -> bool:
        path = self._path()
        if not path.exists():
            return False
        try:
            text = path.read_text(encoding="utf-8-sig")
            self.load_rows(list(csv.DictReader(io.StringIO(text))))
            return True
        except Exception:
            logger.warning("Could not read the hygiene list", exc_info=True)
            return False

    def _download(self) -> None:
        try:
            resp = pooled_get(requests, TAIPEI_HYGIENE_URL, timeout=(5, 30), headers={"User-Agent": "tw-transit-food-pwa/1.0"})
            resp.raise_for_status()
            text = resp.content.decode("utf-8-sig")
            rows = list(csv.DictReader(io.StringIO(text)))
            if len(rows) < 100 or "業者名稱店名" not in (rows[0] if rows else {}):
                raise ValueError(f"unexpected hygiene list ({len(rows)} rows)")
            self.load_rows(rows)
            try:  # a read-only disk (e.g. Cloud Run) just means re-downloading after a restart
                path = self._path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            except OSError as exc:
                logger.info("Could not save the hygiene list: %s", exc)
            logger.info("Taipei hygiene list refreshed: %d shops", len(rows))
        except Exception as exc:
            logger.warning("Taipei hygiene list download failed: %s", str(exc)[:160])
        finally:
            self._loading = False

    def ensure_loaded(self, background: bool = True) -> None:
        """Load from disk; refresh from data.taipei monthly (in the background by default)."""
        now = time.time()
        if not self._loaded_at:
            self._load_file()
        path = self._path()
        stale = not path.exists() or now - path.stat().st_mtime > HYGIENE_REFRESH_SECONDS
        if stale and not self._loading and now >= self._next_try and not _testing():
            self._loading = True
            self._next_try = now + HYGIENE_RETRY_SECONDS
            if background:
                threading.Thread(target=self._download, name="hygiene-download", daemon=True).start()
            else:
                self._download()

    def lookup(self, name: str, address: str) -> Optional[dict[str, str]]:
        if address and not _could_be_taipei_city(address):
            return None
        district, road = address_key(address)
        with self._lock:
            candidates = list(self._by_addr.get(road, [])) if road else []
            best, best_score = None, 0.0
            for e in candidates:
                score = name_similarity(name, e["name"])
                if score > best_score:
                    best, best_score = e, score
            if best is not None and best_score >= 0.34:
                return {"grade": best["grade"], "name": best["name"], "source": "臺北市衛生局"}
            # No address match: same district + same name, only when unambiguous
            same = self._by_district_name.get((district, normalize_name(name)), []) if district else []
            if len(same) == 1:
                return {"grade": same[0]["grade"], "name": same[0]["name"], "source": "臺北市衛生局"}
        return None


def _testing() -> bool:
    return os.getenv("TESTING") == "1"  # tests never download


hygiene_index = HygieneIndex()


# ---- OpenStreetMap ----
OSM_AMENITIES = ("restaurant", "cafe", "fast_food", "food_court", "ice_cream", "bar", "pub")
OSM_SHOPS = ("bakery", "pastry", "confectionery", "tea", "beverages")


def _osm_query(lat: float, lon: float, radius: int) -> str:
    around = f"(around:{radius},{lat},{lon})"
    return f"""
    [out:json][timeout:15];
    (
      node["amenity"~"^(restaurant|cafe|fast_food|food_court|ice_cream|bar|pub)$"]["name"]{around};
      way["amenity"~"^(restaurant|cafe|fast_food|food_court|ice_cream|bar|pub)$"]["name"]{around};
      node["shop"~"^(bakery|pastry|confectionery|tea|beverages)$"]["name"]{around};
    );
    out tags center 400;
    """


def osm_entries(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact the Overpass answer to what the cards use."""
    out = []
    for el in elements:
        tags = el.get("tags") or {}
        plat = el.get("lat") or (el.get("center") or {}).get("lat")
        plon = el.get("lon") or (el.get("center") or {}).get("lon")
        names = [tags.get(k) for k in ("name", "name:zh", "name:zh-Hant", "name:zh_pinyin", "brand", "brand:zh")]
        names = [n.strip() for n in names if n and n.strip()]
        if plat is None or plon is None or not names:
            continue
        cuisines = [c.strip() for c in str(tags.get("cuisine") or "").replace(",", ";").split(";") if c.strip()]
        if tags.get("diet:vegan") in ("yes", "only"):
            veg = "vegan"
        elif tags.get("diet:vegetarian") == "only":
            veg = "vegetarian_only"
        elif tags.get("diet:vegetarian") == "yes":
            veg = "vegetarian"
        else:
            veg = ""
        out.append(
            {
                "names": names[:4],
                "lat": float(plat),
                "lon": float(plon),
                "cuisine": cuisines[:3],
                "veg": veg,
                "website": (tags.get("website") or tags.get("contact:website") or "")[:200],
                "opening_hours": (tags.get("opening_hours") or "")[:120],
            }
        )
    return out


OSM_WAIT_SECONDS = 6.0  # answer with hygiene data quickly; a slow Overpass keeps going in the background
OSM_FAIL_COOLDOWN_SECONDS = 600
_osm_lock = threading.Lock()
_osm_inflight: dict[str, threading.Thread] = {}
_osm_failed_until: dict[str, float] = {}


def _osm_fetch(key: str, glat: float, glon: float, radius: int) -> None:
    from backend.services.food_service import _fetch_overpass_elements

    try:
        entries = osm_entries(_fetch_overpass_elements(_osm_query(glat, glon, radius + 150)))
        cache_store.set(key, {"entries": entries}, OSM_ENRICH_CACHE_SECONDS)
    except Exception as exc:
        logger.info("OSM enrichment unavailable: %s", str(exc)[:120])
        with _osm_lock:
            _osm_failed_until[key] = time.time() + OSM_FAIL_COOLDOWN_SECONDS
    finally:
        with _osm_lock:
            _osm_inflight.pop(key, None)


def osm_area(
    lat: float, lon: float, radius_m: float, wait: float = OSM_WAIT_SECONDS
) -> tuple[Optional[list[dict[str, Any]]], bool]:
    """(OSM food entries around a point or None, still loading?). Cached ~200 m grid, 7 days.

    Overpass can take 15–40 s when its servers are busy, so the lookup runs in a thread: we wait
    up to ``wait`` seconds, and a slower answer is cached for the next request. One lookup per
    area at a time; an area whose lookup failed is not retried for 10 minutes.
    """
    radius = int(min(2000, max(200, radius_m)) // 100 * 100 + 100)
    glat, glon = round(lat * 500) / 500, round(lon * 500) / 500
    # 本機 OSM 資料（tools/build_osm_food.py）優先，查得到就不碰 Overpass 與快取
    from backend.services.osm_local import osm_local_index

    local = osm_local_index.nearby(glat, glon, radius + 150, amenities=OSM_AMENITIES, shops=OSM_SHOPS)
    if local is not None:
        return osm_entries(local), False
    key = f"{OSM_ENRICH_CACHE_PREFIX}{glat}:{glon}:{radius}"
    cached = cache_store.get(key)
    if isinstance(cached, dict) and isinstance(cached.get("entries"), list):
        return cached["entries"], False
    with _osm_lock:
        if _osm_failed_until.get(key, 0) > time.time():
            return None, False
        thread = _osm_inflight.get(key)
        if thread is None:
            thread = threading.Thread(target=_osm_fetch, args=(key, glat, glon, radius), daemon=True)
            _osm_inflight[key] = thread
            thread.start()
    thread.join(wait)
    cached = cache_store.get(key)
    if isinstance(cached, dict) and isinstance(cached.get("entries"), list):
        return cached["entries"], False
    return None, thread.is_alive()


def match_osm(place: dict[str, Any], entries: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    best, best_score = None, 0.0
    for e in entries:
        d = haversine_m(place["lat"], place["lon"], e["lat"], e["lon"])
        if d > OSM_MATCH_METERS:
            continue
        sim = max(name_similarity(place.get("name", ""), n) for n in e["names"])
        need = 0.34 if d <= 25 else 0.5
        if sim >= need and sim - d / 1000 > best_score:
            best, best_score = e, sim - d / 1000
    return best


def osm_facts(entry: dict[str, Any]) -> dict[str, Any]:
    labels = [CUISINE_LABELS[c] for c in entry.get("cuisine") or [] if CUISINE_LABELS.get(c)]
    out: dict[str, Any] = {}
    if labels:
        out["cuisine"] = "・".join(dict.fromkeys(labels))
    veg = entry.get("veg")
    if veg:
        out["veg"] = {"vegan": "純素", "vegetarian_only": "全素食", "vegetarian": "有素食"}[veg]
    if entry.get("website", "").startswith(("http://", "https://")):
        out["website"] = entry["website"]
    if entry.get("opening_hours"):
        out["osm_hours"] = entry["opening_hours"]
    return out


# ---- Putting it together ----
def enrich_places(
    places: list[dict[str, Any]],
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    radius_m: float = 600.0,
    use_osm: bool = True,
    closed_lookup: Any = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """({key: extra facts} for places that have anything to add, OSM still loading?)."""
    hygiene_index.ensure_loaded()
    entries: Optional[list[dict[str, Any]]] = None
    pending = False
    if use_osm and lat is not None and lon is not None:
        entries, pending = osm_area(lat, lon, radius_m)
    out: dict[str, dict[str, Any]] = {}
    for p in places[:MAX_ENRICH_PLACES]:
        key = str(p.get("key") or p.get("place_id") or "")
        if not key:
            continue
        extra: dict[str, Any] = {}
        hyg = hygiene_index.lookup(p.get("name", ""), p.get("address", ""))
        if hyg:
            extra["hygiene"] = hyg
        if entries and p.get("lat") is not None and p.get("lon") is not None:
            hit = match_osm(p, entries)
            if hit:
                extra.update(osm_facts(hit))
        if closed_lookup is not None:
            flag = closed_lookup(p)
            if flag:
                extra["closure_flag"] = flag
        if extra:
            out[key] = extra
    return out, pending
