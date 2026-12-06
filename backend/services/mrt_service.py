"""MRT station catalog, TDX arrival countdowns, and nearby bus transfer integration."""

from __future__ import annotations

import json
import logging
import re
from collections import deque
from datetime import datetime
from typing import Any, Optional

import requests

from backend.config import DATA_DIR
from backend.geo import estimate_walk_minutes, haversine_m
from backend.services.bus_service import bus_service
from backend.services.tdx_service import tdx_service

logger = logging.getLogger(__name__)

CODE_NUM_RE = re.compile(r"^([A-Za-z_]+?)(\d+)([A-Za-z]?)$")

LINE_COLORS: dict[str, str] = {
    "BL": "#0070bd",
    "G": "#008659",
    "R": "#e3002c",
    "O": "#f8b61c",
    "BR": "#c48c31",
    "Y": "#ffdb00",
    "A": "#8246af",
    "G_TM": "#00a651",
    "KR_R": "#e3002c",
    "KR_O": "#f39800",
    "KL_C": "#6eb92b",
}

SYSTEM_META: list[dict[str, str]] = [
    {"id": "TRTC", "name": "台北捷運"},
    {"id": "TYMC", "name": "桃園機捷"},
    {"id": "TMRT", "name": "台中捷運"},
    {"id": "KRTC", "name": "高雄捷運"},
    {"id": "KLRT", "name": "高雄輕軌"},
]


def _format_metro_eta(raw_val: Any) -> dict[str, Any]:
    """Format TDX Metro LiveBoard EstimateTime (TDX reports whole minutes)."""
    if raw_val is None:
        return {"seconds": None, "status": "unknown", "label": "無資料", "sort_key": 999999}
    try:
        mins = int(float(raw_val))
    except (TypeError, ValueError):
        return {"seconds": None, "status": "unknown", "label": "無資料", "sort_key": 999999}

    if mins <= 0:
        return {"seconds": 0, "status": "arriving", "label": "進站中", "sort_key": 0}
    sec = mins * 60
    return {
        "seconds": sec,
        "status": "soon" if mins <= 2 else "eta",
        "label": f"{mins} 分鐘",
        "sort_key": sec,
    }


def _format_estimated_seconds_eta(sec: int) -> dict[str, Any]:
    """Format an arrival countdown estimated from an upstream live train."""
    sec = max(0, int(sec))
    if sec <= 25:
        return {"seconds": sec, "status": "arriving", "label": "進站中", "sort_key": sec}
    mins = max(1, round(sec / 60))
    return {
        "seconds": sec,
        "status": "soon" if mins <= 2 else "eta",
        "label": f"約 {mins} 分",
        "sort_key": sec,
    }


def _elapsed_since_iso(iso_str: Any) -> int:
    """Seconds elapsed since a TDX ISO timestamp (clamped 0..45s)."""
    if not iso_str or not isinstance(iso_str, str):
        return 0
    try:
        dt = datetime.fromisoformat(iso_str)
        now = datetime.now(dt.tzinfo)
        return max(0, min(45, int((now - dt).total_seconds())))
    except Exception:
        return 0


