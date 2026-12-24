"""Nationwide Taiwan city bus real-time stops & ETAs via TDX spatial APIs (for outside Greater Taipei & borders)."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from backend.config import cache_store
from backend.geo import estimate_walk_minutes, haversine_m, strip_direction_hint, with_next_stop
from backend.services.bus_service import format_eta
from backend.services.tdx_service import TdxRateLimitError, tdx_service
from backend.services.transit_timetable import transit_timetables

logger = logging.getLogger(__name__)

TDX_NEARBY_STOPS_URL = "https://tdx.transportdata.tw/api/advanced/v2/Bus/Stop/NearBy"
TDX_NEARBY_ETA_URL = "https://tdx.transportdata.tw/api/advanced/v2/Bus/EstimatedTimeOfArrival/NearBy"
TDX_CITY_ROUTES_URL = "https://tdx.transportdata.tw/api/basic/v2/Bus/Route/City/{city}"
ETA_CACHE_TTL_SEC = 25.0
ETA_STALE_DISK_TTL_SEC = 1800  # Keep last known ETA for 30 min as rate-limit fallback
STOPS_DISK_TTL_SEC = 24 * 3600  # Static stop positions cached 24h -> saves 50% of TDX quota!
ROUTES_DISK_TTL_SEC = 24 * 3600  # Static route headsigns cached 24h per city -> adds "往 XX"

# TDX 3-letter StopUID/RouteUID prefix -> TDX City API path name
TDX_PREFIX_TO_CITY: dict[str, str] = {
    "KEE": "Keelung",
    "TAO": "Taoyuan",
    "HSZ": "Hsinchu",
    "HSQ": "HsinchuCounty",
    "MIA": "MiaoliCounty",
    "TXG": "Taichung",
    "CHA": "ChanghuaCounty",
    "NAN": "NantouCounty",
    "YUN": "YunlinCounty",
    "CYI": "Chiayi",
    "CYQ": "ChiayiCounty",
    "TNN": "Tainan",
    "KHH": "Kaohsiung",
    "PIF": "PingtungCounty",
    "ILA": "YilanCounty",
    "HUA": "HualienCounty",
    "TTT": "TaitungCounty",
    "KIN": "KinmenCounty",
    "PEN": "PenghuCounty",
    "LIE": "LienchiangCounty",
}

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
    """On-demand TDX spatial bus lookup for all 20 Taiwan counties/cities & Taipei border areas."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # ck -> (fetched_at, expires_at, poles)
        self._cache: dict[str, tuple[float, float, list[dict[str, Any]]]] = {}
        # city_prefix -> (expires_at, {RouteUID: (dep_zh, dest_zh)})
        self._route_headsigns: dict[str, tuple[float, dict[str, tuple[str, str]]]] = {}

    def _get_city_route_headsigns(self, prefix: str) -> dict[str, tuple[str, str]]:
        """Fetch & cache route departure/destination stop names per city for 24h to render '往 XX'."""
        code = (prefix or "").strip().upper()[:3]
        city_name = TDX_PREFIX_TO_CITY.get(code)
        if not city_name:
            return {}
        now = time.time()
        with self._lock:
            hit = self._route_headsigns.get(code)
            if hit and now < hit[0]:
                return hit[1]
        disk_key = f"twbus_routes:v1:{code}"
        cached = cache_store.get(disk_key)
        if isinstance(cached, dict) and cached:
            parsed = {str(k): (str(v[0]), str(v[1])) for k, v in cached.items() if isinstance(v, (list, tuple)) and len(v) >= 2}
            with self._lock:
                self._route_headsigns[code] = (now + 3600, parsed)
            return parsed

        try:
            rows = tdx_service.request_json(
                TDX_CITY_ROUTES_URL.format(city=city_name),
                params={"$select": "RouteUID,DepartureStopNameZh,DestinationStopNameZh"},
                timeout=10,
                priority=1,
                max_wait=1.5,
            ) or []
            mapping: dict[str, tuple[str, str]] = {}
            for r in rows:
                ruid = str(r.get("RouteUID") or "").strip()
                dep = str(r.get("DepartureStopNameZh") or "").strip()
                dest = str(r.get("DestinationStopNameZh") or "").strip()
                if ruid and (dep or dest):
                    mapping[ruid] = (dep, dest)
            if mapping:
                with self._lock:
                    self._route_headsigns[code] = (now + ROUTES_DISK_TTL_SEC, mapping)
                try:
                    cache_store.set(disk_key, {k: [v[0], v[1]] for k, v in mapping.items()}, ROUTES_DISK_TTL_SEC)
                except Exception:
                    pass
            return mapping
        except Exception as exc:
            logger.debug("City route headsigns skipped for %s: %s", code, exc)
            # Short negative cache so we don't keep retrying under rate limit
            with self._lock:
                self._route_headsigns[code] = (now + 60.0, {})
            return {}

    def _get_nearby_stops_cached(self, lat: float, lon: float, rad: int) -> dict[str, dict[str, Any]]:
        """Cache static stop metadata for 24h per ~200m grid cell so live refreshes only make 1 TDX call."""
        glat = round(lat * 500) / 500
        glon = round(lon * 500) / 500
        disk_key = f"twbus_stops:v1:{glat:.3f}:{glon:.3f}:{rad}"
        cached = cache_store.get(disk_key)
        if isinstance(cached, dict) and cached:
            return cached

        spatial = f"nearby({glat:.5f},{glon:.5f},{min(800, rad + 120)})"
        stops_raw = tdx_service.request_json(
            TDX_NEARBY_STOPS_URL,
            params={"$spatialFilter": spatial, "$top": 120},
            timeout=10,
            priority=0,
            max_wait=10.0,
        ) or []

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
                "address": strip_direction_hint(str(s.get("StopAddress") or "").strip()),
                "bearing": str(s.get("Bearing") or "").strip().upper(),
                "authority": str(s.get("AuthorityID") or "TW").strip(),
            }
        if stop_meta:
            try:
                cache_store.set(disk_key, stop_meta, STOPS_DISK_TTL_SEC)
            except Exception:
                pass
        return stop_meta

    def _stale_fallback(
        self,
        ck: str,
        mem_hit: Optional[tuple[float, float, list[dict[str, Any]]]],
        limit: int,
        base_msg: str,
    ) -> tuple[list[dict[str, Any]], str]:
        now = time.time()
        if mem_hit and mem_hit[2]:
            mins = max(1, round((now - mem_hit[0]) / 60))
            return mem_hit[2][:limit], f"{base_msg}（目前顯示約 {mins} 分鐘前的資料）"
        disk = cache_store.get(f"twbus_stale:{ck}")
        if isinstance(disk, dict) and isinstance(disk.get("poles"), list) and disk["poles"]:
            ts = float(disk.get("ts") or now)
            mins = max(1, round((now - ts) / 60))
            return disk["poles"][:limit], f"{base_msg}（目前顯示約 {mins} 分鐘前的資料）"
        return [], base_msg

    def get_nearby_with_status(
        self, lat: float, lon: float, radius_m: float = 450.0, limit: int = 18
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        """Return (poles, warning_message) with stale-cache fallback on TDX 429 rate limits."""
        if not tdx_service.is_configured:
            return [], None

        rad = int(max(150, min(float(radius_m), 800)))
        ck = f"twbus:{round(lat, 3)}:{round(lon, 3)}:{rad}"
        now = time.time()
        with self._lock:
            hit = self._cache.get(ck)
            if hit and now < hit[1]:
                return hit[2][:limit], None

        try:
            stop_meta = self._get_nearby_stops_cached(lat, lon, rad)
            spatial = f"nearby({lat:.5f},{lon:.5f},{rad})"
            eta_raw = tdx_service.request_json(
                TDX_NEARBY_ETA_URL,
                params={"$spatialFilter": spatial, "$top": 200},
                timeout=10,
                priority=0,
                max_wait=12.0,
            ) or []
        except TdxRateLimitError:
            logger.warning("Nationwide TDX bus rate-limited")
            return self._stale_fallback(ck, hit, limit, "查詢太頻繁，稍等一下")
        except Exception as exc:
            logger.warning("Nationwide TDX bus lookup failed: %s", exc)
            return self._stale_fallback(ck, hit, limit, "外縣市公車即時資料暫時無法取得，請稍後再試")

        # Resolve route headsigns ("往 XX") per observed city prefix (cached 24h; never blocks ETA)
        observed_prefixes = {
            str(row.get("RouteUID") or "")[:3].upper()
            for row in eta_raw
            if str(row.get("RouteUID") or "")[:3].upper() in TDX_PREFIX_TO_CITY
        }
        headsign_map: dict[str, tuple[str, str]] = {}
        for pfx in sorted(observed_prefixes)[:2]:
            headsign_map.update(self._get_city_route_headsigns(pfx))

        poles_map: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        for row in eta_raw:
            uid = str(row.get("StopUID") or "").strip()
            meta = stop_meta.get(uid)
            if not meta:
                continue
            rname = (row.get("RouteName") or {}).get("Zh_tw", "").strip()
            sub_name = (row.get("SubRouteName") or {}).get("Zh_tw", "").strip()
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
                for existing in pole["routes"]:
                    if existing["route_key"] == f"TDX:{ruid}" and existing["go_back"] == direction:
                        if eta["sort_key"] < existing["eta"]["sort_key"]:
                            existing["eta"] = eta
                            if plate:
                                existing["approaching_bus"] = {"bus_id": plate}
                        break
                continue

            pole["_seen_routes"].add(r_dedup)
            hs = headsign_map.get(ruid)
            target_term = (hs[1] if direction == "0" else hs[0]) if hs else ""
            if target_term:
                dir_text = target_term
            else:
                dir_text = "去程" if direction == "0" else "返程"
                if sub_name and sub_name != rname:
                    dir_text = f"{sub_name}（{dir_text}）"
                elif meta["bearing"] in BEARING_TO_COMPASS:
                    dir_text = f"{BEARING_TO_COMPASS[meta['bearing']]['label']}（{dir_text}）"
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
            for r in pole["routes"]:
                table = transit_timetables.city(TDX_PREFIX_TO_CITY.get(r["route_key"][4:7].upper(), ""))
                check = table.side_check(r["route_key"][4:], int(r["go_back"]), r["stop_key"][4:]) if table else None
                if check:
                    r["next_stops"] = [check["next"]]
                    r["_wrong"] = check["wrong_next"]
            names = [r["next_stops"][0] for r in pole["routes"] if r.get("next_stops")]
            wrong = next((w for w in (r.pop("_wrong", "") for r in list(pole["routes"])) if w), "")
            if names:
                pole["compass"] = with_next_stop(pole["compass"], names, wrong)
            pole["routes"].sort(key=lambda r: (r["eta"]["sort_key"], r["route_name"]))
            top_names = "、".join(r["route_name"] for r in pole["routes"][:4])
            pole["summary"] = f"經過：{top_names}" if top_names else ""
            out.append(pole)
        out.sort(key=lambda p: (p["distance_m"], p["name"]))

        with self._lock:
            if len(self._cache) > 100:
                self._cache.clear()
            self._cache[ck] = (now, now + ETA_CACHE_TTL_SEC, out)
        if out:
            try:
                cache_store.set(f"twbus_stale:{ck}", {"ts": now, "poles": out}, ETA_STALE_DISK_TTL_SEC)
            except Exception:
                pass
        return out[:limit], None

    def get_nearby_physical_stops(
        self, lat: float, lon: float, radius_m: float = 450.0, limit: int = 18
    ) -> list[dict[str, Any]]:
        poles, _ = self.get_nearby_with_status(lat, lon, radius_m=radius_m, limit=limit)
        return poles


tw_bus_service = NationwideBusService()
