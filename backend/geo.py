"""Geospatial, compass bearing, and walking time helpers."""

from __future__ import annotations

import math
import re
from typing import Optional

EARTH_RADIUS_M = 6371000.0

COMPASS_SECTORS = [
    ("北", "往北", "↑"),
    ("東北", "往東北", "↗"),
    ("東", "往東", "→"),
    ("東南", "往東南", "↘"),
    ("南", "往南", "↓"),
    ("西南", "往西南", "↙"),
    ("西", "往西", "←"),
    ("西北", "往西北", "↖"),
]

_ADDR_DIR_PATTERNS: list[tuple[str, float]] = [
    ("向東北", 45.0),
    ("向東南", 135.0),
    ("向西南", 225.0),
    ("向西北", 315.0),
    ("往東北", 45.0),
    ("往東南", 135.0),
    ("往西南", 225.0),
    ("往西北", 315.0),
    ("向北", 0.0),
    ("往北", 0.0),
    ("向東", 90.0),
    ("往東", 90.0),
    ("向南", 180.0),
    ("往南", 180.0),
    ("向西", 270.0),
    ("往西", 270.0),
]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute initial compass bearing in degrees [0, 360) from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lam = math.radians(lon2 - lon1)
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    deg = math.degrees(math.atan2(y, x))
    return (deg + 360.0) % 360.0


def bearing_to_zh(deg: Optional[float]) -> dict[str, object]:
    """Convert azimuth degrees into Traditional Chinese 8-point compass metadata."""
    if deg is None:
        return {"label": "方向待確認", "short": "?", "arrow": "•", "deg": None}
    norm = (float(deg) + 360.0) % 360.0
    idx = int((norm + 22.5) // 45.0) % 8
    short, label, arrow = COMPASS_SECTORS[idx]
    return {"label": label, "short": short, "arrow": arrow, "deg": round(norm)}


# Straight distance between two bus stops -> minutes including the stop. Medians of the official arrival
# predictions on ~42,000 Taipei / New Taipei stop pairs (weekday, 9 a.m.): long gaps are fast roads.
_BUS_HOP = ((0.0, 0.4), (150.0, 0.8), (250.0, 1.0), (375.0, 1.4), (575.0, 1.8), (900.0, 2.5), (1350.0, 3.2), (2000.0, 4.5), (3250.0, 5.9), (5500.0, 8.4))


def bus_hop_min(gap_m: float) -> float:
    """Typical minutes for a city bus to reach the next stop."""
    for (m0, t0), (m1, t1) in zip(_BUS_HOP, _BUS_HOP[1:]):
        if gap_m <= m1:
            return t0 + (t1 - t0) * (gap_m - m0) / (m1 - m0)
    return _BUS_HOP[-1][1] + (gap_m - _BUS_HOP[-1][0]) / 900.0


def with_next_stop(
    compass: dict[str, object], names: list[str], wrong_next: str = ""
) -> dict[str, object]:
    """Name a stop's side by the next stop: riders can check that on the sign, unlike 往西.

    names: the next stop of each route there. wrong_next: the next stop on the other side of the road.
    """
    counts: dict[str, int] = {}
    for n in names:
        if n:
            counts[n] = counts.get(n, 0) + 1
    top = sorted(counts, key=lambda n: -counts[n])
    if not top:
        return {**compass, "label": "終點站", "short": "終點站"}
    text = top[0] if counts[top[0]] >= 0.6 * sum(counts.values()) else "／".join(top[:2])
    out = {**compass, "label": f"下一站 {text}", "short": f"下一站 {text}", "next": text}
    # A stop name served from both sides cannot tell them apart
    if wrong_next and not counts.keys() & set(wrong_next.split("／")):
        out["wrong_next"] = wrong_next
    return out


def strip_direction_hint(address: str) -> str:
    """'中央路四段60-3號(向南)' -> '中央路四段60-3號'"""
    return re.sub(r"\s*[（(]\s*[向往][東西南北]{1,2}\s*[)）]", "", address or "")


def angular_diff(a: float, b: float) -> float:
    """Return smallest difference in degrees [0, 180] between two bearings."""
    diff = abs((a - b + 180.0) % 360.0 - 180.0)
    return min(diff, 360.0 - diff)


# Distances here are straight lines; real city walks go around blocks and wait at crossings.
WALK_DETOUR_FACTOR = 1.25
WALK_SPEED_M_PER_MIN = 75.0


def estimate_walk_minutes(distance_m: float) -> int:
    """Estimate walking minutes from a straight-line distance (detour x1.25, ~75 m/min, min 1)."""
    if distance_m <= 40:
        return 1
    return max(1, math.ceil(distance_m * WALK_DETOUR_FACTOR / WALK_SPEED_M_PER_MIN))


def extract_address_direction_hint(address: str) -> Optional[float]:
    """Extract compass bearing hint from official stop address like '(向南)'."""
    if not address:
        return None
    cleaned = re.sub(r"\s+", "", address)
    for token, deg in _ADDR_DIR_PATTERNS:
        if token in cleaned:
            return deg
    return None