class MrtService:
    """Provides MRT station discovery, live train countdowns, and nearby bus transfers."""

    def __init__(self) -> None:
        path = DATA_DIR / "mrt_stations.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        self._by_system: dict[str, list[dict[str, Any]]] = raw
        self._index: dict[tuple[str, str], dict[str, Any]] = {}
        self._code_to_station: dict[tuple[str, str], dict[str, Any]] = {}
        self._line_name_to_code: dict[tuple[str, str, str], str] = {}
        self._line_adj: dict[tuple[str, str], dict[str, list[tuple[str, int]]]] = {}
        self._official_hops: dict[str, dict[str, int]] = {}
        self._official_transfers: dict[str, float] = {}
        times_path = DATA_DIR / "mrt_travel_times.json"
        if times_path.exists():
            try:
                tdata = json.loads(times_path.read_text(encoding="utf-8"))
                self._official_hops = tdata.get("hop_seconds") or {}
                self._official_transfers = tdata.get("trtc_transfer_walk_min") or {}
            except Exception:
                logger.warning("Could not parse mrt_travel_times.json; falling back to distance estimates")
        for sys_id, stations in self._by_system.items():
            for st in stations:
                self._index[(sys_id, st["uid"])] = st
                for c in st.get("codes", []):
                    code = c["code"]
                    line_id = c["line"]
                    self._code_to_station[(sys_id, code)] = st
                    self._line_name_to_code[(sys_id, line_id, st["name"])] = code
        self._build_line_graphs()

    def _build_line_graphs(self) -> None:
        """Build per-line station adjacency with estimated inter-station travel times (seconds)."""
        by_line: dict[tuple[str, str], list[tuple[int, str, str, dict[str, Any]]]] = {}
        for sys_id, stations in self._by_system.items():
            for st in stations:
                for c in st.get("codes", []):
                    code = c["code"]
                    line_id = c["line"]
                    m = CODE_NUM_RE.match(code)
                    if not m:
                        continue
                    num = int(m.group(2))
                    suffix = m.group(3)
                    by_line.setdefault((sys_id, line_id), []).append((num, suffix, code, st))

        def link(
            adj: dict[str, list[tuple[str, int]]],
            sys_id: str,
            c1: str,
            s1: dict[str, Any],
            c2: str,
            s2: dict[str, Any],
        ) -> None:
            dist_m = haversine_m(s1["lat"], s1["lon"], s2["lat"], s2["lon"])
            fallback_sec = int(round(max(85, min(210, dist_m / 11.5 + 38))))
            sys_hops = self._official_hops.get(sys_id) or {}
            fwd_raw = sys_hops.get(f"{c1}>{c2}")
            rev_raw = sys_hops.get(f"{c2}>{c1}")
            fwd_sec = int(max(60, min(420, fwd_raw))) if fwd_raw else (int(max(60, min(420, rev_raw))) if rev_raw else fallback_sec)
            rev_sec = int(max(60, min(420, rev_raw))) if rev_raw else (int(max(60, min(420, fwd_raw))) if fwd_raw else fallback_sec)
            adj.setdefault(c1, []).append((c2, fwd_sec))
            adj.setdefault(c2, []).append((c1, rev_sec))

        for (sys_id, line_id), entries in by_line.items():
            adj: dict[str, list[tuple[str, int]]] = {}
            by_code = {code: st for _, _, code, st in entries}
            main_entries = sorted((n, code, st) for n, sfx, code, st in entries if not sfx and not (sys_id == "TRTC" and line_id == "O" and n >= 50))
            for i in range(len(main_entries) - 1):
                _, c1, s1 = main_entries[i]
                _, c2, s2 = main_entries[i + 1]
                link(adj, sys_id, c1, s1, c2, s2)

            # Branch spur codes (e.g. G03A -> G03, R22A -> R22) connect only to their base code
            for num, sfx, code, st in entries:
                if sfx:
                    base_hit = next((c for n, s2, c, _ in entries if n == num and not s2), None)
                    if base_hit and base_hit in by_code:
                        link(adj, sys_id, base_hit, by_code[base_hit], code, st)

            # TRTC Orange Line Luzhou branch (O50..O54) branches from O12 Daqiaotou
            if sys_id == "TRTC" and line_id == "O":
                luzhou = sorted((n, code, st) for n, sfx, code, st in entries if not sfx and n >= 50)
                if luzhou and "O12" in by_code:
                    link(adj, sys_id, "O12", by_code["O12"], luzhou[0][1], luzhou[0][2])
                    for i in range(len(luzhou) - 1):
                        _, c1, s1 = luzhou[i]
                        _, c2, s2 = luzhou[i + 1]
                        link(adj, sys_id, c1, s1, c2, s2)

            self._line_adj[(sys_id, line_id)] = adj

    def _shortest_line_path(self, sys_id: str, line_id: str, start_code: str, end_code: str) -> Optional[list[str]]:
        adj = self._line_adj.get((sys_id, line_id))
        if not adj or start_code not in adj or end_code not in adj:
            return None
        if start_code == end_code:
            return [start_code]
        q: deque[list[str]] = deque([[start_code]])
        seen = {start_code}
        while q:
            path = q.popleft()
            cur = path[-1]
            for nxt, _ in adj.get(cur, []):
                if nxt == end_code:
                    return [*path, nxt]
                if nxt not in seen:
                    seen.add(nxt)
                    q.append([*path, nxt])
        return None

    def _path_travel_seconds(self, sys_id: str, line_id: str, path: list[str]) -> int:
        adj = self._line_adj.get((sys_id, line_id), {})
        total = 0
        for i in range(len(path) - 1):
            u, v = path[i], path[i + 1]
            hop = next((w for nbr, w in adj.get(u, []) if nbr == v), 120)
            total += hop
        return total

    def _station_directions(self, sys_id: str, line_id: str, code: str) -> list[dict[str, Any]]:
        """Each way a train can leave this station on one line: next station, reachable codes, terminal names."""
        adj = self._line_adj.get((sys_id, line_id)) or {}
        out: list[dict[str, Any]] = []
        for nbr, _ in adj.get(code, []):
            seen = {code, nbr}
            stack = [nbr]
            leaves: list[str] = []
            while stack:
                cur = stack.pop()
                nxt = [n for n, _ in adj.get(cur, []) if n not in seen]
                if not nxt and len(adj.get(cur, [])) <= 1:
                    leaves.append(cur)
                for n in nxt:
                    seen.add(n)
                    stack.append(n)
            seen.discard(code)
            names: list[str] = []
            for leaf in sorted(leaves):
                st = self._code_to_station.get((sys_id, leaf))
                if st and st["name"] not in names:
                    names.append(st["name"])
            out.append({"next_code": nbr, "reach": seen, "terminals": names})
        return out

    def _group_arrivals(
        self, sys_id: str, st: dict[str, Any], arrivals: list[dict[str, Any]], per_dir: int = 3
    ) -> list[dict[str, Any]]:
        """Arrivals by line, then by direction (both directions always listed), soonest first."""
        groups: list[dict[str, Any]] = []
        used: set[int] = set()
        for c in st.get("codes", []):
            line_id = c["line"]
            dirs = []
            for d in self._station_directions(sys_id, line_id, c["code"]):
                term_names = set(d["terminals"])
                trains = []
                for i, a in enumerate(arrivals):
                    if i in used or a["line_id"] != line_id:
                        continue
                    key = (a.get("_dir_key") or ("", ""))[1]
                    if key == d["next_code"] or a.get("dest_id") in d["reach"] or (
                        not a.get("dest_id") and a.get("dest_name") in term_names
                    ):
                        trains.append(a)
                        used.add(i)
                trains.sort(key=lambda x: x["eta"]["sort_key"])
                label = "／".join(d["terminals"]) or d["next_code"]
                dirs.append({"label": f"往 {label}", "trains": trains[:per_dir]})
            if not dirs:
                continue
            groups.append(
                {
                    "line_id": line_id,
                    "line_color": LINE_COLORS.get(line_id, c.get("color") or "#0b8f83"),
                    "code": c["code"],
                    "directions": dirs,
                }
            )
        # Trains not matched to a direction (e.g. terminating here, unknown destination)
        leftovers = [a for i, a in enumerate(arrivals) if i not in used and a["eta"].get("seconds") is not None]
        for a in leftovers:
            g = next((g for g in groups if g["line_id"] == a["line_id"]), None)
            if g is None:
                g = {"line_id": a["line_id"], "line_color": a["line_color"], "code": "", "directions": []}
                groups.append(g)
            label = a.get("trip_headsign") or f"往 {a['dest_name']}"
            d = next((d for d in g["directions"] if d["label"] == label), None)
            if d is None:
                d = {"label": label, "trains": []}
                g["directions"].append(d)
            if len(d["trains"]) < per_dir:
                d["trains"].append(a)
        return [
            {**g, "directions": [{**d, "trains": [{k: v for k, v in t.items() if k != "_dir_key"} for t in d["trains"]]} for d in g["directions"]]}
            for g in groups
        ]

    def list_stations(
        self,
        system: str = "TRTC",
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        query: str = "",
        limit: int = 80,
    ) -> dict[str, Any]:
        sys_id = (system or "TRTC").upper().strip()
        stations = self._by_system.get(sys_id, [])
        q = (query or "").strip().lower()

        items: list[dict[str, Any]] = []
        for st in stations:
            if q:
                code_match = any(q in c["code"].lower() for c in st.get("codes", []))
                if q not in st["name"].lower() and not code_match:
                    continue
            dist_m = (
                round(haversine_m(lat, lon, st["lat"], st["lon"]))
                if lat is not None and lon is not None
                else None
            )
            items.append(
                {
                    **st,
                    "system": sys_id,
                    "distance_m": dist_m,
                    "walk_min": estimate_walk_minutes(dist_m) if dist_m is not None else None,
                }
            )

        if lat is not None and lon is not None:
            items.sort(key=lambda x: (x["distance_m"] if x["distance_m"] is not None else 1e9))

        return {
            "system": sys_id,
            "systems": SYSTEM_META,
            "tdx_configured": tdx_service.is_configured,
            "stations": items[:limit],
        }

    def get_station_detail(self, system: str, station_uid: str) -> Optional[dict[str, Any]]:
        sys_id = (system or "TRTC").upper().strip()
        st = self._index.get((sys_id, station_uid))
        if not st:
            return None

        station_codes = {c["code"] for c in st.get("codes", [])}
        line_to_code = {c["line"]: c["code"] for c in st.get("codes", [])}
        arrivals: list[dict[str, Any]] = []
        line_groups: list[dict[str, Any]] = []
        tdx_error: Optional[str] = None

        if tdx_service.is_configured:
            try:
                board = tdx_service.get_metro_liveboard(sys_id)
                is_position_only = bool(board) and all((r.get("EstimateTime") or 0) == 0 for r in board)
                candidates: list[dict[str, Any]] = []

                for row in board:
                    row_sid = str(row.get("StationID") or "").strip()
                    row_sname = (row.get("StationName") or {}).get("Zh_tw", "").strip()
                    dest_name = (row.get("DestinationStationName") or {}).get("Zh_tw", "").strip()
                    dest_id = str(
                        row.get("DestinationStationID")
                        or row.get("DestinationStaionID")
                        or ""
                    ).strip()
                    line_id = str(row.get("LineID") or "").strip()
                    if not dest_name:
                        dest_name = row.get("TripHeadSign") or "列車"
                    if not dest_id and line_id and dest_name:
                        dest_id = self._line_name_to_code.get((sys_id, line_id, dest_name), "")

                    is_direct = row_sid in station_codes or row_sname == st["name"]
                    target_code = line_to_code.get(line_id)

                    if is_direct:
                        eta = _format_metro_eta(row.get("EstimateTime"))
                        dir_key = dest_id or dest_name
                        if target_code and dest_id:
                            path = self._shortest_line_path(sys_id, line_id, target_code, dest_id)
                            if path and len(path) > 1:
                                dir_key = path[1]
                        candidates.append(
                            {
                                "line_id": line_id,
                                "line_color": LINE_COLORS.get(line_id, "#0b8f83"),
                                "station_id": row_sid,
                                "dest_id": dest_id,
                                "dest_name": dest_name,
                                "trip_headsign": row.get("TripHeadSign") or f"往 {dest_name}",
                                "eta": eta,
                                "stops_away": 0,
                                "train_station": row_sname or st["name"],
                                "estimated": False,
                                "update_time": row.get("UpdateTime"),
                                "_dir_key": (line_id, dir_key),
                            }
                        )
                    elif is_position_only and target_code and row_sid and dest_id:
                        path = self._shortest_line_path(sys_id, line_id, row_sid, dest_id)
                        if not path or target_code not in path:
                            continue
                        idx = path.index(target_code)
                        if idx <= 0:
                            continue
                        travel_sec = self._path_travel_seconds(sys_id, line_id, path[: idx + 1])
                        elapsed = _elapsed_since_iso(row.get("SrcUpdateTime") or row.get("UpdateTime"))
                        est_sec = max(15, travel_sec - elapsed)
                        dir_key = path[idx + 1] if idx + 1 < len(path) else dest_id
                        candidates.append(
                            {
                                "line_id": line_id,
                                "line_color": LINE_COLORS.get(line_id, "#0b8f83"),
                                "station_id": target_code,
                                "dest_id": dest_id,
                                "dest_name": dest_name,
                                "trip_headsign": row.get("TripHeadSign") or f"往 {dest_name}",
                                "eta": _format_estimated_seconds_eta(est_sec),
                                "stops_away": idx,
                                "train_station": row_sname or row_sid,
                                "estimated": True,
                                "update_time": row.get("UpdateTime"),
                                "_dir_key": (line_id, dir_key),
                            }
                        )

                if is_position_only:
                    # Keep at most the closest 2 approaching trains per platform direction
                    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
                    for item in candidates:
                        grouped.setdefault(item["_dir_key"], []).append(item)
                    for group_items in grouped.values():
                        group_items.sort(key=lambda x: x["eta"]["sort_key"])
                        arrivals.extend(group_items[:2])
                    arrivals.sort(key=lambda x: (x["line_id"], x["eta"]["sort_key"], x["dest_name"]))
                else:
                    arrivals.extend(candidates)
                    arrivals.sort(key=lambda x: (x["line_id"], x["dest_name"], x["eta"]["sort_key"]))
                line_groups = self._group_arrivals(sys_id, st, arrivals)
                for item in arrivals:
                    item.pop("_dir_key", None)
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status == 400:
                    tdx_error = "此捷運系統目前 TDX 尚未開放即時看板資料"
                else:
                    logger.exception("TDX liveboard HTTP error for %s", sys_id)
                    tdx_error = "TDX 捷運即時資料暫時無法取得，請稍後再試"
            except Exception:
                logger.exception("TDX liveboard fetch failed for %s", sys_id)
                tdx_error = "TDX 捷運即時資料暫時無法取得，請稍後再試"

        # Nearby Greater Taipei bus stops (for TRTC & northern TYMC stations)
        nearby_bus_stops: list[dict[str, Any]] = []
        if sys_id in ("TRTC", "TYMC") and 24.8 <= st["lat"] <= 25.3:
            try:
                nearby_bus_stops = bus_service.get_nearby_physical_stops(
                    st["lat"], st["lon"], radius_m=280.0, limit=12
                )
            except Exception:
                nearby_bus_stops = []

        return {
            "system": sys_id,
            "station": st,
            "tdx_configured": tdx_service.is_configured,
            "tdx_error": tdx_error,
            "arrivals": arrivals,
            "line_groups": line_groups,
            "nearby_bus_stops": nearby_bus_stops,
        }


mrt_service = MrtService()
