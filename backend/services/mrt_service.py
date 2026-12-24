"""MRT station catalog, TDX arrival countdowns, and nearby bus transfer integration."""

from __future__ import annotations

import json
import logging
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests

from backend.config import DATA_DIR
from backend.geo import estimate_walk_minutes, haversine_m
from backend.services.bus_service import bus_service
from backend.services.tdx_service import tdx_service
from backend.services.transit_timetable import service_time, to_clock, transit_timetables

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8))

CODE_NUM_RE = re.compile(r"^([A-Za-z_]+?)(\d+)([A-Za-z]?)$")

def code_order(code: str) -> tuple[int, int, str]:
    """Order along a line: O1 < O2 < … < O14 < OT1; R4 < R4A < R5; RK1 after R24; C20 < C21A < C21."""
    m = CODE_NUM_RE.match(code)
    if not m:
        return (9, 999, code)
    if code == "C21A":  # 內惟藝術中心 was opened between C20 and C21
        return (1, 20, "Z")
    return (len(m.group(1)), int(m.group(2)), m.group(3).upper())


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
    "LB": "#79bde8",
    "V": "#d0607a",
    "K": "#a08c4a",
}

# Branches leaving a line's main sequence: (system, line) -> [(junction code, branch codes outward)].
# Trains of the "through" branches run on past the junction; the others are shuttles.
LINE_BRANCHES: dict[tuple[str, str], list[tuple[str, list[str], bool]]] = {
    ("TRTC", "O"): [("O12", ["O50", "O51", "O52", "O53", "O54"], True)],  # 蘆洲
    ("TRTC", "G"): [("G03", ["G03A"], False)],  # 小碧潭
    ("TRTC", "R"): [("R22", ["R22A"], False)],  # 新北投
    ("NTDLRT", "V"): [("V09", ["V28", "V27", "V26"], True)],  # 淡海輕軌藍海線
}
TAIPEI_SYSTEMS = ("TRTC", "NTDLRT", "NTALRT")  # planned together as one network

SYSTEM_META: list[dict[str, str]] = [
    {"id": "TRTC", "name": "台北捷運"},
    {"id": "TYMC", "name": "桃園機捷"},
    {"id": "TMRT", "name": "台中捷運"},
    {"id": "KRTC", "name": "高雄捷運"},
    {"id": "KLRT", "name": "高雄輕軌"},
    {"id": "NTDLRT", "name": "淡海輕軌"},
    {"id": "NTALRT", "name": "安坑輕軌"},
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
            branches = LINE_BRANCHES.get((sys_id, line_id), [])
            branch_codes = {c for _, codes, _ in branches for c in codes}
            # Outside Taipei a suffix is a later infill station (R4 < R4A < R5) and a longer prefix an
            # extension past the end (O14 < OT1, R24 < RK1); Taipei's suffix codes are branches.
            main_codes = sorted((code for _, _, code, _ in entries if code not in branch_codes), key=code_order)
            for c1, c2 in zip(main_codes, main_codes[1:]):
                link(adj, sys_id, c1, by_code[c1], c2, by_code[c2])
            for junction, codes, _ in branches:
                chain = [c for c in [junction, *codes] if c in by_code]
                for c1, c2 in zip(chain, chain[1:]):
                    link(adj, sys_id, c1, by_code[c1], c2, by_code[c2])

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

    def train_service(
        self, sys_id: str, line_id: str, code: str, to_code: str, minute: int, day_bit: int
    ) -> Optional[dict[str, Any]]:
        """Official first / last train at `code` going as far as `to_code`; None when nothing is published.

        {"first", "last", "ok", "dest"} in minutes of the service day. A station the operator left out borrows
        its neighbour's times.
        """
        adj = self._line_adj.get((sys_id, line_id)) or {}
        metro = transit_timetables.metro
        if not metro.has_line(sys_id, adj):
            return None

        far = (0, "")  # longest run: its destination is the usual headsign

        def usable(at: str, via: str = "") -> list[tuple[Optional[int], int]]:
            nonlocal far
            out = []
            for dest, dest_name, first, last in metro.rows(sys_id, at, day_bit):
                if line_id == "KL_C":  # circular: every train passes every station
                    out.append((first, last))
                    continue
                path = self._shortest_line_path(sys_id, line_id, at, dest) or []
                if to_code in path and (not via or via in path):
                    out.append((first, last))
                    far = max(far, (len(path), dest_name))
            return out

        hits = usable(code)
        if not hits:
            for nbr, sec in adj.get(code, []):
                hits += [(f + round(sec / 60) if f is not None else None, e + round(sec / 60)) for f, e in usable(nbr, code)]
        if not hits:
            return None
        firsts = [f for f, _ in hits if f is not None]
        first, last = (min(firsts) if firsts else 6 * 60), max(e for _, e in hits)
        return {"first": first, "last": last, "ok": first <= minute <= last, "dest": far[1]}

    def first_last_trains(self, sys_id: str, st: dict[str, Any], now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Today's first and last train per line and direction of one station."""
        minute, day_bit = service_time(now or datetime.now(TAIPEI_TZ))
        out: list[dict[str, Any]] = []
        for c in st.get("codes", []):
            line_id = c["line"]
            base = {"line_id": line_id, "line_color": LINE_COLORS.get(line_id, c.get("color") or "#0b8f83")}
            if line_id == "KL_C":
                rows = transit_timetables.metro.rows(sys_id, c["code"], day_bit)
                if rows:
                    first, last = min(r[2] for r in rows if r[2] is not None), max(r[3] for r in rows)
                    out.append({**base, "dest": "環狀線（兩個方向）", "first": to_clock(first), "last": to_clock(last),
                                "gone": minute > last, "minutes_left": last - minute})
                continue
            for d in self._station_directions(sys_id, line_id, c["code"]):
                ends: list[tuple[str, dict[str, Any]]] = []
                for name in d["terminals"]:
                    end_code = self._line_name_to_code.get((sys_id, line_id, name), "")
                    svc = self.train_service(sys_id, line_id, c["code"], end_code, minute, day_bit)
                    if svc:
                        ends.append((name, svc))
                if not ends:  # e.g. 新北投: the shuttle only goes to the junction
                    svc = self.train_service(sys_id, line_id, c["code"], d["next_code"], minute, day_bit)
                    if svc and svc["dest"]:
                        ends.append((svc["dest"], svc))
                for name, svc in ends:
                    out.append({**base, "dest": name, "first": to_clock(svc["first"]), "last": to_clock(svc["last"]),
                                "gone": minute > svc["last"], "minutes_left": svc["last"] - minute})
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
        if sys_id in (*TAIPEI_SYSTEMS, "TYMC") and 24.8 <= st["lat"] <= 25.3:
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
            "first_last": self.first_last_trains(sys_id, st),
            "nearby_bus_stops": nearby_bus_stops,
        }


mrt_service = MrtService()
