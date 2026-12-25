"""In-city transit planning outside Greater Taipei (Taoyuan, Taichung, Tainan, Kaohsiung).

Static data, downloaded at most about once a day per city and kept on local disk:
  * TDX ``Bus/StopOfRoute/City/{City}`` -> compact route stop sequences (one TDX call per city).
  * Metro / light-rail stations and official hop seconds come from ``backend/data`` (no TDX).

At planning time no static TDX call is made; only the origin's live bus ETAs come from
``tw_bus_service`` (the same nearby query the bus page uses, cached 25 s).

This module only finds candidate rides; ``planner_service`` turns them into plans so the
plans share the Greater Taipei ranking, wait-time and diversity rules.
"""

from __future__ import annotations

import gzip
import heapq
import json
import logging
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from backend.config import LOCAL_CACHE_DIR
from backend.geo import bearing_to_zh, bus_hop_min, estimate_walk_minutes, haversine_m, initial_bearing, with_next_stop
from backend.services.mrt_service import LINE_COLORS, code_order, mrt_service
from backend.services.tdx_service import TdxRateLimitError, tdx_service
from backend.services.transit_timetable import transit_timetables
from backend.services.tw_bus_service import TDX_PREFIX_TO_CITY

logger = logging.getLogger(__name__)

TDX_STOP_OF_ROUTE_URL = "https://tdx.transportdata.tw/api/basic/v2/Bus/StopOfRoute/City/{city}"
INDEX_VERSION = 1
INDEX_FRESH_SEC = 20 * 3600  # refresh roughly once a day
INDEX_MAX_STALE_SEC = 14 * 86400  # still usable when TDX is unreachable
FETCH_RETRY_SEC = 15 * 60  # after a failed download, don't retry this city for a while
RATE_LIMIT_RETRY_SEC = 60  # ...but TDX's 5-per-minute limit clears within a minute

# (min_lat, min_lon, max_lat, max_lon) boxes; overlaps are resolved by which city's
# bus stops actually serve both ends. Add a city here (plus its metro systems) to extend.
CITY_CONFIGS: dict[str, dict[str, Any]] = {
    "TAO": {
        "tdx": "Taoyuan",
        "name": "桃園",
        "boxes": [(24.85, 121.05, 25.13, 121.47), (24.60, 121.20, 24.85, 121.47)],
        "metro": ("TYMC",),
        "taipei_border": True,
    },
    "TXG": {
        "tdx": "Taichung",
        "name": "台中",
        "boxes": [(24.10, 120.45, 24.45, 121.00), (23.99, 120.60, 24.10, 121.00)],
        "metro": ("TMRT",),
    },
    "TNN": {
        "tdx": "Tainan",
        "name": "台南",
        "boxes": [(22.88, 120.02, 23.42, 120.66)],
        "metro": (),
    },
    "KHH": {
        "tdx": "Kaohsiung",
        "name": "高雄",
        "boxes": [(22.46, 120.17, 22.93, 120.75), (22.93, 120.42, 23.10, 120.75)],
        "metro": ("KRTC", "KLRT"),
    },
    # Bus-only cities / counties (TDX City bus). Boxes may overlap a neighbour's: detect_city
    # picks the one with more stops near both ends. Data is downloaded only the first time a
    # trip inside that city is planned (1 TDX call per city per day).
    "KEE": {"tdx": "Keelung", "name": "基隆", "boxes": [(25.05, 121.62, 25.20, 121.80)], "metro": (), "taipei_border": True, "secondary": True},
    "HSZ": {"tdx": "Hsinchu", "name": "新竹市", "boxes": [(24.72, 120.88, 24.86, 121.03)], "metro": (), "secondary": True},
    "HSQ": {"tdx": "HsinchuCounty", "name": "新竹縣", "boxes": [(24.45, 120.95, 24.96, 121.45)], "metro": (), "secondary": True},
    "MIA": {"tdx": "MiaoliCounty", "name": "苗栗", "boxes": [(24.25, 120.62, 24.72, 121.25)], "metro": (), "secondary": True},
    "CHA": {"tdx": "ChanghuaCounty", "name": "彰化", "boxes": [(23.78, 120.30, 24.20, 120.72)], "metro": (), "secondary": True},
    "NAN": {"tdx": "NantouCounty", "name": "南投", "boxes": [(23.45, 120.62, 24.25, 121.35)], "metro": (), "secondary": True},
    "YUN": {"tdx": "YunlinCounty", "name": "雲林", "boxes": [(23.50, 120.10, 23.85, 120.72)], "metro": (), "secondary": True},
    "CYI": {"tdx": "Chiayi", "name": "嘉義市", "boxes": [(23.43, 120.39, 23.52, 120.50)], "metro": (), "secondary": True},
    "CYQ": {"tdx": "ChiayiCounty", "name": "嘉義縣", "boxes": [(23.20, 120.10, 23.62, 120.95)], "metro": (), "secondary": True},
    "PIF": {"tdx": "PingtungCounty", "name": "屏東", "boxes": [(21.89, 120.42, 22.88, 120.92)], "metro": (), "secondary": True},
    "ILA": {"tdx": "YilanCounty", "name": "宜蘭", "boxes": [(24.30, 121.30, 24.98, 121.95)], "metro": (), "secondary": True},
    "HUA": {"tdx": "HualienCounty", "name": "花蓮", "boxes": [(23.10, 121.25, 24.38, 121.75)], "metro": (), "secondary": True},
    "TTT": {"tdx": "TaitungCounty", "name": "台東", "boxes": [(22.00, 120.70, 23.45, 121.60)], "metro": (), "secondary": True},
    "PEN": {"tdx": "PenghuCounty", "name": "澎湖", "boxes": [(23.15, 119.30, 23.80, 119.75)], "metro": (), "secondary": True},
    "KIN": {"tdx": "KinmenCounty", "name": "金門", "boxes": [(24.38, 118.20, 24.53, 118.50)], "metro": (), "secondary": True},
    "LIE": {"tdx": "LienchiangCounty", "name": "馬祖", "boxes": [(25.90, 119.85, 26.40, 120.55)], "metro": (), "secondary": True},
}

