"""Detect newly opened restaurants around user-chosen "watch areas" (home, office, ...).

Google Places has no "opening date", so new shops are found by comparison:
  * Each scan lists restaurants around every watch area (a small grid of Nearby
    searches ranked by distance, plus one Text Search for "新開幕").
  * The first scan of an area is a baseline: everything is remembered. Few reviews
    alone does not mean "new" (old, duplicate and prank pins have few too), so only
    "新開幕" text-search hits are reported.
  * Later scans report place_ids never seen before that still have few reviews.
  * Pins anyone can add (almost no reviews, or an address without a street number)
    are not reported; they are checked again on later scans.

A scan costs ~6 Places calls per area and runs at most once per SCAN_MIN_INTERVAL,
either lazily when the app asks for the list or from Cloud Scheduler.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import re
import threading
import time
import uuid
from typing import Any, Optional

import requests

import backend.config as config
from backend.config import cache_store
from backend.geo import estimate_walk_minutes, haversine_m
from backend.http_client import pooled_post
from backend.places_budget import places_budget
from backend.services.food_service import is_food_place
from backend.shared_state import SharedDoc, SharedStateOffline

logger = logging.getLogger(__name__)

STATE_CACHE_KEY = "new_shops:v1"
STATE_TTL_SECONDS = 365 * 86400
# Lazy scans every 3 days: 2 areas x 5 Enterprise Nearby calls each time is ~100/month
# instead of ~300 (shared with normal food searches). New shops don't appear daily.
SCAN_MIN_INTERVAL_SECONDS = 72 * 3600
FORCED_SCAN_MIN_INTERVAL_SECONDS = 3600  # scheduler / manual: at most hourly
# If a scan dies or its result can't be saved, the other host waits this long before trying
SCAN_CLAIM_SECONDS = 3600
# 2 areas x 6 calls = 12 Places calls per daily scan. The rating fields make them
# Enterprise SKUs, shared with normal food searches (see places_budget.PLACES_SKUS).
MAX_AREAS = 4
CALLS_PER_AREA_SCAN = 6  # 5 grid Nearby searches + 1 "新開幕" Text Search
SCAN_SKU_CALLS = {"nearby_enterprise": 5, "text_enterprise": 1}
AREA_RADIUS_M = 800.0
GRID_OFFSET_M = 300.0
GRID_POINT_RADIUS_M = 400.0
SHOP_KEEP_DAYS = 30
SEEN_MAX_PER_AREA = 3000
MIN_REVIEWS = 3  # fewer than this and the pin may be a prank, a duplicate or a test entry
NEW_MAX_REVIEWS = 60  # later scans: a never-seen shop with fewer reviews than this
TEXT_HIT_MAX_REVIEWS = 80  # "新開幕" text-search hit with fewer reviews than this

PLACES_NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
FOOD_TYPES = [
    "restaurant",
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
]
FIELD_MASK = ",".join(
    [
        "places.id",
        "places.displayName",
        "places.formattedAddress",
        "places.location",
        "places.rating",
        "places.userRatingCount",
        "places.businessStatus",
        "places.primaryTypeDisplayName",
        "places.primaryType",
        "places.types",
        "places.googleMapsUri",
    ]
)


def _grid_points(lat: float, lon: float) -> list[tuple[float, float]]:
    """Centre plus four points GRID_OFFSET_M away, so 20-result pages cover the area."""
    dlat = GRID_OFFSET_M / 111_320.0
    dlon = GRID_OFFSET_M / 100_900.0  # metres per degree of longitude near 25°N
    return [(lat, lon), (lat + dlat, lon), (lat - dlat, lon), (lat, lon + dlon), (lat, lon - dlon)]


def _post_places(url: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": config.GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    resp = pooled_post(requests, url, headers=headers, json=body, timeout=12)
    resp.raise_for_status()
    places = (resp.json() or {}).get("places") or []
    return places if isinstance(places, list) else []


def _fetch_area_places(area: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Return ({place_id: place}, {place_ids found by the 新開幕 text search}) using parallel calls."""
    found: dict[str, dict[str, Any]] = {}
    nearby_bodies = [
        {
            "includedPrimaryTypes": FOOD_TYPES,
            "maxResultCount": 20,
            "rankPreference": "DISTANCE",
            "languageCode": "zh-TW",
            "locationRestriction": {
                "circle": {"center": {"latitude": plat, "longitude": plon}, "radius": GRID_POINT_RADIUS_M}
            },
        }
        for plat, plon in _grid_points(area["lat"], area["lon"])
    ]
    text_body = {
        "textQuery": "新開幕 餐廳",
        "languageCode": "zh-TW",
        "maxResultCount": 20,
        "locationBias": {
            "circle": {"center": {"latitude": area["lat"], "longitude": area["lon"]}, "radius": AREA_RADIUS_M}
        },
    }
    errs: list[Exception] = []
    ok_calls = 0
    text_hits: set[str] = set()
    with ThreadPoolExecutor(max_workers=6) as pool:
        nearby_futs = [pool.submit(_post_places, PLACES_NEARBY_URL, b) for b in nearby_bodies]
        text_fut = pool.submit(_post_places, PLACES_TEXT_URL, text_body)
        for fut in nearby_futs:
            try:
                for p in fut.result():
                    if p.get("id"):
                        found[p["id"]] = p
                ok_calls += 1
            except Exception as exc:
                errs.append(exc)
                logger.warning("New-shop nearby grid call failed: %s", exc)
        try:
            for p in text_fut.result():
                if p.get("id"):
                    found.setdefault(p["id"], p)
                    text_hits.add(p["id"])
            ok_calls += 1
        except Exception as exc:
            errs.append(exc)
            logger.warning("New-shop text search failed: %s", exc)
    if ok_calls == 0 and errs:
        raise errs[0]
    return found, text_hits


