"""Address and shop geocoding service (Google Places Text Search + free Photon/Nominatim fallback)."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import quote_plus

import requests

from backend.config import GOOGLE_PLACES_API_KEY, cache_store
from backend.geo import haversine_m
from backend.http_client import pooled_get, pooled_post
from backend.places_budget import PlacesBudgetExceeded, places_budget

logger = logging.getLogger(__name__)

PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
PHOTON_URL = "https://photon.komoot.io/api/"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSM_USER_AGENT = "tw-transit-food-pwa/1.0 (personal-taiwan-transit-tool)"
GEOCODE_CACHE_SECONDS = 86400
GEOCODE_NEGATIVE_CACHE_SECONDS = 900
# Google answers are also kept per query regardless of where the user is (places don't move);
# another bias cell reuses them when they include something near the user, instead of paying again
GEOCODE_ANY_BIAS_SECONDS = 7 * 86400

_nominatim_lock = threading.Lock()
_nominatim_last_call = 0.0
_geo_sf_guard = threading.Lock()
_geo_sf_locks: dict[str, threading.Lock] = {}


def _geo_lock(key: str) -> threading.Lock:
    with _geo_sf_guard:
        if len(_geo_sf_locks) > 512:
            idle = [k for k, lk in _geo_sf_locks.items() if k != key and not lk.locked()]
            for k in idle[: len(idle) // 2 or len(idle)]:
                _geo_sf_locks.pop(k, None)
        return _geo_sf_locks.setdefault(key, threading.Lock())


def normalize_tw_address(query: str) -> str:
    """Normalize compact Taiwan addresses into spaced tokens for OSM Nominatim."""
    q = (query or "").strip()
    if not q:
        return ""
    q = q.replace("台", "臺")
    q = re.sub(r"(市|縣|區|鄉|鎮|路|街|段|巷|弄|號|樓)", r"\1 ", q)
    return re.sub(r"\s+", " ", q).strip()


def _in_taiwan_bbox(lat: float, lon: float) -> bool:
    return 21.5 <= lat <= 26.5 and 118.0 <= lon <= 122.5


def _maps_url(name: str, address: str, lat: float, lon: float) -> str:
    q = f"{name} {address}".strip() or f"{lat},{lon}"
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}"


def _call_nominatim(q: str, limit: int) -> list[dict[str, Any]]:
    global _nominatim_last_call
    # Hold the pacing lock only while computing & recording the rate-limit slot, not during network I/O
    with _nominatim_lock:
        now = time.monotonic()
        wait = 1.05 - (now - _nominatim_last_call)
        if wait > 0:
            time.sleep(wait)
        _nominatim_last_call = time.monotonic()
    resp = pooled_get(
        requests,
        NOMINATIM_URL,
        params={
            "q": q,
            "format": "jsonv2",
            "countrycodes": "tw",
            "limit": limit,
            "accept-language": "zh-TW",
            "addressdetails": 1,
        },
        headers={"User-Agent": OSM_USER_AGENT},
        timeout=10,
    )
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            lat = float(row.get("lat"))
            lon = float(row.get("lon"))
        except (TypeError, ValueError):
            continue
        if not _in_taiwan_bbox(lat, lon):
            continue
        display_name = (row.get("display_name") or "").strip()
        name = (row.get("name") or "").strip() or display_name.split(",")[0].strip()
        out.append(
            {
                "type": "place",
                "name": name,
                "address": display_name,
                "lat": lat,
                "lon": lon,
                "place_id": None,
                "google_maps_url": _maps_url(name, display_name, lat, lon),
                "source": "nominatim",
            }
        )
    return out


def _call_photon(q: str, bias_lat: Optional[float], bias_lon: Optional[float], limit: int) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "q": q,
        "limit": max(limit, 8),
        "lat": bias_lat if bias_lat is not None else 25.04,
        "lon": bias_lon if bias_lon is not None else 121.52,
    }
    resp = pooled_get(requests, PHOTON_URL, params=params, headers={"User-Agent": OSM_USER_AGENT}, timeout=10)
    resp.raise_for_status()
    feats = (resp.json() or {}).get("features") or []
    out: list[dict[str, Any]] = []
    for f in feats:
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not _in_taiwan_bbox(lat, lon):
            continue
        props = f.get("properties") or {}
        cc = str(props.get("countrycode") or "").strip().upper()
        if cc and cc != "TW":
            continue
        country_blob = f"{props.get('country') or ''} {props.get('state') or ''} {props.get('city') or ''}"
        if any(bad in country_blob for bad in ("中国", "中國", "福建", "廈門", "厦门", "漳州", "泉州", "廣東", "广东", "浙江", "China")):
            continue
        name = (props.get("name") or props.get("street") or q).strip()
        addr_parts = [
            props.get("city") or props.get("county") or "",
            props.get("district") or "",
            props.get("street") or "",
            props.get("housenumber") or "",
        ]
        address = "".join(p for p in addr_parts if p).strip()
        out.append(
            {
                "type": "place",
                "name": name,
                "address": address,
                "lat": lat,
                "lon": lon,
                "place_id": None,
                "google_maps_url": _maps_url(name, address, lat, lon),
                "source": "photon",
            }
        )
    return out[:limit]


def _call_google_places_text(
    q: str, bias_lat: Optional[float], bias_lon: Optional[float], limit: int
) -> list[dict[str, Any]]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,places.location,places.googleMapsUri",
    }
    body: dict[str, Any] = {
        "textQuery": q,
        "languageCode": "zh-TW",
        "regionCode": "TW",
        "maxResultCount": min(limit, 10),
    }
    if bias_lat is not None and bias_lon is not None:
        body["locationBias"] = {
            "circle": {
                "center": {"latitude": bias_lat, "longitude": bias_lon},
                "radius": 5000.0,
            }
        }
    places_budget.require(1, sku="text_pro")  # ids, names, addresses, locations only
    resp = pooled_post(requests, PLACES_TEXT_URL, headers=headers, json=body, timeout=10)
    resp.raise_for_status()
    places = (resp.json() or {}).get("places") or []
    out: list[dict[str, Any]] = []
    for p in places:
        loc = p.get("location") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        if lat is None or lon is None:
            continue
        name = (p.get("displayName") or {}).get("text") or q
        address = p.get("formattedAddress") or ""
        out.append(
            {
                "type": "place",
                "name": name,
                "address": address,
                "lat": float(lat),
                "lon": float(lon),
                "place_id": p.get("id"),
                "google_maps_url": p.get("googleMapsUri") or _maps_url(name, address, float(lat), float(lon)),
                "source": "google_places",
            }
        )
    return out


# Greater Taipei: results farther than this from the user (or Taipei Main Station) are
# dropped when anything closer matched, so "西門町" doesn't also list a Tainan village.
FAR_RESULT_KM = 60.0
_TAIPEI_CENTER = (25.0478, 121.5170)


def _query_key(q: str) -> str:
    """'臺北  車站 ' / '台北車站' -> one cache key: 臺/台, case, spaces and trailing punctuation."""
    k = re.sub(r"\s+", "", q.replace("　", " ")).lower().replace("臺", "台")
    return k.rstrip("。.,，!！?？")


def _has_nearby(places: list[dict[str, Any]], bias_lat: Optional[float], bias_lon: Optional[float]) -> bool:
    lat, lon = (bias_lat, bias_lon) if bias_lat is not None and bias_lon is not None else _TAIPEI_CENTER
    return any(haversine_m(lat, lon, p["lat"], p["lon"]) <= FAR_RESULT_KM * 1000 for p in places)


def prefer_nearby(
    places: list[dict[str, Any]], bias_lat: Optional[float], bias_lon: Optional[float]
) -> list[dict[str, Any]]:
    lat, lon = (bias_lat, bias_lon) if bias_lat is not None and bias_lon is not None else _TAIPEI_CENTER
    near = [p for p in places if haversine_m(lat, lon, p["lat"], p["lon"]) <= FAR_RESULT_KM * 1000]
    return near or places


def search_address_or_shop(
    query: str,
    bias_lat: Optional[float] = None,
    bias_lon: Optional[float] = None,
    limit: int = 8,
    autocomplete: bool = False,
) -> dict[str, Any]:
    """Search Taiwan addresses or shop names using Places (if configured) or Photon+Nominatim.

    autocomplete=True is for as-you-type previews: it only uses Photon, which is free and
    built for autocomplete. Google Places is billed per call and Nominatim's usage policy
    forbids autocomplete, so both are reserved for explicit searches (button / Enter).
    """
    q = (query or "").strip()
    if len(q) < 2:
        return {"places": [], "source": "none"}

    bias_key = f"{round(bias_lat, 1)}:{round(bias_lon, 1)}" if (bias_lat is not None and bias_lon is not None) else "tw"

    if autocomplete:
        ac_key = f"geocode:ac:{bias_key}:{q.lower()}"
        cached = cache_store.get(ac_key)
        if isinstance(cached, dict):
            return {**cached, "places": prefer_nearby(cached.get("places") or [], bias_lat, bias_lon)}
        payload = {
            "places": prefer_nearby(_safe_photon(q, bias_lat, bias_lon, limit), bias_lat, bias_lon),
            "source": "photon_autocomplete",
        }
        if payload["places"]:
            cache_store.set(ac_key, payload, GEOCODE_CACHE_SECONDS)
        return payload

    qk = _query_key(q)
    cache_key = f"geocode:v4:{bias_key}:{qk}"
    any_key = f"geocode:v4:any:{qk}"
    cached = cache_store.get(cache_key)
    if isinstance(cached, dict):
        return {**cached, "places": prefer_nearby(cached.get("places") or [], bias_lat, bias_lon)}

    with _geo_lock(cache_key):
        cached = cache_store.get(cache_key)
        if isinstance(cached, dict):
            return {**cached, "places": prefer_nearby(cached.get("places") or [], bias_lat, bias_lon)}

        results: list[dict[str, Any]] = []
        source = "osm"

        shared = cache_store.get(any_key)
        if isinstance(shared, dict) and _has_nearby(shared.get("places") or [], bias_lat, bias_lon):
            payload = {**shared, "places": prefer_nearby(shared.get("places") or [], bias_lat, bias_lon)}
            cache_store.set(cache_key, payload, GEOCODE_CACHE_SECONDS)
            return payload

        if GOOGLE_PLACES_API_KEY:
            try:
                results = _call_google_places_text(q, bias_lat, bias_lon, limit)
                source = "google_places"
            except PlacesBudgetExceeded:
                logger.info("Places budget spent; geocoding with free OSM sources")
            except Exception:
                logger.exception("Google Places text geocode failed")

        if not results:
            seen: set[tuple[str, int, int]] = set()
            merged: list[dict[str, Any]] = []
            for item in _safe_photon(q, bias_lat, bias_lon, limit) + _safe_nominatim(q, limit):
                key = (item["name"], round(item["lat"] * 2000), round(item["lon"] * 2000))
                if key not in seen:
                    seen.add(key)
                    merged.append(item)
            if not merged:
                norm_q = normalize_tw_address(q)
                if norm_q and norm_q != q:
                    for item in _safe_nominatim(norm_q, limit):
                        key = (item["name"], round(item["lat"] * 2000), round(item["lon"] * 2000))
                        if key not in seen:
                            seen.add(key)
                            merged.append(item)
            results = merged[:limit]
            source = "osm_free"

        results = prefer_nearby(results, bias_lat, bias_lon)
        # Deduplicate same-name places within ~550m (e.g. Photon + Nominatim returning two identical entries)
        deduped: list[dict[str, Any]] = []
        for item in results:
            norm_n = (item.get("name") or "").strip().lower().replace("臺", "台").replace(" ", "")
            is_dup = False
            for kept in deduped:
                kept_n = (kept.get("name") or "").strip().lower().replace("臺", "台").replace(" ", "")
                if norm_n == kept_n and haversine_m(item["lat"], item["lon"], kept["lat"], kept["lon"]) <= 550.0:
                    is_dup = True
                    break
            if not is_dup:
                deduped.append(item)
        results = deduped[:limit]
        payload = {"places": results, "source": source}
        if results:
            cache_store.set(cache_key, payload, GEOCODE_CACHE_SECONDS)
            if source == "google_places":
                cache_store.set(any_key, payload, GEOCODE_ANY_BIAS_SECONDS)
        else:
            cache_store.set(cache_key, payload, GEOCODE_NEGATIVE_CACHE_SECONDS)
        return payload


def _safe_photon(
    q: str, bias_lat: Optional[float], bias_lon: Optional[float], limit: int
) -> list[dict[str, Any]]:
    try:
        return _call_photon(q, bias_lat, bias_lon, limit)
    except Exception:
        logger.warning("Photon geocode failed for query")
        return []


def _safe_nominatim(q: str, limit: int) -> list[dict[str, Any]]:
    try:
        return _call_nominatim(q, limit)
    except Exception:
        logger.warning("Nominatim geocode failed for query")
        return []