# Planning parameters
ORIGIN_RADIUS_M = 600.0
DEST_RADIUS_M = 650.0
XFER_RADIUS_M = 260.0  # bus -> bus walk between poles
STATION_BUS_RADIUS_M = 420.0  # metro station <-> bus pole walk
STATION_RADIUS_M = 1100.0  # walk to / from a metro station at either end
MAX_RIDE_STOPS = 70
MAX_LEG1_SCAN_STOPS = 55
DEFAULT_HEADWAY_MIN = 15  # no timetable: city buses outside Taipei run about every 15-20 min
PLANNING_WAIT_MIN = 8  # rough wait used only to rank candidate transfers
MRT_GATE_MIN = 1
DETOUR_RATIO = 0.88

LINE_META: dict[str, dict[str, Any]] = {
    "KR_O": {"name": "高雄捷運橘線", "badge": "O", "wait": 4},
    "KR_R": {"name": "高雄捷運紅線", "badge": "R", "wait": 4},
    "KL_C": {"name": "高雄環狀輕軌", "badge": "C", "wait": 8, "loop": True},
    "G_TM": {"name": "台中捷運綠線", "badge": "G", "wait": 4},
    "A": {"name": "桃園機場捷運", "badge": "A", "wait": 6},
}
METRO_XFER_WALK_M = 380.0  # out-of-station transfer between nearby stations of different lines
SYSTEM_LABEL = {"KRTC": "捷運", "KLRT": "輕軌", "TMRT": "捷運", "TYMC": "機捷"}

_COMPASS_KEYS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def _in_boxes(lat: float, lon: float, boxes: list[tuple[float, float, float, float]]) -> bool:
    return any(b[0] <= lat <= b[2] and b[1] <= lon <= b[3] for b in boxes)


def city_candidates(lat: float, lon: float, *, secondary: bool = True) -> list[str]:
    """Cities whose boxes contain the point: the four metro cities first, then (optionally)
    the bus-only counties, whose rough boxes may overlap a metro city's outskirts."""
    hits = [code for code, cfg in CITY_CONFIGS.items() if _in_boxes(lat, lon, cfg["boxes"])]
    primary = [c for c in hits if not CITY_CONFIGS[c].get("secondary")]
    if not secondary:
        return primary
    # Smallest box first: 新竹市 before 新竹縣, 嘉義市 before 嘉義縣
    rest = sorted((c for c in hits if CITY_CONFIGS[c].get("secondary")), key=lambda c: _box_area(CITY_CONFIGS[c]["boxes"]))
    return primary + rest


def _box_area(boxes: list[tuple[float, float, float, float]]) -> float:
    return sum((b[2] - b[0]) * (b[3] - b[1]) for b in boxes)


# Not for ordinary riders: TDX test entries and demand-responsive taxis that must be booked
EXCLUDED_ROUTE_KEYWORDS = ("測試", "公車式小黃", "預約")


def station_label(name: str) -> str:
    """'環北站' stays, '高雄車站' stays, '美麗島' -> '美麗島站'."""
    return name if name.endswith("站") else f"{name}站"


def unknown_eta(label: str = "依班距估") -> dict[str, Any]:
    return {"seconds": None, "status": "unknown", "label": label, "sort_key": 999999}