def _has_street_number(address: str) -> bool:
    """False for pins whose address stops at a district or road, e.g. "110台灣臺北市信義區"."""
    without_postal = re.sub(r"^\s*\d{3,6}(?=\D)|(?<=\s)\d{3,6}\s*$", "", address or "")
    return bool(re.search(r"\d", without_postal))


def _is_credible(reviews: int, address: str) -> bool:
    return reviews >= MIN_REVIEWS and _has_street_number(address)


def _shop_entry(p: dict[str, Any], area: dict[str, Any], reason: str, now: float) -> dict[str, Any]:
    loc = p.get("location") or {}
    lat, lon = float(loc["latitude"]), float(loc["longitude"])
    dist = round(haversine_m(area["lat"], area["lon"], lat, lon))
    name = (p.get("displayName") or {}).get("text") or "未命名店家"
    return {
        "place_id": p["id"],
        "name": name,
        "address": p.get("formattedAddress") or "",
        "lat": lat,
        "lon": lon,
        "rating": p.get("rating"),
        "review_count": p.get("userRatingCount") or 0,
        "type_label": (p.get("primaryTypeDisplayName") or {}).get("text") or "餐飲",
        "google_maps_url": p.get("googleMapsUri") or "",
        "area_id": area["id"],
        "area_name": area["name"],
        "distance_m": dist,
        "walk_min": estimate_walk_minutes(dist),
        "reason": reason,
        "first_seen": int(now),
    }


def _note_closures(found: dict[str, dict[str, Any]]) -> None:
    """Share what the scan learned about closed / reopened shops with the food search."""
    try:
        from backend.services.food_service import food_service

        food_service.note_business_status(list(found.values()))
    except Exception:
        logger.warning("Could not record closures from the new-shop scan", exc_info=True)


