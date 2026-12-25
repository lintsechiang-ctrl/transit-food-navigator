"""Food discovery, Google Places existence/recent-review checks, and Gemini AI dish guide."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote_plus

import requests

import backend.config as config
from backend.config import GEMINI_API_KEY, GEMINI_MODEL, GOOGLE_PLACES_API_KEY, cache_store
from backend.geo import estimate_walk_minutes, haversine_m
from backend.http_client import pooled_get, pooled_post
from backend.places_budget import OFFLINE_MESSAGE, PlacesBudgetExceeded, gemini_budget, places_budget, places_sku_for
from backend.security import is_valid_place_id
from backend.services import search_service
from backend.services.enrich_service import osm_type_label
from backend.services.osm_local import osm_local_index
from backend.services.overture_local import overture_local_index
from backend.services.walking_service import attach_walking

logger = logging.getLogger(__name__)

FORCE_REFRESH_COOLDOWN_SECONDS = 600
# Ratings / price / weekly hours change slowly and "open now" is recomputed per request,
# so nearby results can be reused for a few hours to save Places quota.
# Check Google Maps Platform terms for how long Places content may be cached.
# Shop lists change slowly; open_now is recomputed from weekly hours on every read.
PLACES_NEARBY_CACHE_SECONDS = 24 * 3600
# Searches are made from the centre of a ~200 m grid cell (1/500 degree) with the radius
# widened by the cell's half diagonal, so anyone standing in that cell can reuse the result
# (distances are recomputed from where they really are). A wider cached search of the same
# cell is reused for a smaller radius when it still leaves enough shops.
GRID_PER_DEGREE = 500
GRID_SLACK_M = 150
REUSE_MIN_PLACES = 20
# Third Places track: the most popular shops of the inner ring, so the middle distances aren't
# empty between "20 nearest" (often one building) and "20 most popular" (mostly at the edge).
INNER_POP_RADIUS_M = 500.0
INNER_POP_MIN_WANTED_M = 650.0  # smaller ranges: the full-range popular track already covers it
OPEN_NOW_TRUST_SECONDS = 3 * 3600  # Google's own openNow (shops without weekly hours)

# "Scan more": a ring of sub-area searches around the centre (one Places call each).
TILE_COUNT = 6
TILE_RING_FRACTION = 0.55
TILE_RADIUS_FRACTION = 0.5
# Nearest-first per sub-area: the popular shops already come from the main search, and in
# busy districts "most popular" per sub-area is flooded by the same famous places.
TILE_RANK = "DISTANCE"

PLACES_NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_DETAIL_URL = "https://places.googleapis.com/v1/places/{place_id}"
# Primary Overpass endpoint first, then community mirrors. A mirror that just failed is
# skipped for OVERPASS_COOLDOWN_SECONDS so one dead server doesn't stall every search.
OVERPASS_URLS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    # Slow (~13s) but has been the most reliable when the others are overloaded, so it goes
    # before kumi (often 429 / timeouts) rather than after the time budget is used up.
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
OVERPASS_URL = OVERPASS_URLS[0]
OVERPASS_TIMEOUT = (4, 6)  # (connect, read) seconds per endpoint
OVERPASS_SLOW_TIMEOUTS: dict[str, tuple[int, int]] = {
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter": (5, 18),
}
OVERPASS_TOTAL_BUDGET_SECONDS = 14.0  # stop trying new mirrors after this
OVERPASS_COOLDOWN_SECONDS = 120.0
_overpass_down_until: dict[str, float] = {}
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

SEVEN_DAYS_SECONDS = 7 * 86400
OSM_CACHE_SECONDS = 600
OSM_PREVIEW_AMENITIES = ("restaurant", "cafe", "fast_food", "food_court", "ice_cream", "bakery")
# Last good OSM answer per area, shown (marked as older) when every Overpass server is down.
OSM_STALE_SECONDS = 7 * 86400

CATEGORY_TYPES: dict[str, list[str]] = {
    "all": [
        "restaurant",
        "food_court",
        "cafe",
        "coffee_shop",
        "bakery",
        "meal_takeaway",
        "breakfast_restaurant",
        "brunch_restaurant",
        "noodle_shop",
        "fast_food_restaurant",
        "dessert_shop",
        "ice_cream_shop",
        "tea_house",
    ],
    "noodles_local": [
        "noodle_shop",
        "ramen_restaurant",
        "taiwanese_restaurant",
        "chinese_restaurant",
        "breakfast_restaurant",
        "meal_takeaway",
        "restaurant",
    ],
    "cafe_brunch": ["cafe", "brunch_restaurant", "breakfast_restaurant", "coffee_shop", "bakery"],
    "hotpot_bbq": ["hot_pot_restaurant", "barbecue_restaurant", "japanese_restaurant", "korean_restaurant"],
    "snack_dessert": ["dessert_shop", "ice_cream_shop", "tea_house", "bakery", "fast_food_restaurant"],
}

# Google place types that count as "food". Text searches (a typed keyword, or the new-shop
# "新開幕" query) aren't type-restricted, so barbers / salons named "新開幕…" slip in
# unless results are filtered by their types.
FOOD_PLACE_TYPES = frozenset(
    {
        "food", "restaurant", "cafe", "coffee_shop", "bakery", "meal_takeaway", "meal_delivery",
        "bar", "pub", "wine_bar", "tea_house", "dessert_shop", "ice_cream_shop", "juice_shop",
        "sandwich_shop", "bagel_shop", "donut_shop", "confectionery", "chocolate_shop",
        "candy_store", "deli", "food_court", "cafeteria", "acai_shop", "cat_cafe", "dog_cafe",
        "breakfast_restaurant", "brunch_restaurant", "buffet_restaurant", "fast_food_restaurant",
    }
)


def is_food_place(place: dict[str, Any]) -> bool:
    """True if Google's types say this is somewhere to eat or drink (unknown types: keep)."""
    types = set(place.get("types") or [])
    if place.get("primaryType"):
        types.add(place["primaryType"])
    if not types:
        return True
    return any(t in FOOD_PLACE_TYPES or t.endswith("_restaurant") for t in types)


PRICE_LEVEL_MAP: dict[str, str] = {
    "PRICE_LEVEL_FREE": "免費",
    "PRICE_LEVEL_INEXPENSIVE": "$（平價約 NT$100–200）",
    "PRICE_LEVEL_MODERATE": "$$（中價約 NT$200–500）",
    "PRICE_LEVEL_EXPENSIVE": "$$$（偏高約 NT$500–1,000）",
    "PRICE_LEVEL_VERY_EXPENSIVE": "$$$$（高價 NT$1,000+）",
}


def _format_price_range(place: dict[str, Any]) -> str:
    pr = place.get("priceRange") or {}
    start = (pr.get("startPrice") or {}).get("units")
    end = (pr.get("endPrice") or {}).get("units")
    curr = (pr.get("startPrice") or pr.get("endPrice") or {}).get("currencyCode") or "TWD"
    prefix = "NT$" if curr == "TWD" else f"{curr} "
    if start and end:
        return f"{prefix}{start}–{end}"
    if start:
        return f"{prefix}{start} 起"
    if end:
        return f"{prefix}{end} 以內"
    lvl = place.get("priceLevel")
    return PRICE_LEVEL_MAP.get(lvl or "", "")


