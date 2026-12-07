"""Real walking distance / time via the free FOSSGIS OSRM foot-routing service.

One "table" request returns walking distance and duration from the user to up to
MAX_DESTINATIONS places at once (no API key, no cost). Results are cached; if the
service is slow or down, callers keep the straight-line estimate instead.
Usage policy: https://routing.openstreetmap.de/about.html (fair use; we cache and
make at most one request per search).
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import Any, Optional

import requests

from backend.config import cache_store
from backend.http_client import pooled_get

logger = logging.getLogger(__name__)

OSRM_FOOT_TABLE_URL = "https://routing.openstreetmap.de/routed-foot/table/v1/foot/{coords}"
USER_AGENT = "tw-transit-food-pwa/1.0 (personal-taiwan-transit-tool)"
TIMEOUT = (3, 4)  # (connect, read) seconds: a slow answer is worse than the estimate
MAX_DESTINATIONS = 50
CACHE_SECONDS = 24 * 3600
COOLDOWN_SECONDS = 300  # after a failure, skip the service for a while
# WALKING_ROUTES=0 turns real routes off (straight-line estimates only). Off by default
# under TESTING=1 so the test suite never calls the public routing server.
ENABLED = os.getenv("WALKING_ROUTES", "0" if os.getenv("TESTING") == "1" else "1") == "1"

_down_until = 0.0
_lock = threading.Lock()


def _origin_key(o_lat: float, o_lon: float) -> str:
    # ~10 m origin buckets so small GPS jitter still hits the cache; one entry holds every
    # destination seen from there (one cache read + one write per search, not one per shop)
    return f"walk2:{o_lat:.4f},{o_lon:.4f}"


def _dest_key(d_lat: float, d_lon: float) -> str:
    return f"{d_lat:.5f},{d_lon:.5f}"


MAX_PER_ORIGIN = 300


def walking_routes(
    origin_lat: float, origin_lon: float, destinations: list[tuple[float, float]]
) -> list[Optional[tuple[int, int]]]:
    """[(walk_metres, walk_seconds) or None] for each destination, in order."""
    global _down_until
    results: list[Optional[tuple[int, int]]] = [None] * len(destinations)
    if not ENABLED:
        return results
    missing: list[int] = []
    origin_key = _origin_key(origin_lat, origin_lon)
    known = cache_store.get(origin_key)
    known = dict(known) if isinstance(known, dict) else {}
    for i, (d_lat, d_lon) in enumerate(destinations):
        hit = known.get(_dest_key(d_lat, d_lon))
        if isinstance(hit, list) and len(hit) == 2:
            results[i] = (int(hit[0]), int(hit[1]))
        else:
            missing.append(i)

    if not missing or time.time() < _down_until:
        return results

    added = 0
    for start in range(0, len(missing), MAX_DESTINATIONS):
        chunk = missing[start : start + MAX_DESTINATIONS]
        coords = ";".join(
            [f"{origin_lon:.6f},{origin_lat:.6f}"]
            + [f"{destinations[i][1]:.6f},{destinations[i][0]:.6f}" for i in chunk]
        )
        try:
            resp = pooled_get(
                requests,
                OSRM_FOOT_TABLE_URL.format(coords=coords),
                params={"sources": "0", "annotations": "distance,duration"},
                headers={"User-Agent": USER_AGENT},
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
            if data.get("code") != "Ok":
                raise RuntimeError(f"OSRM code {data.get('code')}")
            dists = (data.get("distances") or [[]])[0]
            durs = (data.get("durations") or [[]])[0]
        except Exception:
            logger.warning("Walking-route service unavailable; using straight-line estimates", exc_info=True)
            with _lock:
                _down_until = time.time() + COOLDOWN_SECONDS
            break

        for j, i in enumerate(chunk, start=1):  # column 0 is the origin itself
            d = dists[j] if j < len(dists) else None
            s = durs[j] if j < len(durs) else None
            if d is None or s is None or not math.isfinite(d) or not math.isfinite(s):
                continue  # unreachable on foot data: leave the estimate
            results[i] = (round(d), round(s))
            known[_dest_key(*destinations[i])] = [round(d), round(s)]
            added += 1
    if added:
        if len(known) > MAX_PER_ORIGIN:
            known = dict(list(known.items())[-MAX_PER_ORIGIN:])
        cache_store.set(origin_key, known, CACHE_SECONDS)
    return results


def attach_walking(places: list[dict[str, Any]], origin_lat: float, origin_lon: float) -> list[dict[str, Any]]:
    """Add walk_m / walk_min / walk_source ("route" | "estimate") to each place."""
    routes = walking_routes(origin_lat, origin_lon, [(p["lat"], p["lon"]) for p in places])
    out = []
    for p, r in zip(places, routes):
        if r is None:
            out.append({**p, "walk_m": None, "walk_source": "estimate"})
        else:
            metres, seconds = r
            out.append({**p, "walk_m": metres, "walk_min": max(1, math.ceil(seconds / 60)), "walk_source": "route"})
    return out