def apply_scan_results(
    state: dict[str, Any],
    area: dict[str, Any],
    found: dict[str, dict[str, Any]],
    text_hits: set[str],
    now: float,
) -> list[str]:
    """Update state with one area's scan; return place_ids newly reported as new shops."""
    seen: dict[str, int] = area.setdefault("seen", {})
    shops: dict[str, dict[str, Any]] = state.setdefault("shops", {})
    is_baseline = not area.get("baseline_at")
    reported: list[str] = []

    for pid, p in found.items():
        if p.get("businessStatus") in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
            # Known already: a temporarily closed shop that reopens is not a new shop
            seen.setdefault(pid, int(now))
            continue
        if not is_food_place(p):  # "新開幕" text search also matches barbers, salons, gyms...
            continue
        loc = p.get("location") or {}
        if loc.get("latitude") is None or loc.get("longitude") is None:
            continue
        if haversine_m(area["lat"], area["lon"], loc["latitude"], loc["longitude"]) > AREA_RADIUS_M + 100:
            continue
        reviews = p.get("userRatingCount") or 0

        if pid in shops:  # already reported: just refresh rating / review count
            shops[pid]["rating"] = p.get("rating")
            shops[pid]["review_count"] = reviews
            seen.setdefault(pid, int(now))
            continue

        reason: Optional[str] = None
        if pid not in seen:
            credible = _is_credible(reviews, p.get("formattedAddress") or "")
            if not is_baseline and not credible and reviews < NEW_MAX_REVIEWS:
                continue  # not remembered, so a real new shop is reported once it has reviews
            if credible and not is_baseline and reviews < NEW_MAX_REVIEWS:
                reason = "最近才出現在地圖上"
            elif credible and pid in text_hits and reviews < TEXT_HIT_MAX_REVIEWS:
                reason = "搜尋「新開幕」找到"
            seen[pid] = int(now)

        if reason:
            shops[pid] = _shop_entry(p, area, reason, now)
            reported.append(pid)

    if len(seen) > SEEN_MAX_PER_AREA:
        newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:SEEN_MAX_PER_AREA]
        area["seen"] = dict(newest)
    if is_baseline:
        area["baseline_at"] = int(now)
    return reported


def prune_shops(state: dict[str, Any], now: float) -> None:
    cutoff = now - SHOP_KEEP_DAYS * 86400
    area_ids = set((state.get("areas") or {}).keys())
    state["shops"] = {
        pid: s
        for pid, s in (state.get("shops") or {}).items()
        if s.get("first_seen", 0) > cutoff and s.get("area_id") in area_ids
    }


def _drop_unreliable_shops(state: dict[str, Any]) -> bool:
    """Remove shops reported under older, looser rules. Returns True if any was removed."""
    shops = state.get("shops") or {}
    areas = state.get("areas") or {}
    dropped = False
    for pid, s in list(shops.items()):
        baseline_guess = str(s.get("reason") or "").startswith("評論很少")
        if not baseline_guess and _is_credible(s.get("review_count") or 0, s.get("address") or ""):
            continue
        del shops[pid]
        dropped = True
        if not baseline_guess:  # really appeared later: let it be reported once it is credible
            (areas.get(s.get("area_id")) or {}).get("seen", {}).pop(pid, None)
    return dropped


def _heal_misplaced_mrt_areas(state: dict[str, Any]) -> bool:
    """Fix watch areas named after an exact TRTC station whose stored coords drifted > 1 km
    (e.g. legacy pre-v20 default-location saves). Returns True if any area was corrected."""
    try:
        from backend.services.mrt_service import mrt_service

        stations = mrt_service._by_system.get("TRTC") or []
    except Exception:
        return False
    if not stations:
        return False
    by_name: dict[str, dict[str, Any]] = {}
    for st in stations:
        sname = (st.get("name") or "").strip()
        if sname:
            by_name[f"捷運{sname}站"] = st
            by_name[f"{sname}站"] = st

    changed = False
    shops = state.get("shops") or {}
    for aid, area in (state.get("areas") or {}).items():
        aname = (area.get("name") or "").strip()
        st = by_name.get(aname)
        if not st:
            continue
        if haversine_m(area["lat"], area["lon"], st["lat"], st["lon"]) > 1000.0:
            logger.info("Correcting misplaced watch area '%s' to exact MRT coords", aname)
            area["lat"] = st["lat"]
            area["lon"] = st["lon"]
            area["seen"] = {}
            area["baseline_at"] = None
            for pid in [k for k, s in shops.items() if s.get("area_id") == aid]:
                shops.pop(pid, None)
            state["last_scan"] = 0
            changed = True
    return changed


