"""Nationwide Taiwan city bus real-time stops & ETAs via TDX spatial APIs (for outside Greater Taipei)."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from backend.geo import estimate_walk_minutes, haversine_m
from backend.services.bus_service import format_eta
from backend.services.tdx_service import tdx_service

logger = logging.getLogger(__name__)

TDX_NEARBY_STOPS_URL = "https://tdx.transportdata.tw/api/advanced/v2/Bus/Stop/NearBy"
TDX_NEARBY_ETA_URL = "https://tdx.transportdata.tw/api/advanced/v2/Bus/EstimatedTimeOfArrival/NearBy"
CACHE_TTL_SEC = 25.0

BEARING_TO_COMPASS: dict[str, dict[str, str]] = {
    "N": {"label": "往北", "short": "北", "arrow": "↑"},
    "S": {"label": "往南", "short": "南", "arrow": "↓"},
    "E": {"label": "往東", "short": "東", "arrow": "→"},
    "W": {"label": "往西", "short": "西", "arrow": "←"},
    "NE": {"label": "往東北", "short": "東北", "arrow": "↗"},
    "NW": {"label": "往西北", "short": "西北", "arrow": "↖"},
    "SE": {"label": "往東南", "short": "東南", "arrow": "↘"},
    "SW": {"label": "往西南", "short": "西南", "arrow": "↙"},
}


def _tdx_status_to_eta(row: dict[str, Any]) -> dict[str, Any]:
    """Convert TDX StopStatus + EstimateTime into the same ETA dict format used by bus_service."""
    status = row.get("StopStatus")
    est = row.get("EstimateTime")
    if status == 1:
        return format_eta(-1)  # 尚未發車
    if status == 2:
        return format_eta(-2)  # 交管不停靠
    if status == 3:
        return format_eta(-3)  # 末班車已過
    if status == 4:
        return format_eta(-4)  # 今日未營運
    if est is None:
        return format_eta(None)
    try:
        return format_eta(int(float(est)))
    except (TypeError, ValueError):
        return format_eta(None)


class NationwideBusService:
    """On-demand TDX spatial bus lookup for all 20 Taiwan counties/cities outside Greater Taipei."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def get_nearby_physical_stops(
        self, lat: float, lon: float, radius_m: float = 450.0, limit: int = 18
    ) -> list[dict[str, Any]]:
        if not tdx_service.is_configured:
            return []

        rad = int(max(150, min(float(radius_m), 800)))
        ck = f"twbus:{round(lat, 3)}:{round(lon, 3)}:{rad}"
        now = time.time()
        with self._lock:
            hit = self._cache.get(ck)
            if hit and now < hit[0]:
                return hit[1][:limit]

        try:
            token = tdx_service._get_access_token()
            hdr = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            spatial = f"nearby({lat:.5f},{lon:.5f},{rad})"

            r_stops = requests.get(
                TDX_NEARBY_STOPS_URL,
                params={"$spatialFilter": spatial, "$top": 120, "$format": "JSON"},
                headers=hdr,
                timeout=10,
            )
            r_stops.raise_for_status()
            stops_raw = r_stops.json() or []

            r_eta = requests.get(
                TDX_NEARBY_ETA_URL,
                params={"$spatialFilter": spatial, "$top": 200, "$format": "JSON"},
                headers=hdr,
                timeout=10,
            )
            r_eta.raise_for_status()
            eta_raw = r_eta.json() or []
        except Exception as exc:
            logger.warning("Nationwide TDX bus lookup failed: %s", exc)
            return hit[1][:limit] if hit else []

        # Index stop metadata by StopUID
        stop_meta: dict[str, dict[str, Any]] = {}
        for s in stops_raw:
            uid = str(s.get("StopUID") or "").strip()
            pos = s.get("StopPosition") or {}
            slat, slon = pos.get("PositionLat"), pos.get("PositionLon")
            if not uid or slat is None or slon is None:
                continue
            stop_meta[uid] = {
                "stop_uid": uid,
                "name": (s.get("StopName") or {}).get("Zh_tw", "").strip() or uid,
                "lat": float(slat),
                "lon": float(slon),
                "address": str(s.get("StopAddress") or "").strip(),
                "bearing": str(s.get("Bearing") or "").strip().upper(),
                "authority": str(s.get("AuthorityID") or "TW").strip(),
            }

        # Group routes into physical poles (name + bearing + ~35m cluster)
        poles_map: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        for row in eta_raw:
            uid = str(row.get("StopUID") or "").strip()
            meta = stop_meta.get(uid)
            if not meta:
                continue
            rname = (row.get("RouteName") or {}).get("Zh_tw", "").strip()
            ruid = str(row.get("RouteUID") or rname).strip()
            if not rname:
                continue
            direction = str(row.get("Direction") if row.get("Direction") is not None else "0")
            plate = str(row.get("PlateNumb") or "").strip()
            if plate in ("-1", "0"):
                plate = ""

            key = (meta["name"], meta["bearing"], round(meta["lat"] * 2500), round(meta["lon"] * 2500))
            pole = poles_map.get(key)
            if pole is None:
                dist_m = round(haversine_m(lat, lon, meta["lat"], meta["lon"]))
                compass = BEARING_TO_COMPASS.get(meta["bearing"], {"label": "附近站牌", "short": "站", "arrow": "•"})
                pole = {
                    "pole_id": f"TW:{uid}",
                    "city": meta["authority"],
                    "name": meta["name"],
                    "address": meta["address"],
                    "lat": meta["lat"],
                    "lon": meta["lon"],
                    "distance_m": dist_m,
                    "walk_min": estimate_walk_minutes(dist_m),
                    "compass": compass,
                    "summary": "",
                    "routes": [],
                    "_seen_routes": set(),
                }
                poles_map[key] = pole

            r_dedup = (ruid, direction)
            eta = _tdx_status_to_eta(row)
            if r_dedup in pole["_seen_routes"]:
                # Keep sooner ETA if duplicate sub-route entry
                for existing in pole["routes"]:
                    if existing["route_key"] == f"TDX:{ruid}" and existing["go_back"] == direction:
                        if eta["sort_key"] < existing["eta"]["sort_key"]:
                            existing["eta"] = eta
                            if plate:
                                existing["approaching_bus"] = {"bus_id": plate}
                        break
                continue

            pole["_seen_routes"].add(r_dedup)
            dir_text = "去程" if direction == "0" else "返程"
            pole["routes"].append(
                {
                    "route_key": f"TDX:{ruid}",
                    "route_name": rname,
                    "go_back": direction,
                    "headsign": dir_text,
                    "stop_key": f"TDX:{uid}",
                    "eta": eta,
                    "approaching_bus": {"bus_id": plate} if plate else None,
                    "nationwide": True,
                }
            )

        out: list[dict[str, Any]] = []
        for pole in poles_map.values():
            pole.pop("_seen_routes", None)
            pole["routes"].sort(key=lambda r: (r["eta"]["sort_key"], r["route_name"]))
            top_names = "、".join(r["route_name"] for r in pole["routes"][:4])
            pole["summary"] = f"經過：{top_names}" if top_names else ""
            out.append(pole)
        out.sort(key=lambda p: (p["distance_m"], p["name"]))

        with self._lock:
            if len(self._cache) > 100:
                self._cache.clear()
            self._cache[ck] = (now + CACHE_TTL_SEC, out)
        return out[:limit]


tw_bus_service = NationwideBusService()
