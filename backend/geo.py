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