class NewShopService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shared = SharedDoc("new_shops")

    @staticmethod
    def _own_copy() -> dict[str, Any]:
        raw = cache_store.get(STATE_CACHE_KEY)
        return raw if isinstance(raw, dict) else {"areas": {}, "shops": {}, "last_scan": 0}

    def _load(self, *, offline_ok: bool = False) -> dict[str, Any]:
        """The state shared by both hosts; ``offline_ok`` allows this host's last copy (display only)."""
        try:
            raw = self._shared.read(seed=self._own_copy)
        except SharedStateOffline:
            if not offline_ok:
                raise
            return self._own_copy()
        if not isinstance(raw, dict):
            raw = self._own_copy()
        raw.setdefault("areas", {})
        raw.setdefault("shops", {})
        raw.setdefault("last_scan", 0)
        healed = _heal_misplaced_mrt_areas(raw)
        if _drop_unreliable_shops(raw) or healed:
            self._save(raw)
        elif cache_store.get(STATE_CACHE_KEY) != raw:
            cache_store.set(STATE_CACHE_KEY, raw, STATE_TTL_SECONDS)  # copy to show while offline
        return raw

    def _save(self, state: dict[str, Any], *, release: bool = False) -> None:
        self._shared.write(state, release=release)
        cache_store.set(STATE_CACHE_KEY, state, STATE_TTL_SECONDS)

    def _keep_area_edits(self, state: dict[str, Any]) -> None:
        """Areas added, moved or removed (maybe on the other host) while this scan ran win."""
        latest = self._load()["areas"]
        for aid in list(state["areas"]):
            if aid not in latest:
                state["areas"].pop(aid)
        for aid, area in latest.items():
            mine = state["areas"].get(aid)
            if mine is None or (mine["lat"], mine["lon"]) != (area["lat"], area["lon"]):
                state["areas"][aid] = area
                for pid in [k for k, s in state["shops"].items() if s.get("area_id") == aid]:
                    state["shops"].pop(pid)

    @staticmethod
    def _public(state: dict[str, Any], scanned_now: bool = False, scan_error: Optional[str] = None) -> dict[str, Any]:
        areas = [
            {k: a[k] for k in ("id", "name", "lat", "lon")} | {"ready": bool(a.get("baseline_at"))}
            for a in (state.get("areas") or {}).values()
        ]
        shops = sorted((state.get("shops") or {}).values(), key=lambda s: s.get("first_seen", 0), reverse=True)
        return {
            "areas": areas,
            "shops": shops,
            "last_scan": state.get("last_scan") or 0,
            "scanned_now": scanned_now,
            "scan_error": scan_error,
            "places_configured": bool(config.GOOGLE_PLACES_API_KEY),
            "max_areas": MAX_AREAS,
        }

    # ---- Watch areas ----
    def add_area(self, name: str, lat: float, lon: float) -> dict[str, Any]:
        name = (name or "").strip()[:20] or "關注區域"
        with self._lock:
            state = self._load()
            areas = state["areas"]
            # If the user re-adds the same area name (e.g. fixing its location), update in place
            for aid, a in areas.items():
                if a["name"] == name:
                    if haversine_m(a["lat"], a["lon"], lat, lon) >= 200:
                        a["lat"] = lat
                        a["lon"] = lon
                        a["seen"] = {}
                        a["baseline_at"] = None
                        for pid in [k for k, s in (state.get("shops") or {}).items() if s.get("area_id") == aid]:
                            state["shops"].pop(pid, None)
                        state["last_scan"] = 0
                    self._save(state)
                    return self._public(state)
            for a in areas.values():
                if haversine_m(a["lat"], a["lon"], lat, lon) < 200:
                    raise ValueError(f"這個位置和「{a['name']}」太近了")
            if len(areas) >= MAX_AREAS:
                raise ValueError(f"最多只能設定 {MAX_AREAS} 個關注區域，請先刪除一個")
            area_id = uuid.uuid4().hex[:8]
            areas[area_id] = {"id": area_id, "name": name, "lat": lat, "lon": lon, "seen": {}, "baseline_at": None}
            self._save(state)
            return self._public(state)

    def remove_area(self, area_id: str, name: str = "") -> dict[str, Any]:
        with self._lock:
            state = self._load()
            target_id = area_id if area_id in state["areas"] else None
            if target_id is None and name:
                for aid, a in state["areas"].items():
                    if a.get("name") == name:
                        target_id = aid
                        break
            if target_id is None:
                raise KeyError(area_id)
            state["areas"].pop(target_id)
            prune_shops(state, time.time())
            self._save(state)
            return self._public(state)

    # ---- Listing & scanning ----
    def get_new_shops(self, allow_scan: bool = True) -> dict[str, Any]:
        state = self._load(offline_ok=True)
        stale = time.time() - (state.get("last_scan") or 0) > SCAN_MIN_INTERVAL_SECONDS
        if allow_scan and stale and state["areas"] and config.GOOGLE_PLACES_API_KEY:
            return self.scan(min_interval=SCAN_MIN_INTERVAL_SECONDS)
        return self._public(state)

    def scan(self, min_interval: int = FORCED_SCAN_MIN_INTERVAL_SECONDS) -> dict[str, Any]:
        """Scan all watch areas unless one ran within min_interval. Never raises for API errors."""
        if not config.GOOGLE_PLACES_API_KEY:
            return self._public(self._load(offline_ok=True), scan_error="尚未設定 Google 地圖資料來源，無法偵測新店")
        with self._lock:
            try:
                state = self._load()
                now = time.time()
                if now - (state.get("last_scan") or 0) < min_interval:
                    return self._public(state)
                if not self._shared.claim(SCAN_CLAIM_SECONDS):
                    return self._public(state, scan_error="另一台主機正在掃描，稍後會看到結果")
                state = self._load()  # the other host may have just finished
                if now - (state.get("last_scan") or 0) < min_interval:
                    self._save(state, release=True)
                    return self._public(state)
            except SharedStateOffline as exc:
                # Without the shared copy both hosts could scan the same areas: don't spend anything
                return self._public(self._own_copy(), scan_error=str(exc))
            scan_error: Optional[str] = None
            for area in state["areas"].values():
                # Reserve the whole area's calls up front; skip (don't half-scan) if over budget
                spent = places_budget.reserve(SCAN_SKU_CALLS)
                if spent:
                    scan_error = f"{places_budget.exhausted_message(spent)}，新店掃描暫停"
                    break
                try:
                    found, text_hits = _fetch_area_places(area)
                    _note_closures(found)
                    apply_scan_results(state, area, found, text_hits, now)
                except Exception:
                    logger.warning("New-shop scan failed for area %s", area.get("id"), exc_info=True)
                    scan_error = "部分區域暫時無法掃描，稍後會再試"
            prune_shops(state, now)
            # On failure, retry in about an hour instead of on every app open
            state["last_scan"] = int(now) if scan_error is None else int(now - SCAN_MIN_INTERVAL_SECONDS + 3600)
            try:
                self._keep_area_edits(state)
                self._save(state, release=True)
            except SharedStateOffline:
                logger.warning("New-shop scan finished but the shared copy is unreachable")
                cache_store.set(STATE_CACHE_KEY, state, STATE_TTL_SECONDS)
            return self._public(state, scanned_now=True, scan_error=scan_error)


new_shop_service = NewShopService()