PRICE_LEVEL_NUM: dict[str, int] = {
    "PRICE_LEVEL_FREE": 0,
    "PRICE_LEVEL_INEXPENSIVE": 1,
    "PRICE_LEVEL_MODERATE": 2,
    "PRICE_LEVEL_EXPENSIVE": 3,
    "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}

FOOD_MODES = frozenset({"all", "cheap", "gathering", "late_night"})
TAIPEI_TZ = timezone(timedelta(hours=8))
NO_MATERIAL_MESSAGE = "沒有 Google 店家資料，也找不到網路食記可整理，這次先不做 AI 整理"


class NoAnalysisMaterial(RuntimeError):
    """Free mode found nothing to summarise; the AI would only be guessing."""


FOOD_ANALYSIS_CACHE_PREFIX = "food_analysis:v3:"  # v3: free mode summarises Google reviews only
MINUTES_PER_WEEK = 7 * 1440


def _price_numbers(place: dict[str, Any]) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Return (price_level 0-4, price_from TWD, price_to TWD) for client-side filtering."""
    level = PRICE_LEVEL_NUM.get(place.get("priceLevel") or "")
    pr = place.get("priceRange") or {}

    def _units(key: str) -> Optional[int]:
        raw = (pr.get(key) or {}).get("units")
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    return level, _units("startPrice"), _units("endPrice")


def _normalize_weekly_hours(opening_hours: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Convert Google regularOpeningHours.periods to minute-of-week spans (Sunday 00:00 = 0).

    Keeping weekly spans (instead of Google's openNow) lets the client compute
    "open now / closes at 22:00" itself, so a cached result never shows a stale status.
    """
    periods = (opening_hours or {}).get("periods") or []
    if not periods:
        return None
    spans: list[list[int]] = []
    for p in periods:
        o = p.get("open") or {}
        c = p.get("close")
        if "day" not in o:
            continue
        open_min = int(o["day"]) * 1440 + int(o.get("hour", 0)) * 60 + int(o.get("minute", 0))
        if not c:
            # Google encodes 24/7 as a single period opening Sunday 00:00 with no close
            return {"always_open": True, "spans": []}
        close_min = int(c.get("day", o["day"])) * 1440 + int(c.get("hour", 0)) * 60 + int(c.get("minute", 0))
        if close_min <= open_min:
            close_min += MINUTES_PER_WEEK  # wraps past Saturday night
        spans.append([open_min, close_min])
    if not spans:
        return None
    spans.sort()
    return {"always_open": False, "spans": spans}


def _merge_tracks(*tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge search tracks in order, one entry per place id; a shop found by a richer
    (Enterprise) track too keeps its position but gets the full fields."""
    merged: list[dict[str, Any]] = []
    by_id: dict[str, int] = {}
    for track in tracks:
        for p in track:
            pid = p.get("id")
            if not pid:
                merged.append(p)
                continue
            if pid not in by_id:
                by_id[pid] = len(merged)
                merged.append(p)
            elif merged[by_id[pid]].get("_basic") and not p.get("_basic"):
                merged[by_id[pid]] = p
    return merged


def _grid(value: float) -> float:
    """Snap a latitude / longitude to the ~200 m search grid."""
    return round(round(value * GRID_PER_DEGREE) / GRID_PER_DEGREE, 6)


def _taipei_minute_of_week(now: Optional[datetime] = None) -> int:
    dt = (now or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    google_day = (dt.weekday() + 1) % 7  # Python Monday=0 -> Google Sunday=0
    return google_day * 1440 + dt.hour * 60 + dt.minute


def _normalize_current_hours(current: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The next 7 days' dated hours (holidays included) as minute-of-week spans.

    Seven consecutive dates never share a weekday, so they map onto one week without
    clashing; ``valid_until`` (Unix seconds) is the end of the last date covered.
    """
    periods = (current or {}).get("periods") or []
    spans: list[list[int]] = []
    last_day: Optional[datetime] = None
    always = False

    def _dt(point: dict[str, Any]) -> Optional[datetime]:
        d = point.get("date") or {}
        try:
            return datetime(
                int(d["year"]), int(d["month"]), int(d["day"]),
                int(point.get("hour", 0)), int(point.get("minute", 0)), tzinfo=TAIPEI_TZ,
            )
        except (KeyError, TypeError, ValueError):
            return None

    for p in periods:
        opened = _dt(p.get("open") or {})
        if opened is None:
            return None  # no dates: can't tell which week this is
        day = opened.replace(hour=0, minute=0)
        last_day = day if last_day is None or day > last_day else last_day
        if not p.get("close"):
            always = True
            continue
        closed = _dt(p["close"])
        if closed is None or closed <= opened:
            continue
        start = ((opened.weekday() + 1) % 7) * 1440 + opened.hour * 60 + opened.minute
        spans.append([start, start + int((closed - opened).total_seconds() // 60)])
    if last_day is None:
        return None
    special = []
    for sd in (current or {}).get("specialDays") or []:
        d = (sd or {}).get("date") or {}
        if d.get("year") and d.get("month") and d.get("day"):
            special.append(f"{int(d['year']):04d}-{int(d['month']):02d}-{int(d['day']):02d}")
    return {
        "always_open": always,
        "spans": sorted(spans),
        "valid_until": int((last_day + timedelta(days=1)).timestamp()),
        "special_dates": special,
    }


def place_hours(place: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Weekly hours plus, when Google has them, the next 7 days' real (dated) hours."""
    hours = _normalize_weekly_hours(place.get("regularOpeningHours"))
    current = _normalize_current_hours(place.get("currentOpeningHours"))
    if current is None:
        return hours
    return {**(hours or {"always_open": False, "spans": []}), "current": current}


def effective_hours(hours: Optional[dict[str, Any]], now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The dated hours while they still cover today, else the weekly ones."""
    if not hours:
        return None
    cur = hours.get("current")
    if cur and (time.time() if now is None else now) < cur.get("valid_until", 0):
        return cur
    if not hours.get("always_open") and not hours.get("spans"):
        return None
    return hours


def is_open_at(hours: Optional[dict[str, Any]], minute_of_week: int, now: Optional[float] = None) -> Optional[bool]:
    """True/False if hours are known, None otherwise."""
    hours = effective_hours(hours, now)
    if not hours:
        return None
    if hours.get("always_open"):
        return True
    for start, end in hours.get("spans") or []:
        if start <= minute_of_week < end or start <= minute_of_week + MINUTES_PER_WEEK < end:
            return True
    return False


# ---- Closure detection from review text (no AI, no extra API cost) ----
# Phrases are deliberately specific: bare "倒了" / "關門" / "搬到" appear in ordinary
# reviews ("倒了醬油", "快關門前去", "搬到附近後常來") and would cause false alarms.
CLOSURE_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "closed",
        (
            "店倒了", "已經倒了", "竟然倒了", "居然倒了", "倒閉", "倒店",
            "收起來了", "收掉了", "收攤了", "結束營業", "已歇業", "歇業了", "停業了",
            "關門大吉", "已經關了", "已經沒開了", "沒有營業了", "頂讓", "店面出租", "招租",
            "不做了", "永久停業", "permanently closed", "closed down", "out of business",
        ),
    ),
    ("moved", ("搬家", "搬遷", "遷址", "新址", "已遷移")),
    ("temporary", ("暫停營業", "暫時休息", "整修中", "裝修中", "休息一段時間", "店休一陣子")),
)
CLOSURE_LEVEL_RANK = {"closed": 3, "moved": 2, "temporary": 1}
# "還沒倒閉" / "以為倒了結果還在" / "不是結束營業" should not count
NEGATION_TOKENS = ("沒", "不", "未", "以為", "別", "非")
# ...but these common phrases contain 沒/不 without negating what follows ("沒想到竟然倒了")
NON_NEGATING_PHRASES = ("沒想到", "不知道", "不過", "不久", "不幸", "沒多久", "不料")
REVIEW_CLOSURE_WINDOW_DAYS = 180
CLOSURE_FLAGS_CACHE_KEY = "closure_flags:v1"
CLOSURE_FLAG_TTL_SECONDS = 30 * 86400
CLOSURE_FLAGS_MAX = 1000
REVIEW_PROMPT_CHARS = 1500  # per review sent to the AI
DISH_NOTES_CACHE_KEY = "dish_notes:v1"
DISH_NOTES_MAX = 1000
# Shops Google has marked "permanently closed" (seen in any search or detail lookup), with name and
# position, so the OSM fallback / old favourites can be checked against them too.
CLOSED_PLACES_CACHE_KEY = "closed_places:v1"
CLOSED_PLACES_TTL_SECONDS = 365 * 86400
CLOSED_PLACES_MAX = 3000
CLOSED_MATCH_METERS = 60
# Review-count samples per shop (one per day at most, from fresh Google searches), so the
# list can show how many reviews a shop gained lately ("recently popular") for free.
REVIEW_HISTORY_KEY = "review_history:v1"
REVIEW_HISTORY_TTL_SECONDS = 90 * 86400
REVIEW_HISTORY_MAX = 3000
REVIEW_HISTORY_DAYS = 60
REVIEW_HISTORY_SAMPLES = 8
REVIEW_GROWTH_MIN_DAYS = 7


def _find_closure_phrase(text: str) -> Optional[tuple[str, str, int]]:
    """Return (level, phrase, index) for the strongest non-negated closure phrase in text."""
    lowered = text.lower()
    best: Optional[tuple[str, str, int]] = None
    for level, phrases in CLOSURE_PHRASES:
        for phrase in phrases:
            start = 0
            while True:
                idx = lowered.find(phrase.lower(), start)
                if idx == -1:
                    break
                start = idx + 1
                window = text[max(0, idx - 4) : idx]
                for benign in NON_NEGATING_PHRASES:
                    window = window.replace(benign, "")
                if any(tok in window for tok in NEGATION_TOKENS):
                    continue
                if best is None or CLOSURE_LEVEL_RANK[level] > CLOSURE_LEVEL_RANK[best[0]]:
                    best = (level, phrase, idx)
                break
    return best


def scan_reviews_for_closure(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """Scan recent review text (newest first) for signs the shop closed, moved, or paused.

    If a newer review with no such phrase exists after the flagged one, the flag is
    treated as superseded (the shop likely reopened or the remark was a one-off).
    """
    recent = [
        r for r in reviews
        if r.get("text") and (r.get("days_ago") is None or r["days_ago"] <= REVIEW_CLOSURE_WINDOW_DAYS)
    ]
    recent.sort(key=lambda r: r.get("publish_time") or "", reverse=True)

    evidence: list[dict[str, Any]] = []
    newer_clean = 0
    first_flag_seen = False
    superseded = False
    for r in recent:
        hit = _find_closure_phrase(r["text"])
        if hit is None:
            if not first_flag_seen:
                newer_clean += 1
            continue
        level, phrase, idx = hit
        if not first_flag_seen:
            first_flag_seen = True
            superseded = newer_clean > 0
        text = r["text"]
        snippet = text[max(0, idx - 18) : idx + len(phrase) + 18].replace("\n", " ").strip()
        evidence.append(
            {
                "level": level,
                "keyword": phrase,
                "snippet": snippet,
                "days_ago": r.get("days_ago"),
                "rating": r.get("rating"),
            }
        )

    if not evidence or superseded:
        level = "none"
    else:
        level = max((e["level"] for e in evidence), key=lambda lv: CLOSURE_LEVEL_RANK[lv])
    return {
        "level": level,
        "evidence": evidence[:3],
        "checked_reviews": len(recent),
        "superseded": bool(evidence) and superseded,
    }


def _maps_search_url(name: str, address: str = "", lat: Optional[float] = None, lon: Optional[float] = None) -> str:
    q = f"{name} {address}".strip()
    if q:
        return f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}"
    if lat is not None and lon is not None:
        return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
    return "https://www.google.com/maps"


def _parse_iso_days_ago(iso_str: str) -> Optional[int]:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
        return max(0, int(delta.total_seconds() // 86400))
    except Exception:
        return None


def _clean_complaints(raw: Any) -> list[dict[str, Any]]:
    """Keep at most 3 well-formed {issue, period, still_recent, note} items from the AI."""
    out: list[dict[str, Any]] = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        issue = str(c.get("issue") or "").strip()
        if not issue:
            continue
        still = c.get("still_recent")
        out.append(
            {
                "issue": issue[:60],
                "period": str(c.get("period") or "時間不明").strip()[:30],
                "still_recent": still if isinstance(still, bool) else None,
                "note": str(c.get("note") or "").strip()[:80],
            }
        )
        if len(out) == 3:
            break
    return out


def _clean_dishes(raw: Any, materials: Optional[dict[str, str]] = None) -> list[dict[str, Any]]:
    """Well-formed dishes, best supported first, with how many reviews / articles back each one.

    `materials` maps the ids given to the AI ("R1" = review, "A1" = article) to their text. A cited
    source only counts when it exists and, if it is written in Chinese, shares wording with the dish
    name. Without usable citations no counts are set, so nothing is claimed.
    """
    dishes = [
        {**d, "name": str(d["name"]).strip()[:60]}
        for d in (raw if isinstance(raw, list) else [])
        if isinstance(d, dict) and str(d.get("name") or "").strip()
    ]
    cited: list[set[str]] = []
    for d in dishes:
        name = re.sub(r"[^\u4e00-\u9fff]+", " ", d["name"])
        chunks = {w[i : i + 2] for w in name.split() for i in range(len(w) - 1)}
        ids = d.pop("evidence", None)
        found: set[str] = set()
        for ref in ids if isinstance(ids, list) else []:
            key = str(ref).strip().strip("[]").upper()
            text = (materials or {}).get(key)
            if text is None:
                continue
            chinese = re.search(r"[\u4e00-\u9fff]{2}", text) and not re.search(r"[\u3040-\u30ff]", text)
            if chunks and chinese and not any(c in text for c in chunks):
                continue
            found.add(key)
        cited.append(found)
    if not any(cited):
        return dishes
    for d, found in zip(dishes, cited):
        d["review_mentions"] = sum(k.startswith("R") for k in found)
        d["article_mentions"] = sum(k.startswith("A") for k in found)
    return sorted(dishes, key=lambda d: -(d["review_mentions"] + d["article_mentions"]))


def _extract_json_block(text: str) -> Optional[dict[str, Any]]:
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    raw = fenced.group(1) if fenced else text
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _fetch_overpass_elements(query: str) -> list[dict[str, Any]]:
    """Run an Overpass query, falling back across mirrors. Raises RuntimeError if all fail.

    GET, not POST: some mirrors (overpass.kumi.systems) answer POST with an HTML error
    page, and food queries are short enough for a URL.
    """
    started = time.monotonic()
    now = time.time()
    # Endpoints in cooldown go last rather than being dropped, so a full outage still retries.
    ordered = sorted(OVERPASS_URLS, key=lambda u: _overpass_down_until.get(u, 0.0) > now)
    last_error = "no endpoint tried"
    for url in ordered:
        elapsed = time.monotonic() - started
        remaining = OVERPASS_TOTAL_BUDGET_SECONDS - elapsed
        if remaining <= 0.2:
            break
        raw_to = OVERPASS_SLOW_TIMEOUTS.get(url, OVERPASS_TIMEOUT)
        if isinstance(raw_to, tuple):
            req_timeout: Any = (float(raw_to[0]), min(float(raw_to[1]), max(1.5, remaining)))
        else:
            req_timeout = min(float(raw_to), max(1.5, remaining))
        try:
            resp = pooled_get(
                requests,
                url,
                params={"data": query},
                headers={
                    "User-Agent": "tw-transit-food-pwa/1.0 (personal-taiwan-transit-tool)",
                    "Accept": "application/json",
                },
                timeout=req_timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            elements = payload.get("elements", [])
            remark = str(payload.get("remark") or "")
            if not elements and "runtime error" in remark.lower():
                raise RuntimeError(f"Overpass runtime error: {remark[:120]}")
            _overpass_down_until.pop(url, None)
            return elements if isinstance(elements, list) else []
        except Exception as exc:
            _overpass_down_until[url] = time.time() + OVERPASS_COOLDOWN_SECONDS
            last_error = f"{type(exc).__name__} from {url}"
            logger.warning("Overpass endpoint failed: %s", last_error)
    raise RuntimeError(f"All Overpass endpoints failed (last: {last_error})")


class PlaceNoteStore:
    """Small per-place_id notes kept in ONE cache entry, so a list search costs one read.

    Used for things learned when a single shop is analysed (closure warnings,
    must-order dishes) that should then show up on every later list result.
    """

    def __init__(self, cache_key: str, ttl_seconds: int, max_items: int) -> None:
        self.cache_key = cache_key
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        raw = cache_store.get(self.cache_key)
        if not isinstance(raw, dict):
            return {}
        cutoff = time.time() - self.ttl_seconds
        return {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("at", 0) > cutoff}

    def record(self, place_id: str, note: Optional[dict[str, Any]]) -> None:
        """Store (or clear, when note is None) the note for one place."""
        with self._lock:
            notes = self.load()
            if note is None:
                if place_id not in notes:
                    return
                notes.pop(place_id, None)
            else:
                notes[place_id] = {**note, "at": int(time.time())}
                if len(notes) > self.max_items:
                    newest = sorted(notes.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)
                    notes = dict(newest[: self.max_items])
            cache_store.set(self.cache_key, notes, self.ttl_seconds)

    def record_many(self, new_notes: dict[str, dict[str, Any]]) -> None:
        """Add several notes in one write; skips the write when all are already known."""
        if not new_notes:
            return
        with self._lock:
            notes = self.load()
            fresh = {k: v for k, v in new_notes.items() if k not in notes}
            if not fresh:
                return
            now = int(time.time())
            for k, v in fresh.items():
                notes[k] = {**v, "at": now}
            if len(notes) > self.max_items:
                newest = sorted(notes.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)
                notes = dict(newest[: self.max_items])
            cache_store.set(self.cache_key, notes, self.ttl_seconds)

    def forget_many(self, keys: list[str]) -> None:
        """Drop several notes in one write; no write when none of them is stored."""
        with self._lock:
            notes = self.load()
            gone = [k for k in keys if k in notes]
            if not gone:
                return
            for k in gone:
                notes.pop(k, None)
            cache_store.set(self.cache_key, notes, self.ttl_seconds)

    def attach(self, places: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
        notes = self.load()
        if not notes:
            return places
        return [{**p, field: notes[p["place_id"]]} if p.get("place_id") in notes else p for p in places]


_TWD_RANGE_RE = re.compile(r"(\d[\d,]*)\s*(?:[–\-~～至到]\s*(?:NT\$|\$)?\s*(\d[\d,]*))?")


def _parse_twd_range(text: str) -> tuple[Optional[int], Optional[int]]:
    """Pull the first 'NT$150–300' style range out of free text. ('約百元內' -> (None, None))."""
    for m in _TWD_RANGE_RE.finditer(text or ""):
        lo = int(m.group(1).replace(",", ""))
        hi = int(m.group(2).replace(",", "")) if m.group(2) else lo
        # Skip small numbers like "2–3 人" or "第1名"; a meal in TWD is at least ~30
        if lo < 30 or hi < lo or hi > 20000:
            continue
        return lo, hi
    return None, None


def dish_note_from_analysis(ai_analysis: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Compact list-card summary of an AI analysis: top dishes + per-person price."""
    if not ai_analysis:
        return None
    dishes = []
    for d in ai_analysis.get("recommended_dishes") or []:
        name = str((d or {}).get("name") or "").strip()
        # List cards only show dishes confirmed recently; possibly-discontinued ones stay
        # visible (with a warning) in the full analysis, not as a "must order"
        mentions = None
        if isinstance((d or {}).get("review_mentions"), int):
            mentions = d["review_mentions"] + (d.get("article_mentions") or 0)
        if name and d.get("possibly_discontinued") is not True and mentions != 0:
            dish = {"name": name[:20], "price_hint": str(d.get("price_hint") or "").strip()[:20]}
            if mentions:
                dish["mentions"] = mentions
            dishes.append(dish)
        if len(dishes) == 3:
            break
    price_text = str(ai_analysis.get("price_range_twd") or "").strip()
    price_from, price_to = _parse_twd_range(price_text)
    # The most common low-rating reason that people still mention recently (old ones may be fixed)
    complaint = next(
        (
            str(c.get("issue") or "").strip()[:24]
            for c in ai_analysis.get("complaints") or []
            if isinstance(c, dict) and c.get("still_recent") is True and str(c.get("issue") or "").strip()
        ),
        "",
    )
    if not dishes and price_from is None and not complaint:
        return None
    return {
        "dishes": dishes,
        "complaint": complaint,
        "price_text": price_text[:40],
        "price_from": price_from,
        "price_to": price_to,
    }


class FoodService:
    """Nearby food discovery, existence checks, and AI blog/review synthesis."""

    def __init__(self) -> None:
        self._closure_store = PlaceNoteStore(CLOSURE_FLAGS_CACHE_KEY, CLOSURE_FLAG_TTL_SECONDS, CLOSURE_FLAGS_MAX)
        self._dish_store = PlaceNoteStore(DISH_NOTES_CACHE_KEY, SEVEN_DAYS_SECONDS, DISH_NOTES_MAX)
        self._closed_store = PlaceNoteStore(CLOSED_PLACES_CACHE_KEY, CLOSED_PLACES_TTL_SECONDS, CLOSED_PLACES_MAX)
        self._review_store = PlaceNoteStore(REVIEW_HISTORY_KEY, REVIEW_HISTORY_TTL_SECONDS, REVIEW_HISTORY_MAX)
        self._sf_guard = threading.Lock()
        self._sf_locks: dict[str, threading.Lock] = {}

    def _inflight_lock(self, key: str) -> threading.Lock:
        with self._sf_guard:
            if len(self._sf_locks) > 512:
                idle = [k for k, lk in self._sf_locks.items() if k != key and not lk.locked()]
                for k in idle[: len(idle) // 2 or len(idle)]:
                    self._sf_locks.pop(k, None)
            return self._sf_locks.setdefault(key, threading.Lock())

    # ---- Review-count history ("recently popular") ----
    def _record_review_counts(self, places_raw: list[dict[str, Any]], now: Optional[float] = None) -> None:
        counts = {
            p["id"]: int(p["userRatingCount"])
            for p in places_raw or []
            if p.get("id") and isinstance(p.get("userRatingCount"), (int, float))
        }
        if not counts:
            return
        now = time.time() if now is None else now
        today = int((now + 8 * 3600) // 86400)
        store = self._review_store
        try:
            with store._lock:
                notes = store.load()
                changed = False
                for pid, count in counts.items():
                    samples = [s for s in (notes.get(pid) or {}).get("h") or [] if today - s[0] <= REVIEW_HISTORY_DAYS]
                    if samples and samples[-1][0] == today:
                        continue  # one sample a day is plenty
                    samples.append([today, count])
                    if len(samples) > REVIEW_HISTORY_SAMPLES:
                        samples = [samples[0]] + samples[-(REVIEW_HISTORY_SAMPLES - 1):]  # keep the oldest
                    notes[pid] = {"h": samples, "at": int(now)}
                    changed = True
                if not changed:
                    return
                if len(notes) > REVIEW_HISTORY_MAX:
                    newest = sorted(notes.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)
                    notes = dict(newest[:REVIEW_HISTORY_MAX])
                cache_store.set(REVIEW_HISTORY_KEY, notes, REVIEW_HISTORY_TTL_SECONDS)
        except Exception:
            logger.warning("Could not store review counts", exc_info=True)

    @staticmethod
    def review_growth(samples: list[list[int]], current: Optional[int], now: Optional[float] = None) -> Optional[dict[str, int]]:
        """{per_30d, days} from the oldest sample at least a week old, or None."""
        today = int(((time.time() if now is None else now) + 8 * 3600) // 86400)
        old = [s for s in samples or [] if today - s[0] >= REVIEW_GROWTH_MIN_DAYS]
        if not old:
            return None
        day0, count0 = old[0]
        latest = current if isinstance(current, (int, float)) else (samples[-1][1] if samples else None)
        if latest is None:
            return None
        days = today - day0
        return {"per_30d": max(0, round((int(latest) - count0) * 30 / days)), "days": days}

    def _with_review_growth(self, places: list[dict[str, Any]]) -> list[dict[str, Any]]:
        notes = self._review_store.load()
        if not notes:
            return places
        out = []
        for p in places:
            hist = notes.get(p.get("place_id") or "")
            growth = self.review_growth(hist.get("h") or [], p.get("review_count")) if hist else None
            out.append({**p, "review_growth": growth} if growth else p)
        return out

    # ---- Registry of shops Google marks permanently closed ----
    def note_business_status(self, places_raw: list[dict[str, Any]]) -> None:
        """Record shops Google marks permanently closed; forget ones it shows open again."""
        self._remember_closed(places_raw)
        reopened = [
            p["id"]
            for p in places_raw or []
            if p.get("id") and (p.get("businessStatus") or "OPERATIONAL") != "CLOSED_PERMANENTLY"
        ]
        if reopened:
            try:
                self._closed_store.forget_many(reopened)
            except Exception:
                logger.warning("Could not update closed shops", exc_info=True)

    def _remember_closed(self, places_raw: list[dict[str, Any]]) -> None:
        found: dict[str, dict[str, Any]] = {}
        for p in places_raw or []:
            if (p.get("businessStatus") or "") != "CLOSED_PERMANENTLY" or not p.get("id"):
                continue
            loc = p.get("location") or {}
            if loc.get("latitude") is None or loc.get("longitude") is None:
                continue
            found[p["id"]] = {
                "name": ((p.get("displayName") or {}).get("text") or "")[:60],
                "lat": round(float(loc["latitude"]), 6),
                "lon": round(float(loc["longitude"]), 6),
            }
        if found:
            try:
                self._closed_store.record_many(found)
            except Exception:
                logger.warning("Could not store closed shops", exc_info=True)

    def closed_lookup(self) -> Any:
        """A function place -> closed record (or None), loading the registry once."""
        from backend.services.enrich_service import name_similarity

        notes = self._closed_store.load()

        def lookup(place: dict[str, Any]) -> Optional[dict[str, Any]]:
            if not notes:
                return None
            pid = place.get("place_id")
            if pid:
                # A Google shop with its own id is only 'closed' if Google said so for THAT id:
                # a reopened shop or a nearby branch of the same chain has a different id.
                return notes.get(pid)
            name, plat, plon = place.get("name") or "", place.get("lat"), place.get("lon")
            if not name or plat is None or plon is None:
                return None
            for rec in notes.values():
                if abs(rec["lat"] - plat) > 0.001 or abs(rec["lon"] - plon) > 0.001:
                    continue
                if haversine_m(plat, plon, rec["lat"], rec["lon"]) <= CLOSED_MATCH_METERS and name_similarity(
                    name, rec.get("name") or ""
                ) >= 0.5:
                    return rec
            return None

        return lookup

    def enrich(
        self, places: list[dict[str, Any]], lat: Optional[float], lon: Optional[float], radius_m: float = 600.0
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Free extra facts per shop (hygiene grade, OSM cuisine / vegetarian / hours) plus closure marks."""
        from backend.services.enrich_service import enrich_places

        closed = self.closed_lookup()
        flags = self._closure_store.load()

        def closure(place: dict[str, Any]) -> Optional[dict[str, Any]]:
            if closed(place):
                return {"level": "closed", "source": "google", "keyword": "", "snippet": "", "days_ago": None}
            note = flags.get(place.get("place_id") or "")
            return {k: v for k, v in note.items() if k != "at"} if note else None

        return enrich_places(places, lat, lon, radius_m, use_osm=lat is not None and lon is not None, closed_lookup=closure)

    def _drop_known_closed(self, result: dict[str, Any]) -> dict[str, Any]:
        """OSM has no business status: hide shops Google has told us are permanently closed."""
        places = result.get("places") or []
        if not places:
            return result
        lookup = self.closed_lookup()
        kept = [p for p in places if lookup(p) is None]
        if len(kept) == len(places):
            return result
        return {**result, "places": kept, "hidden_closed": len(places) - len(kept)}

    # ---- Per-place notes learned from single-shop analysis, shown on later lists ----
    def _record_closure_flag(self, place_id: str, flag: Optional[dict[str, Any]]) -> None:
        self._closure_store.record(place_id, flag)

    def _record_dish_note(self, place_id: str, ai_analysis: Optional[dict[str, Any]]) -> None:
        note = dish_note_from_analysis(ai_analysis)
        if note is not None:  # a failed/empty analysis shouldn't erase an earlier good note
            self._dish_store.record(place_id, note)

    def _with_closure_flags(self, result: dict[str, Any]) -> dict[str, Any]:
        return {**result, "places": self._closure_store.attach(result.get("places") or [], "closure_flag")}

    def _with_place_notes(self, result: dict[str, Any]) -> dict[str, Any]:
        places = self._closure_store.attach(result.get("places") or [], "closure_flag")
        places = self._dish_store.attach(places, "dish_note")
        places = self._with_review_growth(places)
        return {**result, "places": places}

    @staticmethod
    def _closure_flag_from_analysis(
        existence_signal: dict[str, Any], ai_analysis: Optional[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        if existence_signal.get("business_status") == "CLOSED_PERMANENTLY":
            return {"level": "closed", "source": "google", "keyword": "", "snippet": "", "days_ago": None}
        closure = existence_signal.get("review_closure") or {}
        if closure.get("level") in ("closed", "moved", "temporary"):
            ev = (closure.get("evidence") or [{}])[0]
            return {
                "level": closure["level"],
                "source": "reviews",
                "keyword": ev.get("keyword", ""),
                "snippet": ev.get("snippet", ""),
                "days_ago": ev.get("days_ago"),
            }
        if (
            ai_analysis
            and ai_analysis.get("existence_verdict") == "closed_risk"
            and existence_signal.get("business_status") in (None, "OPERATIONAL")
        ):
            return {
                "level": "closed",
                "source": "ai",
                "keyword": "",
                "snippet": str(ai_analysis.get("existence_summary") or "")[:80],
                "days_ago": None,
            }
        return None

    def search_nearby_food(
        self,
        lat: float,
        lon: float,
        radius_m: float = 500.0,
        category: str = "all",
        keyword: str = "",
        mode: str = "all",
        more: bool = False,
        osm_extra: bool = False,
    ) -> dict[str, Any]:
        """Nearby places with real walking distance/time where the free router answers.

        ``more`` (user pressed "scan more") adds a ring of sub-area searches, because one
        Places call returns at most 20 shops and busy districts have hundreds.
        ``osm_extra`` merges free OpenStreetMap alley/food-court shops (0 Google quota).
        """
        result = self._search_nearby_places(lat, lon, radius_m, category, keyword, mode, more, osm_extra=osm_extra)
        places = result.get("places") or []
        if places:
            try:
                places = attach_walking(places, lat, lon)
            except Exception:
                logger.warning("Walking-route enrichment failed; keeping estimates", exc_info=True)
        routed = sum(1 for p in places if p.get("walk_source") == "route")
        return {**result, "places": places, "walking_routed": routed}

    def _search_nearby_places(
        self,
        lat: float,
        lon: float,
        radius_m: float = 500.0,
        category: str = "all",
        keyword: str = "",
        mode: str = "all",
        more: bool = False,
        osm_extra: bool = False,
    ) -> dict[str, Any]:
        radius_m = max(150.0, min(float(radius_m), 2000.0))
        kw = (keyword or "").strip()
        mode = mode if mode in FOOD_MODES else "all"
        category = category if category in CATEGORY_TYPES else "all"

        if GOOGLE_PLACES_API_KEY:
            try:
                result = self._search_google_places(lat, lon, radius_m, category, kw, mode)
                if more and not kw:
                    result = self._expand_with_tiles(result, lat, lon, radius_m, category, mode)
                if osm_extra:
                    result = self._supplement_with_osm(result, lat, lon, radius_m, kw)
                return self._with_place_notes(self._with_open_now(result))
            except PlacesBudgetExceeded as exc:
                basic = self._search_google_basic(lat, lon, radius_m, category, kw, mode, exc)
                if basic is not None:
                    return {**basic, **self._budget_note(exc)}
                osm_res = self._drop_known_closed(self._search_osm_preview(lat, lon, radius_m, kw))
                osm_res["places_error"] = f"{exc}，暫時改用 OpenStreetMap 免費資料"
                osm_res["budget_exhausted"] = True
                osm_res["budget_sku"] = exc.sku
                osm_res.update(self._budget_note(exc))
                return osm_res
            except Exception:
                logger.exception("Google Places nearby search failed")
                osm_res = self._drop_known_closed(self._search_osm_preview(lat, lon, radius_m, kw))
                osm_res["places_error"] = "Google Places 搜尋暫時異常，已切換為 OpenStreetMap 預覽"
                return osm_res

        return self._drop_known_closed(self._search_osm_preview(lat, lon, radius_m, kw))

    @staticmethod
    def _budget_note(exc: PlacesBudgetExceeded) -> dict[str, Any]:
        """Why Google's rated search was skipped; ``budget_unknown`` = not used up, just can't check now."""
        return {"budget_note": str(exc), "budget_unknown": str(exc) == OFFLINE_MESSAGE}

    def _search_google_basic(
        self, lat: float, lon: float, radius_m: float, category: str, kw: str, mode: str, exc: PlacesBudgetExceeded
    ) -> Optional[dict[str, Any]]:
        """Google again, with basic fields only, when the rated search is out of free calls.

        The Pro SKU has its own, much larger free allowance. It has no ratings or hours, but Google
        leaves out permanently closed shops, which free maps keep for years. None = use OSM.
        """
        if (exc.sku or "").endswith("_pro"):
            return None
        try:
            res = self._search_google_places(lat, lon, radius_m, category, kw, mode, force_pro=True)
        except PlacesBudgetExceeded:
            return None
        except Exception:
            logger.warning("Basic Google Places search failed", exc_info=True)
            return None
        res = {**res, "basic_fallback": True, "budget_sku": exc.sku}
        return self._with_place_notes(self._with_open_now(res))

    def _supplement_with_osm(
        self, base: dict[str, Any], lat: float, lon: float, radius_m: float, keyword: str
    ) -> dict[str, Any]:
        """Merge free OpenStreetMap alley/food-court shops missing from Google's 20-per-call cap."""
        from backend.services.enrich_service import name_similarity

        try:
            osm_res = self._drop_known_closed(
                self._search_osm_preview(lat, lon, radius_m, keyword, max_results=60)
            )
            # Extras sit next to Google's verified shops, so leave out the ones that look closed
            osm_places = [p for p in osm_res.get("places") or [] if not p.get("maybe_closed")]
        except Exception:
            logger.warning("OSM alley supplement failed; keeping Google results", exc_info=True)
            return {**base, "osm_supplemented": {"added": 0, "error": True}}

        existing = list(base.get("places") or [])
        added: list[dict[str, Any]] = []
        for cand in osm_places:
            cname = (cand.get("name") or "").strip()
            clat, clon = cand.get("lat"), cand.get("lon")
            if not cname or clat is None or clon is None:
                continue
            dup = False
            for ex in existing:
                if abs(ex["lat"] - clat) > 0.001 or abs(ex["lon"] - clon) > 0.001:
                    continue
                if haversine_m(clat, clon, ex["lat"], ex["lon"]) <= 55.0 and name_similarity(cname, ex.get("name") or "") >= 0.45:
                    dup = True
                    break
            if not dup:
                added.append({**cand, "osm_supplement": True})
        if not added:
            return {**base, "osm_supplemented": {"added": 0, "error": False}}
        merged = existing + added[:50]
        return {**base, "places": merged, "osm_supplemented": {"added": len(added[:50]), "error": False}}

    @staticmethod
    def _stamp_fetched(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = int(time.time())
        return [{**p, "fetched_at": now} for p in items]

    @staticmethod
    def _with_open_now(result: dict[str, Any]) -> dict[str, Any]:
        """Recompute open_now from cached weekly hours so cached lists stay accurate."""
        mow = _taipei_minute_of_week()
        now = time.time()
        places = []
        for p in result.get("places") or []:
            computed = is_open_at(p.get("hours"), mow)
            if computed is None:
                # No weekly hours: Google's openNow is only a snapshot, so drop it once old
                fetched = p.get("fetched_at") or now
                computed = p.get("open_now") if now - fetched < OPEN_NOW_TRUST_SECONDS else None
            places.append({**p, "open_now": computed})
        return {**result, "places": places}

    @staticmethod
    def _places_request_setup(mode: str, force_pro: bool = False) -> tuple[str, dict[str, str]]:
        """(cache tier, request headers) for a nearby/text search in this mode.

        force_pro: basic fields only (Pro SKU, 5x the free calls of Enterprise), used for the
        "closest shops" track; rating / hours / price then come from the other tracks or OSM.
        """
        pro_only = config.PLACES_PRO_ONLY_NEARBY or force_pro
        # Group-friendly / reservable flags cost a higher Places tier, so only the
        # gathering mode asks for them.
        want_group_fields = mode == "gathering" and not pro_only
        tier = "pro" if pro_only else ("group" if want_group_fields else "full")
        fields = [
            "places.id",
            "places.displayName",
            "places.formattedAddress",
            "places.location",
            "places.businessStatus",
            "places.primaryTypeDisplayName",
            "places.primaryType",
            "places.types",
            "places.googleMapsUri",
        ]
        if not pro_only:
            fields.extend(
                [
                    "places.rating",
                    "places.userRatingCount",
                    # Same Enterprise SKU as openNow alone: the next 7 days' real hours,
                    # including holidays / Lunar New Year (specialDays)
                    "places.currentOpeningHours",
                    "places.regularOpeningHours.periods",
                    "places.priceLevel",
                    "places.priceRange",
                ]
            )
        if want_group_fields:
            fields.extend(["places.goodForGroups", "places.reservable"])
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
            "X-Goog-FieldMask": ",".join(fields),
        }
        return tier, headers

    @staticmethod
    def _localize(
        result: dict[str, Any], lat: float, lon: float, radius_m: Optional[float]
    ) -> dict[str, Any]:
        """Distances from the user's real position; drop shops outside radius_m (None = keep all)."""
        places = []
        for p in result.get("places") or []:
            dist_m = round(haversine_m(lat, lon, p["lat"], p["lon"]))
            if radius_m is not None and dist_m > radius_m:
                continue
            places.append({**p, "distance_m": dist_m, "walk_min": estimate_walk_minutes(dist_m)})
        places.sort(key=lambda x: (x["business_status"] != "OPERATIONAL", x["distance_m"]))
        return {**result, "places": places}

    def _search_google_places(
        self, lat: float, lon: float, radius_m: float, category: str, keyword: str, mode: str = "all",
        force_pro: bool = False,
    ) -> dict[str, Any]:
        tier, headers = self._places_request_setup(mode, force_pro=force_pro)
        user_lat, user_lon, wanted_r = lat, lon, radius_m
        lat, lon = _grid(lat), _grid(lon)
        radius_m = float(math.ceil((wanted_r + GRID_SLACK_M) / 50.0) * 50)
        keep_r = None if keyword else wanted_r  # text search results may be anywhere nearby
        base_key = (
            f"places_nearby:v9:{tier}:"  # v9: distance track on Pro fields (v8: inner-ring popularity track)
            f"{lat}:{lon}:{'-' if keyword else category}:{keyword.lower()}"
        )
        cache_key = f"{base_key}:{int(radius_m)}"
        radii_key = f"{base_key}:radii"
        cached = cache_store.get(cache_key)
        if isinstance(cached, dict):
            return {**self._localize(cached, user_lat, user_lon, keep_r), "cached": True}
        known = cache_store.get(radii_key)
        for r in sorted(r for r in (known if isinstance(known, list) else []) if r > radius_m):
            wider = cache_store.get(f"{base_key}:{int(r)}")
            if not isinstance(wider, dict):
                continue
            local = self._localize(wider, user_lat, user_lon, keep_r)
            if keyword or len(local["places"]) >= REUSE_MIN_PLACES:
                return {**local, "cached": True}

        with self._inflight_lock(cache_key):
            cached = cache_store.get(cache_key)
            if isinstance(cached, dict):
                return {**self._localize(cached, user_lat, user_lon, keep_r), "cached": True}
            sku = places_sku_for("text" if keyword else "nearby", tier)
            places_budget.require(1, sku=sku)  # cache miss: reserve at least one Places call
            if keyword:
                body: dict[str, Any] = {
                    "textQuery": keyword,
                    "languageCode": "zh-TW",
                    "maxResultCount": 20,
                    "locationBias": {
                        "circle": {
                            "center": {"latitude": lat, "longitude": lon},
                            "radius": radius_m,
                        }
                    },
                }
                resp = pooled_post(requests, PLACES_TEXT_URL, headers=headers, json=body, timeout=12)
                resp.raise_for_status()
                places_raw = resp.json().get("places", [])
            else:
                included = CATEGORY_TYPES.get(category, CATEGORY_TYPES["all"])
                circle = {
                    "center": {"latitude": lat, "longitude": lon},
                    "radius": radius_m,
                }
                pop_body = {
                    "includedTypes": included,
                    "maxResultCount": 20,
                    "rankPreference": "POPULARITY",
                    "languageCode": "zh-TW",
                    "locationRestriction": {"circle": circle},
                }
                # Up to three tracks (Google returns at most 20 per call): the 20 closest shops around
                # the user's real position, the 20 most popular of the inner ~500 m, and the 20 most
                # popular of the whole range. Each extra track runs only while the budget allows it.
                # The closest-shops track only needs basic fields: Pro SKU unless everything is Pro already
                dist_tier, dist_headers = (tier, headers) if tier == "pro" else self._places_request_setup(mode, force_pro=True)
                dist_sku = places_sku_for("nearby", dist_tier)
                run_dist = places_budget.try_consume(1, sku=dist_sku)
                run_inner = (
                    run_dist
                    and wanted_r >= INNER_POP_MIN_WANTED_M
                    and places_budget.try_consume(1, sku=sku)
                )
                if run_dist:
                    dist_circle = {
                        "center": {"latitude": user_lat, "longitude": user_lon},
                        "radius": float(max(150.0, min(wanted_r, 2000.0))),
                    }
                    dist_body = {
                        **pop_body,
                        "rankPreference": "DISTANCE",
                        "locationRestriction": {"circle": dist_circle},
                    }

                    inner_body = {
                        **pop_body,
                        "locationRestriction": {
                            "circle": {
                                "center": {"latitude": lat, "longitude": lon},
                                "radius": float(math.ceil((INNER_POP_RADIUS_M + GRID_SLACK_M) / 50.0) * 50),
                            }
                        },
                    }

                    def _fetch_track(payload: dict[str, Any], hdrs: dict[str, str] = headers) -> list[dict[str, Any]]:
                        r = pooled_post(requests, PLACES_NEARBY_URL, headers=hdrs, json=payload, timeout=12)
                        r.raise_for_status()
                        return r.json().get("places", [])

                    with ThreadPoolExecutor(max_workers=3) as pool:
                        fut_pop = pool.submit(_fetch_track, pop_body)
                        fut_dist = pool.submit(_fetch_track, dist_body, dist_headers)
                        fut_inner = pool.submit(_fetch_track, inner_body) if run_inner else None
                        inner_list: list[dict[str, Any]] = []
                        if fut_inner is not None:
                            try:
                                inner_list = fut_inner.result()
                            except Exception:
                                logger.warning("Inner-ring Places search failed; keeping the other tracks")
                        pop_err: Optional[Exception] = None
                        try:
                            pop_list = fut_pop.result()
                        except Exception as exc:
                            pop_err = exc
                            pop_list = []
                        try:
                            dist_list = fut_dist.result()
                        except Exception:
                            if pop_err is not None:
                                raise pop_err
                            logger.warning("Distance-track Places search failed; keeping popularity results")
                            dist_list = []

                    if dist_tier != tier:
                        dist_list = [{**p, "_basic": True} for p in dist_list]
                    places_raw = _merge_tracks(dist_list, inner_list, pop_list)
                else:
                    resp = pooled_post(requests, PLACES_NEARBY_URL, headers=headers, json=pop_body, timeout=12)
                    resp.raise_for_status()
                    places_raw = resp.json().get("places", [])
            if force_pro:
                places_raw = [{**p, "_basic": True} for p in places_raw]
            self.note_business_status(places_raw)
            self._record_review_counts(places_raw)
            items = self._stamp_fetched(self._places_to_items(places_raw, lat, lon))
            result = {
                "mode": "google_places",
                "needs_places_key": False,
                "gemini_configured": bool(GEMINI_API_KEY),
                "places": items,
                "cached": False,
            }
            cache_store.set(cache_key, result, PLACES_NEARBY_CACHE_SECONDS)
            radii = sorted({*(r for r in (known if isinstance(known, list) else []) if isinstance(r, (int, float))), int(radius_m)})
            cache_store.set(radii_key, radii[-8:], PLACES_NEARBY_CACHE_SECONDS)
            return self._localize(result, user_lat, user_lon, keep_r)

    def _expand_with_tiles(
        self, base: dict[str, Any], lat: float, lon: float, radius_m: float, category: str, mode: str
    ) -> dict[str, Any]:
        """Add the most popular shops of each sub-area on a ring around the centre.

        Each sub-area costs one Places call and only runs while the budget allows it;
        a complete scan is cached like normal results so a repeat press is free.
        """
        tier, headers = self._places_request_setup(mode)
        user_lat, user_lon, wanted_r = lat, lon, radius_m
        lat, lon = _grid(lat), _grid(lon)
        radius_m = float(math.ceil((wanted_r + GRID_SLACK_M) / 50.0) * 50)
        cache_key = f"places_tiles:v4:{tier}:{lat}:{lon}:{int(radius_m)}:{category}"
        cached = cache_store.get(cache_key)
        if isinstance(cached, dict):
            extra, calls, complete = cached.get("places") or [], 0, True
        else:
            with self._inflight_lock(f"expand:{cache_key}"):
                cached = cache_store.get(cache_key)
                if isinstance(cached, dict):
                    extra, calls, complete = cached.get("places") or [], 0, True
                else:
                    included = CATEGORY_TYPES.get(category, CATEGORY_TYPES["all"])
                    ring_m = radius_m * TILE_RING_FRACTION
                    tile_r = max(150.0, radius_m * TILE_RADIUS_FRACTION)
                    raw: list[dict[str, Any]] = []
                    calls = 0
                    failed_tiles = 0
                    tile_bodies: list[tuple[int, dict[str, Any]]] = []
                    tile_sku = places_sku_for("nearby", tier)
                    for i in range(TILE_COUNT):
                        if not places_budget.try_consume(1, sku=tile_sku):
                            break
                        calls += 1
                        ang = math.radians(360.0 * i / TILE_COUNT)
                        clat = lat + (ring_m * math.cos(ang)) / 111_320.0
                        clon = lon + (ring_m * math.sin(ang)) / (111_320.0 * math.cos(math.radians(lat)))
                        tile_bodies.append((
                            i,
                            {
                                "includedTypes": included,
                                "maxResultCount": 20,
                                "rankPreference": TILE_RANK,
                                "languageCode": "zh-TW",
                                "locationRestriction": {
                                    "circle": {"center": {"latitude": clat, "longitude": clon}, "radius": tile_r}
                                },
                            },
                        ))

                    def _fetch_tile(body: dict[str, Any]) -> list[dict[str, Any]]:
                        r = pooled_post(requests, PLACES_NEARBY_URL, headers=headers, json=body, timeout=12)
                        r.raise_for_status()
                        return r.json().get("places", [])

                    if tile_bodies:
                        with ThreadPoolExecutor(max_workers=len(tile_bodies)) as pool:
                            futs = [(idx_tile, pool.submit(_fetch_tile, b)) for idx_tile, b in tile_bodies]
                            for idx_tile, fut in futs:
                                try:
                                    raw.extend(fut.result())
                                except Exception:
                                    failed_tiles += 1
                                    logger.warning("Sub-area Places search %d failed", idx_tile, exc_info=True)
                    self.note_business_status(raw)
                    self._record_review_counts(raw)
                    extra = self._stamp_fetched([p for p in self._places_to_items(raw, lat, lon) if p["distance_m"] <= radius_m])
                    complete = calls == TILE_COUNT and failed_tiles == 0
                    if extra and complete:
                        cache_store.set(cache_key, {"places": extra}, PLACES_NEARBY_CACHE_SECONDS)

        extra = self._localize({"places": extra}, user_lat, user_lon, wanted_r)["places"]
        seen = {p.get("place_id") for p in base.get("places") or []}
        merged = list(base.get("places") or [])
        added = 0
        for p in extra:
            pid = p.get("place_id")
            if pid and pid in seen:
                continue
            seen.add(pid)
            merged.append(p)
            added += 1
        merged.sort(key=lambda x: (x["business_status"] != "OPERATIONAL", x["distance_m"]))
        return {
            **base,
            "places": merged,
            "expanded": {"added": added, "calls": calls, "complete": complete},
        }

    @staticmethod
    def _places_to_items(places_raw: list[dict[str, Any]], lat: float, lon: float) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in places_raw:
            pid = p.get("id")
            if pid:
                if pid in seen:
                    continue
                seen.add(pid)
            status = p.get("businessStatus") or "OPERATIONAL"
            if status == "CLOSED_PERMANENTLY":
                continue
            if not is_food_place(p):
                continue
            loc = p.get("location") or {}
            plat = loc.get("latitude")
            plon = loc.get("longitude")
            if plat is None or plon is None:
                continue
            dist_m = round(haversine_m(lat, lon, float(plat), float(plon)))
            name = (p.get("displayName") or {}).get("text") or "未命名店家"
            address = p.get("formattedAddress") or ""
            open_now = (p.get("currentOpeningHours") or {}).get("openNow")
            price_level, price_from, price_to = _price_numbers(p)
            items.append(
                {
                    "place_id": p.get("id"),
                    "name": name,
                    "address": address,
                    "lat": float(plat),
                    "lon": float(plon),
                    "distance_m": dist_m,
                    "walk_min": estimate_walk_minutes(dist_m),
                    "rating": p.get("rating"),
                    "review_count": p.get("userRatingCount"),
                    "business_status": status,
                    "open_now": open_now,
                    "hours": place_hours(p),
                    "price_hint": _format_price_range(p),
                    "price_level": price_level,
                    "price_from": price_from,
                    "price_to": price_to,
                    "good_for_groups": p.get("goodForGroups"),
                    "reservable": p.get("reservable"),
                    "type_label": (p.get("primaryTypeDisplayName") or {}).get("text") or "餐飲",
                    "google_maps_url": p.get("googleMapsUri")
                    or _maps_search_url(name, address, float(plat), float(plon)),
                    "source": "google_places",
                    # Closest-shops track on Pro fields: no rating / hours / price from Google
                    **({"basic_info": True} if p.get("_basic") else {}),
                }
            )

        items.sort(key=lambda x: (x["business_status"] != "OPERATIONAL", x["distance_m"]))
        return items

    @staticmethod
    def _osm_preview_items(
        elements: list[dict[str, Any]], lat: float, lon: float, keyword: str, max_results: int
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for el in elements:
            tags = el.get("tags") or {}
            name = (tags.get("name") or "").strip()
            if not name:
                continue
            if keyword and keyword.lower() not in name.lower():
                continue
            plat = el.get("lat") or (el.get("center") or {}).get("lat")
            plon = el.get("lon") or (el.get("center") or {}).get("lon")
            if plat is None or plon is None:
                continue
            dist_m = round(haversine_m(lat, lon, float(plat), float(plon)))
            addr_parts = [tags.get("addr:street", ""), tags.get("addr:housenumber", "")]
            address = "".join(addr_parts).strip()
            items.append(
                {
                    "place_id": None,
                    "name": name,
                    "address": address,
                    "lat": float(plat),
                    "lon": float(plon),
                    "distance_m": dist_m,
                    "walk_min": estimate_walk_minutes(dist_m),
                    "rating": None,
                    "review_count": None,
                    "business_status": "UNVERIFIED_OSM",
                    "open_now": None,
                    "price_hint": "",
                    "type_label": osm_type_label(tags),
                    "google_maps_url": _maps_search_url(name, address, float(plat), float(plon)),
                    "source": "osm_preview",
                    "_names": (name, tags.get("name:zh") or "", tags.get("brand") or ""),
                }
            )
        items.sort(key=lambda x: x["distance_m"])
        if max_results > 20 and len(items) > max_results:
            # Spread picks across 4 distance bands so one mall at 0-120m doesn't crowd out
            # nearby food courts (120-300m) and alley shops (300m+).
            bands: list[list[dict[str, Any]]] = [[], [], [], []]
            for it in items:
                d = it["distance_m"]
                if d <= 120:
                    bands[0].append(it)
                elif d <= 300:
                    bands[1].append(it)
                elif d <= 520:
                    bands[2].append(it)
                else:
                    bands[3].append(it)
            picked: list[dict[str, Any]] = []
            quota = max(1, max_results // 4)
            leftovers: list[dict[str, Any]] = []
            for b in bands:
                picked.extend(b[:quota])
                leftovers.extend(b[quota:])
            if len(picked) < max_results:
                leftovers.sort(key=lambda x: x["distance_m"])
                picked.extend(leftovers[: max_results - len(picked)])
            picked.sort(key=lambda x: x["distance_m"])
            items = picked[:max_results]
        else:
            items = items[:max_results]
        # OSM keeps many shops that have closed: flag those Overture can't find nearby.
        # Only for the shops actually returned (fuzzy name matching is the slow part).
        for it in items:
            seen = overture_local_index.check(it.pop("_names"), it["lat"], it["lon"])
            if seen in ("missing", "closed"):
                it["maybe_closed"] = seen
        return items

    def _search_osm_preview(
        self, lat: float, lon: float, radius_m: float, keyword: str, max_results: int = 20
    ) -> dict[str, Any]:
        suffix = f":m{max_results}" if max_results != 20 else ""
        cache_key = f"osm_food:{round(lat, 3)}:{round(lon, 3)}:{int(radius_m)}:{keyword.lower()}{suffix}"
        # 本機 OSM 資料（tools/build_osm_food.py 產生）優先：毫秒級、不受 Overpass 伺服器狀況影響，
        # 也不寫快取（雲端快取是 Firestore）。沒有資料檔才走下面的 Overpass。
        local = osm_local_index.nearby(
            lat, lon, radius_m, amenities=OSM_PREVIEW_AMENITIES, node_only_amenities=("ice_cream", "bakery")
        )
        if local is not None:
            return {
                "mode": "osm_preview",
                "needs_places_key": True,
                "gemini_configured": bool(GEMINI_API_KEY),
                "places": self._osm_preview_items(local, lat, lon, keyword, max_results),
                "osm_error": None,
                "osm_source": "local",
            }
        cached = cache_store.get(cache_key)
        if cached is not None:
            return cached
        # Coarser key (~200 m) so a slightly different spot can still reuse the last good answer.
        stale_key = f"osm_food_stale:{round(lat * 500) / 500}:{round(lon * 500) / 500}:{keyword.lower()}"

        query = f"""
        [out:json][timeout:10];
        (
          node["amenity"~"restaurant|cafe|fast_food|food_court|ice_cream|bakery"]["name"](around:{int(radius_m)},{lat},{lon});
          way["amenity"~"restaurant|cafe|fast_food|food_court"]["name"](around:{int(radius_m)},{lat},{lon});
        );
        out center 400;
        """
        items: list[dict[str, Any]] = []
        osm_error: Optional[str] = None
        try:
            elements = _fetch_overpass_elements(query)
            items = self._osm_preview_items(elements, lat, lon, keyword, max_results)
        except Exception:
            logger.warning("OpenStreetMap Overpass food preview failed", exc_info=True)
            osm_error = "店家資料來源（OpenStreetMap）暫時無法連線，請稍後再試"

        result = {
            "mode": "osm_preview",
            "needs_places_key": True,
            "gemini_configured": bool(GEMINI_API_KEY),
            "places": items,
            "osm_error": osm_error,
        }
        if items:
            cache_store.set(cache_key, result, OSM_CACHE_SECONDS)
            cache_store.set(stale_key, {**result, "saved_at": int(time.time())}, OSM_STALE_SECONDS)
        elif osm_error:
            stale = cache_store.get(stale_key)
            if stale and stale.get("places"):
                saved_at = stale.get("saved_at")
                when = datetime.fromtimestamp(saved_at, TAIPEI_TZ).strftime("%m/%d %H:%M") if saved_at else "先前"
                return {
                    **stale,
                    "osm_stale": True,
                    "osm_error": f"OpenStreetMap 暫時連不上，先顯示 {when} 的較舊資料",
                }
        return result

    def analyze_place(
        self,
        place_id: Optional[str] = None,
        name: str = "",
        address: str = "",
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        force_refresh: bool = False,
        defer_when_ai_blocked: bool = False,
    ) -> dict[str, Any]:
        name = (name or "").strip()
        address = (address or "").strip()
        if not place_id and not name:
            raise ValueError("需要提供 place_id 或店家名稱 (name)")
        if place_id is not None and not is_valid_place_id(place_id):
            raise ValueError("無效的店家代碼格式")

        # Shops without a Google id (OSM) often have no address: include the position so the
        # branches of a chain don't share one analysis
        has_spot = isinstance(lat, (int, float)) and isinstance(lon, (int, float))
        spot = f"|{round(lat, 3)},{round(lon, 3)}" if has_spot else ""
        raw_key = place_id or hashlib.sha1(f"{name}|{address}{spot}".encode("utf-8")).hexdigest()[:16]
        # v2: analyses now date each dish and list low-rating reasons; older cached ones lack that
        cache_key = f"{FOOD_ANALYSIS_CACHE_PREFIX}{raw_key}"

        with self._inflight_lock(cache_key):
            cached = cache_store.get(cache_key)
            if isinstance(cached, dict):
                if not force_refresh:
                    if place_id and place_id not in self._dish_store.load():
                        self._record_dish_note(place_id, cached.get("ai_analysis"))
                    return {**cached, "cached": True, "dish_note": dish_note_from_analysis(cached.get("ai_analysis"))}
                analyzed_at = int(cached.get("analyzed_at") or 0)
                if time.time() - analyzed_at < FORCE_REFRESH_COOLDOWN_SECONDS:
                    return {**cached, "cached": True, "cooldown_active": True}

            if defer_when_ai_blocked and GEMINI_API_KEY and gemini_budget.blocked_here():
                return {
                    "place_id": place_id,
                    "name": name,
                    "address": address,
                    "deferred": True,
                    "existence_signal": {"status": "warning", "label": "這台主機的 AI 額度已用完，請稍後再試", "final_verdict": "warning"},
                    "recent_reviews": [],
                    "sources": [],
                    "ai_analysis": None,
                    "place_details": None,
                    "places_configured": bool(GOOGLE_PLACES_API_KEY),
                    "gemini_configured": True,
                }

            place_details: Optional[dict[str, Any]] = None
            reviews: list[dict[str, Any]] = []
            existence_signal = {
                "status": "warning",
                "label": "尚未連接 Google Places API，僅供參考",
                "business_status": None,
                "days_since_latest_review": None,
            }
            places_error: Optional[str] = None
            free_mode = not config.GEMINI_USE_SEARCH

            # Run Google Place Details + food article web search in parallel when both are needed
            want_details = bool(GOOGLE_PLACES_API_KEY and place_id)
            can_presearch = bool(GEMINI_API_KEY and name and free_mode)
            prefetched_articles: Optional[list[dict[str, str]]] = None
            reserved_gemini = False
            gemini_error: Optional[str] = None
            if can_presearch and want_details:
                try:
                    gemini_budget.require(1)
                    reserved_gemini = True
                except PlacesBudgetExceeded as exc:
                    gemini_error = f"{exc}，這次先不做食記與必點整理"
                    can_presearch = False

            if want_details and can_presearch and reserved_gemini:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_det = pool.submit(self._fetch_place_details, place_id)  # type: ignore[arg-type]
                    fut_art = pool.submit(search_service.search_food_articles, name, address)
                    try:
                        place_details, reviews, existence_signal = fut_det.result()
                        name = place_details.get("name") or name
                        address = place_details.get("address") or address
                        lat = place_details.get("lat") if place_details.get("lat") is not None else lat
                        lon = place_details.get("lon") if place_details.get("lon") is not None else lon
                    except PlacesBudgetExceeded as exc:
                        places_error = f"{exc}，這次先不查 Google 評論與營業狀態"
                    except Exception:
                        logger.exception("Google Places detail lookup failed")
                        places_error = "Google Places 詳情暫時無法查詢，請稍後再試"
                    try:
                        prefetched_articles, _provider = fut_art.result()
                    except Exception:
                        prefetched_articles = []
            elif want_details:
                try:
                    place_details, reviews, existence_signal = self._fetch_place_details(place_id)  # type: ignore[arg-type]
                    name = place_details.get("name") or name
                    address = place_details.get("address") or address
                    lat = place_details.get("lat") if place_details.get("lat") is not None else lat
                    lon = place_details.get("lon") if place_details.get("lon") is not None else lon
                except PlacesBudgetExceeded as exc:
                    places_error = f"{exc}，這次先不查 Google 評論與營業狀態"
                except Exception:
                    logger.exception("Google Places detail lookup failed")
                    places_error = "Google Places 詳情暫時無法查詢，請稍後再試"

            ai_analysis: Optional[dict[str, Any]] = None
            sources: list[dict[str, str]] = []
            no_google_data = not reviews and not place_details
            if gemini_error is None:
                if GEMINI_API_KEY and name and free_mode and no_google_data and not search_service.has_providers():
                    if reserved_gemini:
                        gemini_budget.refund(1)
                    gemini_error = NO_MATERIAL_MESSAGE
                elif GEMINI_API_KEY and name:
                    try:
                        if not reserved_gemini:
                            gemini_budget.require(1)
                            reserved_gemini = True
                        articles: list[dict[str, str]] = []
                        if free_mode:
                            if prefetched_articles is not None:
                                articles = prefetched_articles
                            else:
                                articles, _provider = search_service.search_food_articles(name, address)
                            if no_google_data and not articles:
                                gemini_budget.refund(1)
                                reserved_gemini = False
                                raise NoAnalysisMaterial(NO_MATERIAL_MESSAGE)
                        ai_analysis, sources = self._run_gemini_grounding(
                            name=name,
                            address=address,
                            place_details=place_details,
                            reviews=reviews,
                            articles=articles,
                        )
                    except PlacesBudgetExceeded as exc:
                        gemini_error = f"{exc}，這次先不做食記與必點整理"
                    except NoAnalysisMaterial as exc:
                        gemini_error = str(exc)
                    except Exception:
                        logger.exception("Gemini grounding food analysis failed")
                        gemini_error = "Gemini 食記分析暫時無法回應，請稍後再試"
                elif reserved_gemini:
                    gemini_budget.refund(1)

            final_verdict = existence_signal["status"]
            if ai_analysis and ai_analysis.get("existence_verdict") in ("verified", "warning", "closed_risk"):
                ai_v = ai_analysis["existence_verdict"]
                if existence_signal.get("business_status") in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
                    final_verdict = "closed_risk"
                elif ai_v == "closed_risk":
                    final_verdict = "closed_risk"
                elif final_verdict == "warning" and ai_v == "verified" and not place_id:
                    final_verdict = "verified"

            closure_flag = self._closure_flag_from_analysis(existence_signal, ai_analysis)
            if place_id and (place_details is not None or ai_analysis is not None):
                try:
                    self._record_closure_flag(place_id, closure_flag)
                    self._record_dish_note(place_id, ai_analysis)
                except Exception:
                    logger.warning("Could not store place notes", exc_info=True)

            maps_url = (
                (place_details or {}).get("google_maps_url")
                or _maps_search_url(name, address, lat, lon)
            )

            payload = {
                "place_id": place_id,
                "name": name,
                "address": address,
                "lat": lat,
                "lon": lon,
                "google_maps_url": maps_url,
                "place_details": place_details,
                "recent_reviews": reviews,
                "existence_signal": {
                    **existence_signal,
                    "final_verdict": final_verdict,
                },
                "ai_analysis": ai_analysis,
                "closure_flag": closure_flag,
                "dish_note": dish_note_from_analysis(ai_analysis),
                "sources": sources,
                "places_configured": bool(GOOGLE_PLACES_API_KEY),
                "gemini_configured": bool(GEMINI_API_KEY),
                "places_error": places_error,
                "gemini_error": gemini_error,
                "analyzed_at": int(time.time()),
                "cached": False,
            }

            if place_details is not None or ai_analysis is not None:
                incomplete = bool(GEMINI_API_KEY) and (ai_analysis is None or bool(ai_analysis.get("format_error")))
                cache_store.set(cache_key, payload, 6 * 3600 if incomplete else SEVEN_DAYS_SECONDS)
            return payload

    def _fetch_place_details(
        self, place_id: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        field_mask = ",".join(
            [
                "id",
                "displayName",
                "formattedAddress",
                "location",
                "rating",
                "userRatingCount",
                "businessStatus",
                "currentOpeningHours",
                "priceLevel",
                "priceRange",
                "reviews",
                "googleMapsUri",
                "websiteUri",
                "editorialSummary",
            ]
        )
        headers = {
            "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
            "X-Goog-FieldMask": field_mask,
        }
        places_budget.require(1, sku="details_atmosphere")  # reviews / editorialSummary
        url = PLACES_DETAIL_URL.format(place_id=place_id)
        resp = pooled_get(requests, url, params={"languageCode": "zh-TW"}, headers=headers, timeout=12)
        resp.raise_for_status()
        p = resp.json()
        self.note_business_status([p])

        loc = p.get("location") or {}
        reviews_raw = p.get("reviews") or []
        reviews_out: list[dict[str, Any]] = []
        for rv in reviews_raw:
            pub = rv.get("publishTime") or ""
            days_ago = _parse_iso_days_ago(pub)
            text_obj = rv.get("text") or rv.get("originalText") or {}
            author = rv.get("authorAttribution") or {}
            reviews_out.append(
                {
                    "author": author.get("displayName") or "Google 使用者",
                    "rating": rv.get("rating"),
                    "relative_time": rv.get("relativePublishTimeDescription") or "",
                    "publish_time": pub,
                    "days_ago": days_ago,
                    "text": (text_obj.get("text") or "").strip(),
                }
            )
        # Sort strictly newest first
        reviews_out.sort(key=lambda x: x.get("publish_time") or "", reverse=True)

        biz_status = p.get("businessStatus") or "OPERATIONAL"
        newest_days = reviews_out[0]["days_ago"] if reviews_out else None
        review_closure = scan_reviews_for_closure(reviews_out)
        top_evidence = review_closure["evidence"][0] if review_closure["evidence"] else None
        evidence_when = (
            f"{top_evidence['days_ago']} 天前的評論"
            if top_evidence and top_evidence.get("days_ago") is not None
            else "近期評論"
        )

        if biz_status == "CLOSED_PERMANENTLY":
            sig_status = "closed_risk"
            sig_label = "Google 標記：已永久歇業"
        elif biz_status == "CLOSED_TEMPORARILY":
            sig_status = "closed_risk"
            sig_label = "Google 標記：暫停營業中"
        elif review_closure["level"] == "closed":
            sig_status = "closed_risk"
            sig_label = f"Google 仍標示營業，但{evidence_when}提到「{top_evidence['keyword']}」"
        elif review_closure["level"] == "moved":
            sig_status = "warning"
            sig_label = f"{evidence_when}提到「{top_evidence['keyword']}」，可能已搬遷，出發前請確認地址"
        elif review_closure["level"] == "temporary":
            sig_status = "warning"
            sig_label = f"{evidence_when}提到「{top_evidence['keyword']}」，出發前請確認是否營業"
        elif newest_days is not None and newest_days <= 90:
            sig_status = "verified"
            sig_label = f"營業中（最近評論為 {newest_days} 天前）"
        else:
            sig_status = "warning"
            sig_label = (
                f"營業標記正常，但最新回傳評論為 {newest_days} 天前（建議確認現況）"
                if newest_days is not None
                else "營業標記正常，但尚無近期評論樣本"
            )

        hours = p.get("currentOpeningHours") or {}
        details = {
            "place_id": p.get("id"),
            "name": (p.get("displayName") or {}).get("text") or "",
            "address": p.get("formattedAddress") or "",
            "lat": loc.get("latitude"),
            "lon": loc.get("longitude"),
            "rating": p.get("rating"),
            "review_count": p.get("userRatingCount"),
            "business_status": biz_status,
            "open_now": hours.get("openNow"),
            "weekday_descriptions": hours.get("weekdayDescriptions") or [],
            "price_hint": _format_price_range(p),
            "editorial_summary": (p.get("editorialSummary") or {}).get("text") or "",
            "google_maps_url": p.get("googleMapsUri") or "",
            "website_url": p.get("websiteUri") or "",
        }
        signal = {
            "status": sig_status,
            "label": sig_label,
            "business_status": biz_status,
            "days_since_latest_review": newest_days,
            "review_closure": review_closure,
        }
        return details, reviews_out, signal

    def _run_gemini_grounding(
        self,
        name: str,
        address: str,
        place_details: Optional[dict[str, Any]],
        reviews: list[dict[str, Any]],
        articles: Optional[list[dict[str, str]]] = None,
    ) -> tuple[dict[str, Any], list[dict[str, str]]]:
        articles = articles or []
        with_text = [r for r in reviews[:5] if r.get("text")]
        # Dishes are often named late in a long review, so pass (nearly) all of it
        review_snippets = "\n".join(
            f"[R{i}] ({r.get('relative_time') or r.get('publish_time', '')[:10]}) ★{r.get('rating')}: {r['text'][:REVIEW_PROMPT_CHARS]}"
            for i, r in enumerate(with_text, 1)
        )
        materials = {f"R{i}": r["text"] for i, r in enumerate(with_text, 1)}
        materials.update(
            {f"A{i}": f"{a.get('title', '')} {a.get('snippet', '')}" for i, a in enumerate(articles, 1)}
        )
        biz_info = ""
        if place_details:
            biz_info = (
                f"Google 狀態: {place_details.get('business_status')}, "
                f"評分: {place_details.get('rating')} ({place_details.get('review_count')} 則), "
                f"官方價位: {place_details.get('price_hint') or '未標示'}"
            )

        today = datetime.now(TAIPEI_TZ).strftime("%Y 年 %m 月 %d 日")
        use_search = config.GEMINI_USE_SEARCH
        if use_search:
            intro = "你是台灣在地美食與餐廳現況查證助理。請使用 Google 搜尋查詢這家餐廳的最新網路食記（愛食記、痞客邦、PTT、Dcard、Threads、波波發胖、近期菜單與新聞）並結合以下 Google 評論片段，整理繁體中文 JSON 報告。"
        else:
            material = "Google 店家資訊、評論片段與網路食記摘要" if articles else "Google 店家資訊與評論片段"
            intro = (
                f"你是台灣在地美食與餐廳現況整理助理。你這次無法上網搜尋，請「只根據」下面提供的{material}，"
                "整理繁體中文 JSON 報告。資料沒有提到的菜色、價格、時間一律不要推測或編造："
                "查不到的文字欄位寫「資料不足」，查不到的清單回傳空陣列。下方提到「搜尋結果」的地方都改以這些資料為準。"
                "食記摘要可能屬於同名的其他分店或其他店家，與店名、地區對不上的請忽略。"
            )
        article_block = ""
        if articles:
            article_block = "\n網路食記摘要（由搜尋服務提供，可能不完整）：\n" + "\n".join(
                f"[A{i}] {a.get('title', '')}（{a.get('published') or '日期不明'}）：{a.get('snippet', '')}"
                for i, a in enumerate(articles, 1)
            )
        prompt = f"""{intro}

今天是 {today}。菜單常會改，請以「近 12 個月」的食記、評論與菜單為主：
- 只在 2 年前的資料出現、近期完全沒人提到的菜，不要列為必點。
- 近期菜單或食記顯示已停售的菜，不要列入。
- 每道菜都要寫出最近一次被提到的大約時間。
- 每道菜的 evidence 要列出所有提到這道菜的資料編號（評論 R1、R2…，食記 A1、A2…），菜名盡量沿用資料裡的寫法；沒有資料提到的菜不要列。

店家名稱：{name}
店家地址：{address or '台灣'}
{biz_info}
最新 Google 評論片段：
{review_snippets or '（無預先提供評論，請以搜尋結果為主）'}
{article_block}

請務必回傳純 JSON（不要其他多餘說明），格式如下：
{{
  "existence_verdict": "verified" 或 "warning" 或 "closed_risk",
  "existence_summary": "1-2句話說明目前是否確實營業中、近期有無新食記/評論，或有無搬家/改名/停業消息",
  "price_range_twd": "例如 NT$150–300 / 人（依實際搜尋結果估算）",
  "price_notes": "低消、服務費、只收現金或刷卡/行動支付備註",
  "recommended_dishes": [
    {{
      "name": "必點菜色名稱",
      "price_hint": "約 NT$XX（若查無精確價格可寫 約百元內 或 依菜單）",
      "reason": "簡短說明為什麼推薦（口感/份量/食記評價）",
      "evidence": ["R1", "A2"],
      "last_mentioned": "最近一次在評論/食記/菜單被提到的大約時間，例如『2026 年 10 月』；查不到寫『時間不明』",
      "possibly_discontinued": true 或 false（只有較舊資料提到、近期找不到，可能已停售）
    }}
  ],
  "recent_review_digest": "整理近期顧客評論與食記的整體風評重點（2-3句）",
  "watchouts": ["注意事項或近期雷點，例如排隊久、假日公休、近期漲價、份量偏少等，最多3點"],
  "complaints": [
    {{
      "issue": "低分評論（1-2 星）最常抱怨的原因，例如『某位店員態度差』『等很久』『衛生』『漲價份量變少』",
      "period": "這類抱怨大約集中在什麼時候，例如『2022 年前後』『近 3 個月』；查不到就寫『時間不明』",
      "still_recent": true 或 false（最近半年內的評論或食記是否仍有人提到同樣問題）,
      "note": "一句話說明，例如『2023 年後的評論多稱服務已改善』或『近期仍常被提到』"
    }}
  ]
}}
complaints 最多 3 項，依抱怨次數由多到少排列；沒有明顯負評就回傳空陣列。
請只根據實際找到的評論與食記內容判斷，不要推測或編造時間。"""

        req_headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        }
        req_json: dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
        if use_search:
            req_json["tools"] = [{"google_search": {}}]
        else:
            # Without the search tool Gemini can be told to answer in strict JSON
            req_json["generationConfig"]["responseMimeType"] = "application/json"
        primary_model = config.GEMINI_MODEL
        fallback_model = getattr(config, "GEMINI_FALLBACK_MODEL", "")
        used_model = primary_model
        resp = pooled_post(
            requests,
            GEMINI_URL.format(model=primary_model),
            headers=req_headers,
            json=req_json,
            timeout=25,
        )
        # 404: model retired; 429: quota; 500/503: overloaded. Try the fallback once, and
        # count it against the Gemini budget like any other call.
        if (
            resp.status_code in (404, 429, 500, 503)
            and fallback_model
            and fallback_model != primary_model
            and gemini_budget.try_consume(1)
        ):
            logger.warning(
                "Gemini model %s returned HTTP %s; falling back to %s",
                primary_model,
                resp.status_code,
                fallback_model,
            )
            used_model = fallback_model
            resp = pooled_post(
                requests,
                GEMINI_URL.format(model=fallback_model),
                headers=req_headers,
                json=req_json,
                timeout=25,
            )
        resp.raise_for_status()
        data = resp.json()
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        full_text = "\n".join(p.get("text", "") for p in parts if p.get("text"))
        parsed = _extract_json_block(full_text)
        if not parsed:
            parsed = {
                "existence_verdict": "warning",
                "existence_summary": full_text[:300] or "AI 回傳格式非標準 JSON，請點開 Google Maps 確認。",
                "price_range_twd": "請參考菜單",
                "price_notes": "",
                "recommended_dishes": [],
                "recent_review_digest": full_text[:400],
                "watchouts": [],
                "complaints": [],
                "format_error": True,  # cached only briefly so a later visit can try again
            }
        parsed["complaints"] = _clean_complaints(parsed.get("complaints"))
        # With Google Search the AI also reads pages we never see, so counts would be too low
        parsed["recommended_dishes"] = _clean_dishes(parsed.get("recommended_dishes"), None if use_search else materials)
        parsed["review_text_count"] = len(with_text)
        parsed["analysis_mode"] = "web_search" if use_search else ("web_articles" if articles else "reviews_only")
        parsed["article_count"] = len(articles)
        parsed["model"] = used_model

        sources: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        chunks = ((cand.get("groundingMetadata") or {}).get("groundingChunks")) or []
        for ch in chunks:
            web = ch.get("web") or {}
            uri = (web.get("uri") or "").strip()
            title = (web.get("title") or "").strip() or uri
            if uri and uri not in seen_urls:
                seen_urls.add(uri)
                sources.append({"title": title, "uri": uri, "site": search_service.site_label(uri)})

        if not use_search:
            sources = [
                {"title": a.get("title", ""), "uri": a["url"], "site": a.get("site") or search_service.site_label(a["url"])}
                for a in articles
                if a.get("url")
            ]
        return parsed, sources[:8]


food_service = FoodService()