def compact_stop_of_route(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Shrink TDX StopOfRoute rows to what planning needs (stop table + index sequences)."""
    stop_ix: dict[str, int] = {}
    stops: list[list[Any]] = []
    routes: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    for r in rows or []:
        sub_uid = str(r.get("SubRouteUID") or r.get("RouteUID") or "").strip()
        direction = r.get("Direction")
        key = (sub_uid, direction)
        if not sub_uid or key in seen:
            continue
        seen.add(key)
        seq: list[int] = []
        no_board: list[int] = []
        no_alight: list[int] = []
        ordered = sorted(r.get("Stops") or [], key=lambda s: s.get("StopSequence") or 0)
        for s in ordered:
            uid = str(s.get("StopUID") or "").strip()
            pos = s.get("StopPosition") or {}
            lat, lon = pos.get("PositionLat"), pos.get("PositionLon")
            if not uid or lat is None or lon is None:
                continue
            ix = stop_ix.get(uid)
            if ix is None:
                ix = len(stops)
                stop_ix[uid] = ix
                name = ((s.get("StopName") or {}).get("Zh_tw") or "").strip() or uid
                stops.append([uid, name, round(float(lat), 6), round(float(lon), 6)])
            boarding = s.get("StopBoarding")
            if boarding == -1:
                no_board.append(len(seq))
            elif boarding == 1:
                no_alight.append(len(seq))
            seq.append(ix)
        if len(seq) < 2:
            continue
        item: dict[str, Any] = {
            "r": str(r.get("RouteUID") or sub_uid),
            "n": ((r.get("RouteName") or {}).get("Zh_tw") or "").strip(),
            "sn": ((r.get("SubRouteName") or {}).get("Zh_tw") or "").strip(),
            "d": int(direction) if isinstance(direction, (int, float)) else 0,
            "s": seq,
        }
        if no_board:
            item["nb"] = no_board
        if no_alight:
            item["na"] = no_alight
        routes.append(item)
    return {"v": INDEX_VERSION, "stops": stops, "routes": routes}


def _grid_key(lat: float, lon: float) -> tuple[int, int]:
    return (int(math.floor(lat * 200)), int(math.floor(lon * 200)))  # ~550m x ~500m cells


class CityBusIndex:
    """Route stop sequences of one city with a spatial grid and pole grouping."""

    def __init__(self, code: str, compact: dict[str, Any]) -> None:
        self.code = code
        self.bundled = False
        self.stops: list[tuple[str, str, float, float]] = [
            (str(s[0]), str(s[1]), float(s[2]), float(s[3])) for s in compact.get("stops") or []
        ]
        self.patterns: list[dict[str, Any]] = []
        self.stop_patterns: dict[int, list[tuple[int, int]]] = {}
        for item in compact.get("routes") or []:
            seq = [int(x) for x in item.get("s") or [] if 0 <= int(x) < len(self.stops)]
            if len(seq) < 2:
                continue
            cum = [0.0]
            cum_min = [0.0]
            for a, b in zip(seq, seq[1:]):
                sa, sb = self.stops[a], self.stops[b]
                gap = haversine_m(sa[2], sa[3], sb[2], sb[3])
                cum.append(cum[-1] + gap)
                cum_min.append(cum_min[-1] + bus_hop_min(gap))
            name = item.get("n") or item.get("sn") or item.get("r") or ""
            if any(k in name or k in (item.get("sn") or "") for k in EXCLUDED_ROUTE_KEYWORDS):
                continue
            pat = {
                "route_uid": item.get("r") or "",
                "name": name,
                "sub_name": item.get("sn") or name,
                "dir": int(item.get("d") or 0),
                "stops": seq,
                "cum": cum,
                "cum_min": cum_min,
                "no_board": set(item.get("nb") or []),
                "no_alight": set(item.get("na") or []),
                "headsign": self.stops[seq[-1]][1],
            }
            p_ix = len(self.patterns)
            self.patterns.append(pat)
            for pos, s_ix in enumerate(seq):
                self.stop_patterns.setdefault(s_ix, []).append((p_ix, pos))
        self.grid: dict[tuple[int, int], list[int]] = {}
        for ix, s in enumerate(self.stops):
            if ix in self.stop_patterns:
                self.grid.setdefault(_grid_key(s[2], s[3]), []).append(ix)
        # Pole = stops sharing a name within ~40 m (both sides of a road usually differ more)
        self.pole_of: dict[int, str] = {}
        self.pole_stops: dict[str, list[int]] = {}
        for ix, s in enumerate(self.stops):
            if ix not in self.stop_patterns:
                continue
            pid = f"TW:{code}:{s[1]}:{round(s[2] * 2500)}:{round(s[3] * 2500)}"
            self.pole_of[ix] = pid
            self.pole_stops.setdefault(pid, []).append(ix)
        self._near_cache: dict[tuple[int, int], list[tuple[float, int]]] = {}

    def near(self, lat: float, lon: float, radius_m: float) -> list[tuple[float, int]]:
        gy, gx = _grid_key(lat, lon)
        span = max(1, int(math.ceil(radius_m / 500.0)))
        out: list[tuple[float, int]] = []
        for dy in range(-span, span + 1):
            for dx in range(-span, span + 1):
                for ix in self.grid.get((gy + dy, gx + dx), ()):
                    s = self.stops[ix]
                    d = haversine_m(lat, lon, s[2], s[3])
                    if d <= radius_m:
                        out.append((d, ix))
        out.sort()
        return out

    def near_stop(self, ix: int, radius_m: float) -> list[tuple[float, int]]:
        key = (ix, int(radius_m))
        hit = self._near_cache.get(key)
        if hit is None:
            s = self.stops[ix]
            hit = self.near(s[2], s[3], radius_m)
            if len(self._near_cache) > 50000:
                self._near_cache.clear()
            self._near_cache[key] = hit
        return hit

    def ride_m(self, p_ix: int, i: int, j: int) -> float:
        cum = self.patterns[p_ix]["cum"]
        return cum[j] - cum[i]

    def ride_min(self, p_ix: int, i: int, j: int) -> int:
        cum = self.patterns[p_ix]["cum_min"]
        return max(1, round(cum[j] - cum[i]))

    def is_sane_ride(self, p_ix: int, i: int, j: int) -> bool:
        """Reject rides that loop far away and come back (circular routes)."""
        seq = self.patterns[p_ix]["stops"]
        a, b = self.stops[seq[i]], self.stops[seq[j]]
        straight = haversine_m(a[2], a[3], b[2], b[3])
        return self.ride_m(p_ix, i, j) <= straight * 2.6 + 1500.0

    def can_board(self, p_ix: int, pos: int) -> bool:
        pat = self.patterns[p_ix]
        return pos not in pat["no_board"] and pos < len(pat["stops"]) - 1

    def can_alight(self, p_ix: int, pos: int) -> bool:
        return pos > 0 and pos not in self.patterns[p_ix]["no_alight"]

    def compass_at(self, p_ix: int, pos: int) -> dict[str, Any]:
        seq = self.patterns[p_ix]["stops"]
        if pos + 1 >= len(seq):
            return bearing_to_zh(None)
        a, b = self.stops[seq[pos]], self.stops[seq[pos + 1]]
        return with_next_stop(bearing_to_zh(initial_bearing(a[2], a[3], b[2], b[3])), [b[1]])

    def pole_payload(self, s_ix: int, p_ix: int, pos: int, dist_m: float) -> dict[str, Any]:
        s = self.stops[s_ix]
        compass = self.compass_at(p_ix, pos)
        return {
            "pole_id": self.pole_of.get(s_ix, f"TW:{s[0]}"),
            "name": s[1],
            "norm_name": s[1],
            "address": "",
            "compass": {k: compass[k] for k in ("label", "short", "arrow", "next") if k in compass},
            "lat": s[2],
            "lon": s[3],
            "distance_m": round(dist_m),
            "walk_min": estimate_walk_minutes(dist_m) if dist_m > 30 else 0,
        }

    def route_payload(
        self,
        p_ix: int,
        i: int,
        j: int,
        dest_dist_m: Optional[float],
        eta: Optional[dict[str, Any]] = None,
        plate: str = "",
    ) -> dict[str, Any]:
        pat = self.patterns[p_ix]
        seq = pat["stops"]
        board, alight = self.stops[seq[i]], self.stops[seq[j]]
        via = [self.stops[x][1] for x in seq[i : j + 1]]
        return {
            "route_key": f"TDX:{pat['route_uid']}",
            "route_name": pat["name"],
            "go_back": str(pat["dir"]),
            "dest_go_back": str(pat["dir"]),
            "headsign": pat["headsign"],
            "stop_key": f"TDX:{board[0]}",
            "dest_stop_key": f"TDX:{alight[0]}",
            "next_stop": self.stops[seq[i + 1]][1],
            "eta": eta or unknown_eta(),
            "approaching_bus": {"bus_id": plate} if plate else None,
            "est_ride_min": self.ride_min(p_ix, i, j),
            "est_headway_min": DEFAULT_HEADWAY_MIN,
            "stops_count": j - i,
            "dest_stop_name": alight[1],
            "dest_distance_m": round(dest_dist_m) if dest_dist_m is not None else 0,
            "via_stops": via if len(via) <= 40 else via[:20] + ["…"] + via[-19:],
            "nationwide": True,
        }


# ---------------------------------------------------------------------------
# Metro / light rail outside Taipei


class CityMetroGraph:
    """Dijkstra graph over the non-Taipei metro / light-rail systems of one city."""

    def __init__(self, systems: tuple[str, ...]) -> None:
        self.stations: dict[str, dict[str, Any]] = {}  # key "SYS:uid"
        self.edges: dict[tuple[str, str], list[tuple[tuple[str, str], float, int, int]]] = {}
        self.line_order: dict[str, list[str]] = {}  # line -> ordered station keys
        self.code_of: dict[tuple[str, str], str] = {}
        hops_all = getattr(mrt_service, "_official_hops", {}) or {}
        by_line: dict[str, list[tuple[tuple[int, int, str], str, str]]] = {}
        for sys_id in systems:
            for st in (mrt_service._by_system.get(sys_id) or []):
                key = f"{sys_id}:{st['uid']}"
                self.stations[key] = {**st, "key": key, "system": sys_id}
                for c in st.get("codes") or []:
                    by_line.setdefault(c["line"], []).append((code_order(c["code"]), c["code"], key))
                    self.code_of[(key, c["line"])] = c["code"]
        line_system: dict[str, str] = {}
        for line, entries in by_line.items():
            entries.sort()
            order = [k for _, _, k in entries]
            self.line_order[line] = order
            sys_id = self.stations[order[0]]["system"]
            line_system[line] = sys_id
            hops = hops_all.get(sys_id) or {}
            pairs = list(zip(entries, entries[1:]))
            if LINE_META.get(line, {}).get("loop") and len(entries) > 2:
                pairs.append((entries[-1], entries[0]))
            for (_, c1, k1), (_, c2, k2) in pairs:
                w12 = self._hop_min(hops, c1, c2, k1, k2, line)
                w21 = self._hop_min(hops, c2, c1, k2, k1, line)
                self.edges.setdefault((k1, line), []).append(((k2, line), w12, 1, 0))
                self.edges.setdefault((k2, line), []).append(((k1, line), w21, 1, 0))
        # In-station interchanges (美麗島 O5/R10)
        for key, st in self.stations.items():
            lines = [c["line"] for c in st.get("codes") or []]
            for a in lines:
                for b in lines:
                    if a != b:
                        self.edges.setdefault((key, a), []).append(((key, b), 3.0 + self.line_wait(b), 0, 1))
        # Out-of-station transfers between nearby stations of different lines (哈瑪星, 凱旋/前鎮之星…)
        keys = list(self.stations)
        for x in range(len(keys)):
            for y in range(x + 1, len(keys)):
                s1, s2 = self.stations[keys[x]], self.stations[keys[y]]
                lines1 = {c["line"] for c in s1.get("codes") or []}
                lines2 = {c["line"] for c in s2.get("codes") or []}
                if lines1 & lines2:
                    continue
                d = haversine_m(s1["lat"], s1["lon"], s2["lat"], s2["lon"])
                if d > METRO_XFER_WALK_M:
                    continue
                walk = estimate_walk_minutes(d * 1.3) + 2  # exit + re-enter gates
                for a in lines1:
                    for b in lines2:
                        self.edges.setdefault((keys[x], a), []).append(((keys[y], b), walk + self.line_wait(b), 0, 1))
                        self.edges.setdefault((keys[y], b), []).append(((keys[x], a), walk + self.line_wait(a), 0, 1))
        self._cache: dict[tuple[str, str], Optional[dict[str, Any]]] = {}

    @staticmethod
    def line_wait(line: str) -> int:
        return int(LINE_META.get(line, {}).get("wait", 5))

    def _hop_min(self, hops: dict[str, Any], c1: str, c2: str, k1: str, k2: str, line: str) -> float:
        sec = hops.get(f"{c1}>{c2}") or hops.get(f"{c2}>{c1}")
        if sec and 45 <= float(sec) <= 480:
            return round(float(sec) / 60.0, 2)
        s1, s2 = self.stations[k1], self.stations[k2]
        d = haversine_m(s1["lat"], s1["lon"], s2["lat"], s2["lon"])
        speed = 280.0 if line == "KL_C" else 520.0  # m/min incl. dwell
        return max(1.5, round(d / speed + 0.4, 1))

    def nearest(self, lat: float, lon: float, max_m: float, limit: int = 3) -> list[tuple[float, dict[str, Any]]]:
        hits = []
        for st in self.stations.values():
            d = haversine_m(lat, lon, st["lat"], st["lon"])
            if d <= max_m:
                hits.append((d, st))
        hits.sort(key=lambda x: x[0])
        return hits[:limit]

    def _headsign(self, line: str, from_key: str, to_key: str) -> str:
        order = self.line_order.get(line) or []
        if from_key not in order or to_key not in order:
            return self.stations.get(to_key, {}).get("name", "")
        i, j = order.index(from_key), order.index(to_key)
        if LINE_META.get(line, {}).get("loop"):
            n = len(order)
            fwd = (j - i) % n
            way = "順行" if fwd <= n - fwd else "逆行"
            return f"{self.stations[to_key]['name']}（{way}）"
        term = order[-1] if j > i else order[0]
        return self.stations[term]["name"]

    def shortest_path(self, o_key: str, d_key: str) -> Optional[dict[str, Any]]:
        if o_key == d_key or o_key not in self.stations or d_key not in self.stations:
            return None
        ck = (o_key, d_key)
        if ck in self._cache:
            hit = self._cache[ck]
            return None if hit is None else {**hit, "segments": [dict(s) for s in hit["segments"]]}
        res = self._dijkstra(o_key, d_key)
        self._cache[ck] = res
        return None if res is None else {**res, "segments": [dict(s) for s in res["segments"]]}

    def _dijkstra(self, o_key: str, d_key: str) -> Optional[dict[str, Any]]:
        pq: list[tuple[float, int, int, tuple[str, str]]] = []
        best: dict[tuple[str, str], tuple[float, int, int]] = {}
        parent: dict[tuple[str, str], Optional[tuple[tuple[str, str], float, int, int]]] = {}
        for c in self.stations[o_key].get("codes") or []:
            node = (o_key, c["line"])
            best[node] = (0.0, 0, 0)
            parent[node] = None
            heapq.heappush(pq, (0.0, 0, 0, node))
        target = None
        while pq:
            cost, xfer, stops, cur = heapq.heappop(pq)
            if cur[0] == d_key:
                target = cur
                break
            if best.get(cur, (1e9, 99, 999)) < (cost, xfer, stops):
                continue
            for nxt, w, ds, dx in self.edges.get(cur, ()):
                cand = (cost + w, xfer + dx, stops + ds)
                if nxt not in best or cand < best[nxt]:
                    best[nxt] = cand
                    parent[nxt] = (cur, w, ds, dx)
                    heapq.heappush(pq, (*cand, nxt))
        if target is None:
            return None
        steps = []
        cur = target
        while parent.get(cur) is not None:
            prev, w, ds, dx = parent[cur]  # type: ignore[misc]
            steps.append((prev, cur, w, ds, dx))
            cur = prev
        steps.reverse()
        segments: list[dict[str, Any]] = []
        for n_from, n_to, w, ds, dx in steps:
            if dx > 0:
                continue
            line = n_from[1]
            if segments and segments[-1]["line"] == line and segments[-1]["to_uid"] == n_from[0]:
                seg = segments[-1]
                seg["to_uid"], seg["to_name"], seg["to_code"] = n_to[0], self.stations[n_to[0]]["name"], self.code_of.get(n_to, "")
                seg["stops"] += ds
                seg["raw_min"] += w
                continue
            meta = LINE_META.get(line, {})
            segments.append(
                {
                    "line": line,
                    "system": self.stations[n_from[0]]["system"],
                    "badge": meta.get("badge", line),
                    "line_name": meta.get("name", line),
                    "color": LINE_COLORS.get(line, "#0b8f83"),
                    "from_uid": n_from[0],
                    "from_name": self.stations[n_from[0]]["name"],
                    "from_code": self.code_of.get(n_from, ""),
                    "to_uid": n_to[0],
                    "to_name": self.stations[n_to[0]]["name"],
                    "to_code": self.code_of.get(n_to, ""),
                    "stops": ds,
                    "raw_min": w,
                }
            )
        if not segments:
            return None
        saved = 0.0
        for seg in segments:
            # 機捷 publishes every station pair, so the express trains' real time is known
            direct = (mrt_service._official_hops.get("TYMC") or {}).get(f"{seg['from_code']}>{seg['to_code']}")
            if seg["system"] == "TYMC" and direct and direct / 60.0 < seg["raw_min"]:
                seg["express"] = seg["raw_min"] - direct / 60.0 >= 3  # 直達車
                saved += seg["raw_min"] - direct / 60.0
                seg["raw_min"] = direct / 60.0
        for seg in segments:
            seg["est_min"] = max(2, round(seg.pop("raw_min")))
            seg["headsign"] = self._headsign(seg["line"], seg["from_uid"], seg["to_uid"])
        total_cost, total_xfer, total_stops = best[target]
        total_cost -= saved
        return {
            "ride_min": max(2, round(total_cost)),
            "transfers": total_xfer,
            "total_stops": total_stops,
            "segments": segments,
            "first_line": segments[0]["line"],
        }

    def station_payload(self, st: dict[str, Any]) -> dict[str, Any]:
        return {
            "uid": st["uid"],
            "system": st["system"],
            "name": st["name"],
            "lat": st["lat"],
            "lon": st["lon"],
            "codes": st.get("codes") or [],
        }


# ---------------------------------------------------------------------------


def _retry_delay(exc: Exception) -> float:
    return RATE_LIMIT_RETRY_SEC if isinstance(exc, TdxRateLimitError) else FETCH_RETRY_SEC


class CityTransitService:
    """Loads per-city static data (daily, local disk) and finds bus / metro candidates."""

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self._dir = Path(cache_dir) if cache_dir else LOCAL_CACHE_DIR / "city_transit"
        self._lock = threading.Lock()
        self._fetch_locks: dict[str, threading.Lock] = {}
        self._indexes: dict[str, tuple[float, CityBusIndex]] = {}  # code -> (fetched_at, index)
        self._retry_after: dict[str, float] = {}
        self._refreshing: set[str] = set()
        self._metro: dict[str, CityMetroGraph] = {}

    # ---- static data -------------------------------------------------
    def _file(self, code: str) -> Path:
        return self._dir / f"stop_of_route_{code}.json.gz"

    def _read_file(self, code: str) -> Optional[tuple[float, dict[str, Any]]]:
        path = self._file(code)
        try:
            if not path.exists():
                return None
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("v") != INDEX_VERSION:
                return None
            return float(data.get("fetched_at") or 0.0), data
        except Exception as exc:
            logger.warning("City transit cache %s unreadable: %s", code, exc)
            return None

    def _write_file(self, code: str, data: dict[str, Any]) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._file(code).with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            tmp.replace(self._file(code))
        except Exception as exc:
            logger.warning("City transit cache %s not saved: %s", code, exc)

    def _download(self, code: str) -> Optional[dict[str, Any]]:
        cfg = CITY_CONFIGS[code]
        rows = tdx_service.request_json(
            TDX_STOP_OF_ROUTE_URL.format(city=cfg["tdx"]),
            params={"$select": "RouteUID,RouteName,SubRouteUID,SubRouteName,Direction,Stops"},
            timeout=60,
            priority=1,
            max_wait=10.0,
        )
        if not isinstance(rows, list) or not rows:
            return None
        data = compact_stop_of_route(rows)
        data["fetched_at"] = time.time()
        data["city"] = code
        self._write_file(code, data)
        logger.info("City transit %s: %d routes, %d stops downloaded", code, len(data["routes"]), len(data["stops"]))
        return data

    def set_index(self, code: str, compact: dict[str, Any], fetched_at: Optional[float] = None) -> CityBusIndex:
        """Install an index directly (tests, or after a download)."""
        idx = CityBusIndex(code, compact)
        with self._lock:
            self._indexes[code] = (fetched_at if fetched_at is not None else time.time(), idx)
        return idx

    def _refresh_in_background(self, code: str) -> None:
        with self._lock:
            if code in self._refreshing or time.time() < self._retry_after.get(code, 0.0):
                return
            self._refreshing.add(code)

        def run() -> None:
            try:
                data = self._download(code)
                if data:
                    self.set_index(code, data, data["fetched_at"])
            except Exception as exc:
                logger.info("City transit %s background refresh failed: %s", code, exc)
                with self._lock:
                    self._retry_after[code] = time.time() + _retry_delay(exc)
            finally:
                with self._lock:
                    self._refreshing.discard(code)

        threading.Thread(target=run, name=f"city-transit-{code}", daemon=True).start()

    def get_index(self, code: str, allow_download: bool = True) -> Optional[CityBusIndex]:
        if code not in CITY_CONFIGS:
            return None
        now = time.time()
        with self._lock:
            hit = self._indexes.get(code)
        if hit is not None:
            if now - hit[0] > INDEX_FRESH_SEC and tdx_service.is_configured:
                self._refresh_in_background(code)
            return hit[1]
        lock = self._fetch_locks.setdefault(code, threading.Lock())
        with lock:
            with self._lock:
                hit = self._indexes.get(code)
            if hit is not None:
                return hit[1]
            disk = self._read_file(code)
            if disk is not None and now - disk[0] <= INDEX_MAX_STALE_SEC:
                idx = self.set_index(code, disk[1], disk[0])
                if now - disk[0] > INDEX_FRESH_SEC and tdx_service.is_configured:
                    self._refresh_in_background(code)
                return idx
            if not allow_download:
                return None
            if not tdx_service.is_configured or now < self._retry_after.get(code, 0.0):
                return self._bundled_index(code)
            try:
                data = self._download(code)
            except Exception as exc:
                logger.warning("City transit %s download failed: %s", code, exc)
                with self._lock:
                    self._retry_after[code] = time.time() + _retry_delay(exc)
                return self._bundled_index(code)
            if not data:
                return self._bundled_index(code)
            return self.set_index(code, data, data["fetched_at"])

    def _bundled_index(self, code: str) -> Optional[CityBusIndex]:
        """Stop sequences from the timetable files on disk while TDX cannot be reached."""
        table = transit_timetables.city(TDX_PREFIX_TO_CITY.get(code, ""))
        if table is None:
            return None
        idx = self.set_index(
            code, {"stops": table.stops, "routes": [{**r, "r": r["route"]} for r in table.routes]},
            time.time() - INDEX_FRESH_SEC - 1,  # stale: the next request refreshes it in the background
        )
        idx.bundled = True
        return idx

    def metro(self, code: str) -> Optional[CityMetroGraph]:
        systems = tuple(CITY_CONFIGS.get(code, {}).get("metro") or ())
        if not systems:
            return None
        with self._lock:
            g = self._metro.get(code)
            if g is None:
                g = CityMetroGraph(systems)
                self._metro[code] = g
        return g if g.stations else None

    # ---- city detection ------------------------------------------------
    def detect_city(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        taipei_covered: Optional[Callable[[float, float], bool]] = None,
    ) -> Optional[str]:
        """City code when both ends lie in one supported city outside Greater Taipei's bus data."""
        common = [c for c in city_candidates(from_lat, from_lon) if c in city_candidates(to_lat, to_lon)]
        if not common:
            return None
        if taipei_covered is not None and any(CITY_CONFIGS[c].get("taipei_border") for c in common):
            try:
                if taipei_covered(from_lat, from_lon) and taipei_covered(to_lat, to_lon):
                    return None
            except Exception:
                pass
        best: Optional[tuple[int, str]] = None
        unavailable: Optional[str] = None
        for code in common:
            # Once a city has stops near both ends, don't download the overlapping bus-only
            # counties' data (each is a TDX call): 台中 before 彰化, 新竹市 before 新竹縣
            if best is not None and CITY_CONFIGS[code].get("secondary"):
                break
            idx = self.get_index(code)
            n_o = len(idx.near(from_lat, from_lon, ORIGIN_RADIUS_M)) if idx is not None else 0
            n_d = len(idx.near(to_lat, to_lon, DEST_RADIUS_M)) if idx is not None else 0
            metro = self.metro(code)
            if metro is not None:
                n_o += 5 * len(metro.nearest(from_lat, from_lon, STATION_RADIUS_M))
                n_d += 5 * len(metro.nearest(to_lat, to_lon, STATION_RADIUS_M))
            score = min(n_o, n_d)
            if score > 0 and (best is None or score > best[0]):
                best = (score, code)
            if idx is None and unavailable is None:
                unavailable = code
        # Bus data not downloadable right now: still answer for the city (with a notice)
        return best[1] if best else unavailable

    # ---- live ETA at the origin ---------------------------------------
    @staticmethod
    def origin_live_etas(lat: float, lon: float) -> tuple[dict[tuple[str, str, str], tuple[dict[str, Any], str]], Optional[str], bool]:
        """(RouteUID, direction, StopUID) -> (eta, plate) from the shared nearby ETA query."""
        from backend.services.tw_bus_service import tw_bus_service

        out: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = {}
        try:
            poles, warn = tw_bus_service.get_nearby_with_status(lat, lon, radius_m=ORIGIN_RADIUS_M, limit=200)
        except Exception as exc:
            logger.info("Origin live ETA lookup failed: %s", exc)
            return out, "即時到站暫時取不到，等車時間依班距估算", False
        for pole in poles or []:
            for r in pole.get("routes") or []:
                ruid = str(r.get("route_key") or "").removeprefix("TDX:")
                suid = str(r.get("stop_key") or "").removeprefix("TDX:")
                plate = (r.get("approaching_bus") or {}).get("bus_id") or ""
                out[(ruid, str(r.get("go_back") or "0"), suid)] = (r.get("eta") or unknown_eta(), plate)
        live_ok = bool(out) and not warn
        return out, warn, live_ok

    # ---- candidate search ------------------------------------------------
    @staticmethod
    def _dest_positions(idx: CityBusIndex, dest_near: list[tuple[float, int]]) -> dict[int, list[tuple[int, float]]]:
        out: dict[int, list[tuple[int, float]]] = {}
        for d, s_ix in dest_near:
            for p_ix, pos in idx.stop_patterns.get(s_ix, ()):
                if idx.can_alight(p_ix, pos):
                    out.setdefault(p_ix, []).append((pos, d))
        return out

    def _best_alight(
        self, idx: CityBusIndex, dest_pos: dict[int, list[tuple[int, float]]], p_ix: int, i: int
    ) -> Optional[tuple[float, int, float]]:
        """Best (cost, j, walk_m) alighting after boarding position i, or None."""
        best = None
        for j, d in dest_pos.get(p_ix, ()):
            if j <= i or j - i > MAX_RIDE_STOPS or not idx.is_sane_ride(p_ix, i, j):
                continue
            cost = idx.ride_min(p_ix, i, j) + d / 75.0
            if best is None or cost < best[0]:
                best = (cost, j, d)
        return best

    def reach_destination(
        self, idx: CityBusIndex, to_lat: float, to_lon: float
    ) -> dict[int, list[tuple[float, int, int, int, float]]]:
        """stop index -> [(minutes to destination, pattern, board pos, alight pos, walk m)]."""
        dest_near = idx.near(to_lat, to_lon, DEST_RADIUS_M)
        dest_pos = self._dest_positions(idx, dest_near)
        reach: dict[int, dict[tuple[str, int], tuple[float, int, int, int, float]]] = {}
        for p_ix, alights in dest_pos.items():
            pat = idx.patterns[p_ix]
            for j, d in alights:
                for m in range(max(0, j - MAX_RIDE_STOPS), j):
                    if not idx.can_board(p_ix, m) or not idx.is_sane_ride(p_ix, m, j):
                        continue
                    s_ix = pat["stops"][m]
                    cost = idx.ride_min(p_ix, m, j) + d / 75.0
                    key = (pat["route_uid"], pat["dir"])
                    slot = reach.setdefault(s_ix, {})
                    prev = slot.get(key)
                    if prev is None or cost < prev[0]:
                        slot[key] = (cost, p_ix, m, j, d)
        return {s: sorted(v.values()) for s, v in reach.items()}

    def direct_poles(
        self,
        idx: CityBusIndex,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]],
    ) -> list[dict[str, Any]]:
        """Origin poles with routes reaching the destination, shaped like bus_service.plan_direct_buses."""
        origin_near = idx.near(from_lat, from_lon, ORIGIN_RADIUS_M)
        dest_pos = self._dest_positions(idx, idx.near(to_lat, to_lon, DEST_RADIUS_M))
        poles: dict[str, dict[str, Any]] = {}
        for d_o, s_ix in origin_near:
            for p_ix, i in idx.stop_patterns.get(s_ix, ()):
                if not idx.can_board(p_ix, i):
                    continue
                hit = self._best_alight(idx, dest_pos, p_ix, i)
                if hit is None:
                    continue
                _, j, walk_d = hit
                pid = idx.pole_of[s_ix]
                pole = poles.get(pid)
                if pole is None:
                    pole = {**idx.pole_payload(s_ix, p_ix, i, d_o), "routes": [], "_keys": {}}
                    poles[pid] = pole
                pat = idx.patterns[p_ix]
                eta, plate = live.get((pat["route_uid"], str(pat["dir"]), idx.stops[s_ix][0]), (None, ""))
                route = idx.route_payload(p_ix, i, j, walk_d, eta, plate)
                key = (pat["route_uid"], pat["dir"])
                prev_ix = pole["_keys"].get(key)
                score = route["est_ride_min"] + walk_d / 75.0
                if prev_ix is None:
                    pole["_keys"][key] = len(pole["routes"])
                    pole["routes"].append(route)
                else:
                    prev = pole["routes"][prev_ix]
                    if score < prev["est_ride_min"] + prev["dest_distance_m"] / 75.0:
                        pole["routes"][prev_ix] = route
        out = []
        for pole in poles.values():
            pole.pop("_keys", None)
            pole["routes"].sort(key=lambda r: (r["eta"]["sort_key"], r["est_ride_min"], r["route_name"]))
            out.append(pole)
        out.sort(key=lambda p: (p["distance_m"], p["name"]))
        return out

    def transfer_groups(
        self,
        idx: CityBusIndex,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]],
        reach: dict[int, list[tuple[float, int, int, int, float]]],
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Bus -> bus (one transfer) groups shaped like bus_service.plan_bus_transfers."""
        origin_to_dest = haversine_m(from_lat, from_lon, to_lat, to_lon)
        if origin_to_dest < 1200.0 or not reach:
            return []
        origin_near = idx.near(from_lat, from_lon, ORIGIN_RADIUS_M)
        # (origin pole, alight pole, board pole) -> best candidate
        best: dict[tuple[str, str, str], tuple[float, Any]] = {}
        for d_o, s_ix in origin_near:
            for p1, i in idx.stop_patterns.get(s_ix, ()):
                if not idx.can_board(p1, i):
                    continue
                pat1 = idx.patterns[p1]
                seq1 = pat1["stops"]
                for k in range(i + 1, min(len(seq1), i + 1 + MAX_LEG1_SCAN_STOPS)):
                    if not idx.can_alight(p1, k):
                        continue
                    q1 = seq1[k]
                    s1 = idx.stops[q1]
                    q1_to_dest = haversine_m(s1[2], s1[3], to_lat, to_lon)
                    if q1_to_dest > origin_to_dest * DETOUR_RATIO or not idx.is_sane_ride(p1, i, k):
                        continue
                    ride1 = idx.ride_min(p1, i, k)
                    for x_m, q2 in idx.near_stop(q1, XFER_RADIUS_M):
                        for cost2, p2, m, j, walk_d in reach.get(q2, ()):
                            pat2 = idx.patterns[p2]
                            if pat2["route_uid"] == pat1["route_uid"] or pat2["name"] == pat1["name"]:
                                continue
                            total = d_o / 75.0 + PLANNING_WAIT_MIN + ride1 + x_m / 75.0 + PLANNING_WAIT_MIN + cost2
                            key = (idx.pole_of[s_ix], idx.pole_of[q1], idx.pole_of[q2])
                            prev = best.get(key)
                            if prev is None or total < prev[0]:
                                best[key] = (total, (d_o, s_ix, p1, i, k, x_m, q2))
        ranked = sorted(best.items(), key=lambda kv: kv[1][0])
        groups: list[dict[str, Any]] = []
        seen_board_poles: dict[str, int] = {}
        for (pid0, pid1, pid2), (_, (d_o, s_ix, p1, i, k, x_m, q2)) in ranked:
            if seen_board_poles.get(pid2, 0) >= 2:
                continue
            seen_board_poles[pid2] = seen_board_poles.get(pid2, 0) + 1
            group = self._build_transfer_group(idx, live, reach, pid0, pid1, pid2, d_o, s_ix, p1, i, x_m, q2)
            if group:
                groups.append(group)
            if len(groups) >= limit:
                break
        return groups

    def _build_transfer_group(
        self,
        idx: CityBusIndex,
        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]],
        reach: dict[int, list[tuple[float, int, int, int, float]]],
        pid0: str,
        pid1: str,
        pid2: str,
        d_o: float,
        s_ix: int,
        p1: int,
        i: int,
        x_m: float,
        q2: int,
    ) -> Optional[dict[str, Any]]:
        alight_stops = set(idx.pole_stops.get(pid1, ()))
        # Leg 1: every route from the origin pole that stops at the alight pole
        leg1: dict[tuple[str, int], dict[str, Any]] = {}
        for o_ix in idx.pole_stops.get(pid0, ()):
            for pp, ii in idx.stop_patterns.get(o_ix, ()):
                if not idx.can_board(pp, ii):
                    continue
                seq = idx.patterns[pp]["stops"]
                for kk in range(ii + 1, min(len(seq), ii + 1 + MAX_LEG1_SCAN_STOPS)):
                    if seq[kk] in alight_stops and idx.can_alight(pp, kk) and idx.is_sane_ride(pp, ii, kk):
                        pat = idx.patterns[pp]
                        key = (pat["route_uid"], pat["dir"])
                        eta, plate = live.get((pat["route_uid"], str(pat["dir"]), idx.stops[o_ix][0]), (None, ""))
                        r = idx.route_payload(pp, ii, kk, 0, eta, plate)
                        if key not in leg1 or r["est_ride_min"] < leg1[key]["est_ride_min"]:
                            leg1[key] = r
                        break
        # Leg 2: every route at the boarding pole that reaches the destination
        leg2: dict[tuple[str, int], dict[str, Any]] = {}
        leg1_names = {r["route_name"] for r in leg1.values()}
        for b_ix in idx.pole_stops.get(pid2, ()):
            for cost2, p2, m, j, walk_d in reach.get(b_ix, ()):
                pat = idx.patterns[p2]
                if pat["name"] in leg1_names:
                    continue
                key = (pat["route_uid"], pat["dir"])
                r = idx.route_payload(p2, m, j, walk_d)
                if key not in leg2 or r["est_ride_min"] < leg2[key]["est_ride_min"]:
                    leg2[key] = r
        if not leg1 or not leg2:
            return None
        origin_pole = idx.pole_payload(s_ix, p1, i, d_o)
        board_stop = idx.pole_stops[pid2][0]
        first2 = next(iter(reach.get(board_stop) or reach.get(q2) or []), None)
        xfer_pole = idx.pole_payload(q2, first2[1], first2[2], x_m) if first2 else idx.pole_payload(q2, p1, i, x_m)
        return {
            "origin_pole": origin_pole,
            "origin_dist": round(d_o),
            "origin_walk_min": estimate_walk_minutes(d_o) if d_o > 30 else 0,
            "xfer_pole": xfer_pole,
            "xfer_walk_m": round(x_m),
            "leg1_routes": sorted(leg1.values(), key=lambda r: (r["eta"]["sort_key"], r["est_ride_min"])),
            "leg2_routes": sorted(leg2.values(), key=lambda r: r["est_ride_min"]),
        }

    def bus_rides_to_points(
        self,
        idx: CityBusIndex,
        from_lat: float,
        from_lon: float,
        points: list[tuple[str, float, float]],
        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]],
        radius_m: float = STATION_BUS_RADIUS_M,
    ) -> dict[str, list[dict[str, Any]]]:
        """For each point (key, lat, lon): origin poles whose routes stop within radius of it.

        Returns key -> [pole payload with routes (dest_distance_m = walk from alight stop to point)].
        """
        near_points: dict[int, list[tuple[str, float]]] = {}
        for key, plat, plon in points:
            for d, s_ix in idx.near(plat, plon, radius_m):
                near_points.setdefault(s_ix, []).append((key, d))
        if not near_points:
            return {}
        origin_near = idx.near(from_lat, from_lon, ORIGIN_RADIUS_M)
        found: dict[str, dict[str, dict[str, Any]]] = {}
        for d_o, s_ix in origin_near:
            for p_ix, i in idx.stop_patterns.get(s_ix, ()):
                if not idx.can_board(p_ix, i):
                    continue
                pat = idx.patterns[p_ix]
                seq = pat["stops"]
                best_per_key: dict[str, tuple[float, int, float]] = {}
                for k in range(i + 1, min(len(seq), i + 1 + MAX_RIDE_STOPS)):
                    hits = near_points.get(seq[k])
                    if not hits or not idx.can_alight(p_ix, k) or not idx.is_sane_ride(p_ix, i, k):
                        continue
                    for key, d in hits:
                        cost = idx.ride_min(p_ix, i, k) + d / 75.0
                        if key not in best_per_key or cost < best_per_key[key][0]:
                            best_per_key[key] = (cost, k, d)
                for key, (_, k, d) in best_per_key.items():
                    pid = idx.pole_of[s_ix]
                    pole = found.setdefault(key, {}).get(pid)
                    if pole is None:
                        pole = {**idx.pole_payload(s_ix, p_ix, i, d_o), "routes": [], "_keys": {}}
                        found[key][pid] = pole
                    eta, plate = live.get((pat["route_uid"], str(pat["dir"]), idx.stops[s_ix][0]), (None, ""))
                    route = idx.route_payload(p_ix, i, k, d, eta, plate)
                    rk = (pat["route_uid"], pat["dir"])
                    if rk not in pole["_keys"]:
                        pole["_keys"][rk] = len(pole["routes"])
                        pole["routes"].append(route)
                    elif route["est_ride_min"] < pole["routes"][pole["_keys"][rk]]["est_ride_min"]:
                        pole["routes"][pole["_keys"][rk]] = route
        out: dict[str, list[dict[str, Any]]] = {}
        for key, poles in found.items():
            lst = []
            for pole in poles.values():
                pole.pop("_keys", None)
                pole["routes"].sort(key=lambda r: (r["eta"]["sort_key"], r["est_ride_min"]))
                lst.append(pole)
            lst.sort(key=lambda p: (p["distance_m"], p["name"]))
            out[key] = lst
        return out

    def poles_from_point_to_dest(
        self,
        idx: CityBusIndex,
        lat: float,
        lon: float,
        reach: dict[int, list[tuple[float, int, int, int, float]]],
        radius_m: float = STATION_BUS_RADIUS_M,
    ) -> list[dict[str, Any]]:
        """Poles near a point (e.g. a metro exit) with routes reaching the destination."""
        poles: dict[str, dict[str, Any]] = {}
        for d, s_ix in idx.near(lat, lon, radius_m):
            for cost2, p2, m, j, walk_d in reach.get(s_ix, ()):
                pid = idx.pole_of[s_ix]
                pole = poles.get(pid)
                if pole is None:
                    pole = {**idx.pole_payload(s_ix, p2, m, d), "routes": [], "_keys": {}}
                    poles[pid] = pole
                pat = idx.patterns[p2]
                rk = (pat["route_uid"], pat["dir"])
                route = idx.route_payload(p2, m, j, walk_d)
                if rk not in pole["_keys"]:
                    pole["_keys"][rk] = len(pole["routes"])
                    pole["routes"].append(route)
                elif route["est_ride_min"] < pole["routes"][pole["_keys"][rk]]["est_ride_min"]:
                    pole["routes"][pole["_keys"][rk]] = route
        out = []
        for pole in poles.values():
            pole.pop("_keys", None)
            pole["routes"].sort(key=lambda r: r["est_ride_min"])
            out.append(pole)
        out.sort(key=lambda p: (p["distance_m"], p["name"]))
        return out


city_transit_service = CityTransitService()
