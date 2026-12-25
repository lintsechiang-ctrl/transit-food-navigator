"""Multi-modal Taipei Bus + MRT trip planner with arrival-time priority ranking."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
import heapq
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from backend.geo import bearing_to_zh, estimate_walk_minutes, haversine_m, initial_bearing, with_next_stop
from backend.services.bus_service import bus_service
from backend.services.mrt_service import LINE_BRANCHES, LINE_COLORS, TAIPEI_SYSTEMS, mrt_service
from backend.services.tdx_service import tdx_service
from backend.services.city_transit_service import station_label
from backend.services.coach_service import coach_service
from backend.services.tw_bus_service import TDX_PREFIX_TO_CITY
from backend.services.transit_timetable import service_time, to_clock, transit_timetables

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8))

# Ranking / time-estimate tuning
TRANSFER_PENALTY_MIN = 4  # ranking-only penalty per transfer (not added to displayed time)
MRT_GATE_MIN = 1  # walking through gates / escalators, per station entry or exit
MRT_DEFAULT_WAIT_MIN = 3  # assumed headway wait when no live board applies
DETOUR_RATIO = 0.88  # a transfer hub must be closer to destination than origin
INACTIVE_ETA_STATUSES = frozenset({"not_operating", "last_passed", "no_stop"})
SPECIAL_ROUTE_KEYWORDS = ("965", "觀光巴士", "雙層巴士", "皇冠北海岸", "黃金福隆", "濱海奇基")
EXPRESS_CORRIDOR_ROUTES = frozenset({"912", "949", "905", "906", "907", "909", "913", "915", "935", "936", "937"})

MRT_EXIT_HINTS: dict[str, str] = {
    "台電大樓": "建議走 3 號或 5 號出口轉乘",
    "古亭": "建議走 1 號或 2 號出口（至羅斯福金門街口／和平東路轉乘）",
    "市政府": "建議走 2 號或 3 號出口轉乘",
    "木柵": "1 號出口出站過馬路轉乘",
    "動物園": "建議走 1 號或 2 號出口公車轉乘區",
    "萬芳社區": "1 號出口出站轉乘",
    "萬芳醫院": "單一出口出站即達興隆路站牌",
    "公館": "建議走 1 號或 4 號出口羅斯福路專用道",
    "景美": "建議走 1 號或 2 號出口轉乘",
    "萬隆": "建議走 1 號或 4 號出口轉乘",
    "大坪林": "建議走 3 號或 4 號出口轉乘",
    "七張": "1 號出口北新路轉乘",
    "六張犁": "單一出口至和平東路／基隆路站牌",
    "科技大樓": "單一出口至復興南路站牌",
    "台北101/世貿": "建議走 2 號或 3 號出口信義路專用道",
    "象山": "建議走 1 號或 2 號出口松仁路轉乘",
    "忠孝復興": "建議走 2 號出口轉乘",
    "忠孝新生": "建議走 3 號或 4 號出口忠孝東路轉乘",
    "松江南京": "建議走 4 號或 8 號出口松江路／南京東路轉乘",
    "東門": "建議走 4 號或 5 號出口信義路專用道轉乘",
    "中正紀念堂": "建議走 2 號或 3 號出口羅斯福路轉乘",
    "中山": "建議走 2 號或 3 號出口南京西路轉乘",
    "民權西路": "建議走 1 號或 9 號出口民權西路專用道轉乘",
    "大橋頭": "建議走 1 號或 2 號出口重慶北路轉乘",
    "西門": "建議走 1 號或 6 號出口中華路專用道",
    "台北車站": "建議走 M4／M8 或忠孝西路出口",
    "新埔": "建議走 1 號或 5 號出口轉乘",
    "板橋": "建議走 2 號出口至板橋公車站",
    "頂埔": "建議走 2 號或 4 號出口中央路轉乘",
    "圓山": "建議走 1 號出口至圓山轉運站",
    "劍潭": "建議走 1 號出口至基河路／中山北路站牌",
    "昆陽": "建議走 1 號或 4 號出口忠孝東路轉乘",
    "南港": "建議走 1A 或 2A 出口至南港轉運站",
    "南港展覽館": "建議走 5 號或 6 號出口轉乘",
}


@dataclass(frozen=True)
class PlanClock:
    """When the trip starts. scheduled = the user picked a time, so live data must not be used."""

    start: datetime
    scheduled: bool


# Set by plan_trip; None (direct calls) means "now", without a service-hours check.
_plan_clock: ContextVar[Optional[PlanClock]] = ContextVar("plan_clock", default=None)

# Metro service hours in minutes of day, for lines without official first / last trains (淡海、安坑
# 輕軌). Trains keep running a little past midnight, so a transfer is allowed until METRO_XFER_CLOSE_MIN.
METRO_OPEN_MIN = 5 * 60 + 55
METRO_CLOSE_MIN = 24 * 60
METRO_XFER_CLOSE_MIN = 24 * 60 + 20
METRO_LATE_MIN = 23 * 60 + 30
TIMETABLE_MAX_WAIT_MIN = 120  # a longer wait for a scheduled bus is not a useful plan
COACH_MIN_TRIP_M = 12000.0
COACH_BUFFER_MIN = 5  # be at the stop this long before a scheduled coach
METRO_EARLY_MIN = 10  # arriving this long before the first train is fine: wait on the platform
METRO_TIGHT_MIN = 25  # warn when the last train leaves within this many minutes


def _service_minute(when: datetime) -> int:
    """Minute of the service day: 00:30 -> 1470, so times after midnight compare as late."""
    m = when.hour * 60 + when.minute
    return m + 1440 if m < 3 * 60 else m


def _timetable_next(route: dict[str, Any], when: datetime) -> Optional[dict[str, Any]]:
    """Next departure of a bus outside Taipei from the timetables on disk; None when it has none."""
    uid = str(route.get("route_key") or "")
    if not route.get("nationwide") or not uid.startswith("TDX:") or not route.get("dest_stop_key"):
        return None
    table = transit_timetables.city(TDX_PREFIX_TO_CITY.get(uid[4:7].upper(), ""))
    if table is None:
        return None
    minute, day_bit = service_time(when)
    return table.next_between(
        uid[4:], int(route.get("go_back") or 0), route["stop_key"][4:], route["dest_stop_key"][4:], minute, day_bit
    )


def _with_timetable(route: dict[str, Any], start: datetime, reach_min: int) -> Optional[dict[str, Any]]:
    """The route with its scheduled bus after reaching the pole; None when no more buses run today."""
    when = start + timedelta(minutes=reach_min)
    hit = _timetable_next(route, when)
    if hit is None:
        return route
    if hit.get("ended"):
        return None
    wait = hit["at"] - service_time(when)[0]
    if wait > TIMETABLE_MAX_WAIT_MIN:
        return None
    if hit.get("gap") and wait <= hit["gap"]:
        eta = {"seconds": None, "status": "scheduled", "label": f"約每 {hit['gap']} 分", "sort_key": 900000}
        return {**route, "est_headway_min": hit["gap"], "eta": eta, "approaching_bus": None}
    seconds = (reach_min + wait) * 60
    eta = {"seconds": seconds, "status": "timetable", "label": f"{to_clock(hit['at'])} 班表", "sort_key": seconds}
    out = {**route, "eta": eta, "approaching_bus": None}
    if hit.get("following"):
        out["next_times"] = [to_clock(t) for t in hit["following"]]
    return out


def _label_city_pole(plan: dict[str, Any], leg: dict[str, Any]) -> None:
    """A city pole merges nearby stops: name its side by the routes suggested here, not by one of them."""
    pole, names = leg.get("pole") or {}, [r["next_stop"] for r in leg["routes"] if r.get("nationwide") and r.get("next_stop")]
    if not names or not pole.get("compass"):
        return
    old = str(pole["compass"].get("label") or "")
    compass = with_next_stop(pole["compass"], names)
    leg["pole"] = {**pole, "compass": compass}
    if old and old != compass["label"]:
        for step in plan.get("steps") or []:
            if pole["name"] in str(step.get("text") or ""):
                step["text"] = step["text"].replace(f"（{old}）", f"（{compass['label']}）")


def _side_check(route: dict[str, Any]) -> Optional[dict[str, str]]:
    """What the sign must show at the boarding stop, and what it shows on the wrong side of the road."""
    key, stop = str(route.get("route_key") or ""), str(route.get("stop_key") or "")
    if not route.get("nationwide"):
        return bus_service.side_check(stop)
    table = transit_timetables.city("InterCity" if route.get("coach") else TDX_PREFIX_TO_CITY.get(key[4:7].upper(), ""))
    return table.side_check(key[4:], int(route.get("go_back") or 0), stop[4:]) if table else None


def _bus_runs_at(route: dict[str, Any], when: datetime) -> bool:
    if route.get("nationwide"):
        hit = _timetable_next(route, when)
        if hit is not None:
            return not hit.get("ended") and hit["at"] - service_time(when)[0] <= TIMETABLE_MAX_WAIT_MIN
        # Outside Taipei most routes stop early: without a timetable only suggest them by day
        return 5 * 60 + 30 <= when.hour * 60 + when.minute <= 22 * 60
    runs = bus_service.runs_at(route.get("route_key") or "", route.get("stop_key") or "", when)
    # Unknown timetable: assume it runs, except in the small hours when almost nothing does
    return runs if runs is not None else not (0 <= when.hour < 5)


def _with_official_headway(route: dict[str, Any], when: datetime) -> dict[str, Any]:
    if route.get("nationwide"):
        return route
    gap = bus_service.headway_at(route.get("route_key") or "", route.get("stop_key") or "", when)
    return {**route, "est_headway_min": min(gap, 120)} if gap else route


def _usable_routes(routes: list[dict[str, Any]], reach_min: int = 0) -> list[dict[str, Any]]:
    """Routes the rider can still board on reaching the pole, reach_min minutes into the trip."""
    clock = _plan_clock.get()
    if clock is not None:
        routes = [_with_official_headway(r, clock.start + timedelta(minutes=reach_min)) for r in routes]
    if clock is not None and clock.scheduled:
        at = clock.start + timedelta(minutes=reach_min)
        out = []
        for r in routes:
            if not _bus_runs_at(r, at):
                continue
            plain = {
                **r,
                "eta": {
                    "seconds": None,
                    "status": "scheduled",
                    "label": f"約每 {r.get('est_headway_min') or 12} 分",
                    "sort_key": 900000,
                },
                "approaching_bus": None,
            }
            timed = _with_timetable(plain, clock.start, reach_min)
            if timed is not None:
                out.append(timed)
        return out
    active = [r for r in routes if (r.get("eta") or {}).get("status") not in INACTIVE_ETA_STATUSES]
    if clock is None:
        return active
    at = clock.start + timedelta(minutes=reach_min)

    def _live_catchable(r: dict[str, Any]) -> bool:
        sec = (r.get("eta") or {}).get("seconds")
        return sec is not None and sec >= reach_min * 60 - 20

    out = []
    for r in active:
        if _live_catchable(r):
            out.append(r)
        elif _bus_runs_at(r, at):
            timed = _with_timetable(r, clock.start, reach_min)
            if timed is not None:
                out.append(timed)
    return out


def _metro_leg_runs(leg: dict[str, Any], at: datetime, live_first: bool) -> bool:
    """Follow a metro leg train by train against the official first / last trains.

    Adds ``last_train`` (and ``last_train_left_min``) to each segment. False when a train on the
    way has stopped running (or not started). live_first: the first train is on the board now.
    """
    minute, day_bit = service_time(at)
    t = minute + (0 if leg.get("after_bus") else MRT_GATE_MIN)  # on the platform
    segs = leg.get("segments") or []
    if not segs:
        return live_first or METRO_OPEN_MIN <= t + (leg.get("wait_min") or 0) <= METRO_CLOSE_MIN
    ride_left = max(0, (leg.get("ride_min") or 0) - sum(s.get("est_min") or 0 for s in segs))
    change = ride_left / (len(segs) - 1) if len(segs) > 1 else 0  # walking + waiting per change
    for i, seg in enumerate(segs):
        sys_id = seg.get("system") or (leg.get("from_station") or {}).get("system") or "TRTC"
        svc = mrt_service.train_service(sys_id, seg["line"], seg.get("from_code") or "", seg.get("to_code") or "", round(t), day_bit)
        if svc is not None:
            if not (i == 0 and live_first) and not (svc["first"] - METRO_EARLY_MIN <= t <= svc["last"]):
                return False
            seg["last_train"] = to_clock(svc["last"])
            seg["last_train_left_min"] = round(svc["last"] - t)
        elif not (i == 0 and live_first) and not (METRO_OPEN_MIN <= t <= (METRO_XFER_CLOSE_MIN if i else METRO_CLOSE_MIN)):
            return False
        if i == 0:
            t += leg.get("wait_min") or 0
            if svc is not None:
                t = min(max(t, svc["first"]), max(svc["last"], minute))
        t += (seg.get("est_min") or 0) + change
    return True


def _plan_runs(plan: dict[str, Any], dep_dt: datetime, live_now: bool) -> bool:
    """False when a metro or bus leg would be boarded outside its service hours."""
    for leg in plan.get("legs") or []:
        if leg.get("reach_min") is None:
            continue
        at = dep_dt + timedelta(minutes=leg["reach_min"])
        if leg["type"] == "mrt":
            # a real train is on the board right now
            live = live_now and "進站" in (leg.get("wait_text") or "") and leg["reach_min"] < 30 and not leg.get("after_bus")
            if not _metro_leg_runs(leg, at, live):
                return False
            tight = min((s for s in leg.get("segments") or [] if s.get("last_train_left_min") is not None),
                        key=lambda s: s["last_train_left_min"], default=None)
            if tight and tight["last_train_left_min"] <= METRO_TIGHT_MIN:
                plan["service_note"] = f"{tight['from_name']}站往{tight['headsign']}末班車 {tight['last_train']}，請提早到站"
            elif tight is None and _service_minute(at) >= METRO_LATE_MIN:
                plan["service_note"] = "接近捷運末班，請先確認車站末班車時間"
        elif not live_now and leg["type"] == "bus_pole" and leg.get("routes"):
            if not _bus_runs_at(leg["routes"][0], at):
                return False
    return True


def _trim_first_wait(plan: dict[str, Any]) -> int:
    """Leave later so the first scheduled bus is not waited for too long. Returns the minutes saved."""
    legs = plan["legs"]
    ix = next((i for i, leg in enumerate(legs) if leg["type"] != "walk"), None)
    if ix is None or legs[ix]["type"] != "bus_pole" or legs[ix]["routes"][0]["eta"].get("status") != "timetable":
        return 0
    slack = int(legs[ix]["wait_min"]) - COACH_BUFFER_MIN
    if slack <= 0:
        return 0
    plan["total_min"] -= slack
    legs[ix]["wait_min"] -= slack
    for i, leg in enumerate(legs):
        if i > ix and leg.get("reach_min") is not None:
            leg["reach_min"] -= slack
        if leg["type"] != "bus_pole":
            continue
        kept = []
        for r in leg["routes"]:
            if r["eta"].get("status") == "timetable":
                sec = r["eta"]["seconds"] - slack * 60
                if sec < leg["reach_min"] * 60:
                    continue
                r = {**r, "eta": {**r["eta"], "seconds": sec, "sort_key": sec}}
            kept.append(r)
        leg["routes"] = kept
    return slack


def _coach_access_leg(direction: str, stop: dict[str, Any], access: dict[str, Any]) -> dict[str, Any]:
    """Like _access_leg, worded for a coach stop."""
    leg = _access_leg(direction, {"id": stop["uid"], **stop}, access)
    label = f"「{stop['name']}」" if stop["name"].endswith("站") else f"「{stop['name']}」站牌"
    if direction == "from_station" and access["by"] == "walk":
        leg["text"] = f"從{label}步行至終點"
    else:
        leg["text"] = leg["text"].replace(f"{stop['name']}站", label)
    return leg


def _is_special_route(route: dict[str, Any]) -> bool:
    """Tourist / sightseeing buses have special fares and should not be the default pick."""
    name = route.get("route_name") or ""
    return any(k in name for k in SPECIAL_ROUTE_KEYWORDS)


def _effective_min(plan: dict[str, Any]) -> float:
    """Minutes until arrival for ranking: a train that only runs tomorrow waits overnight first."""
    return plan.get("rank_total_min", plan["total_min"])


def _rank_score(plan: dict[str, Any]) -> float:
    return _effective_min(plan) + TRANSFER_PENALTY_MIN * plan["transfers"]


MAX_PLANS_SHOWN = 10
PER_FAMILY_LIMIT = 2  # same final bus line, same plan kind: show at most this many
MRT_HUB_LIMIT = 16  # MRT stations evaluated as MRT->bus transfer points (each costs one bus search)
MRT_HUB_WALK_M = 420.0  # max walk from MRT exit to the transfer bus pole
_ROUTE_FAMILY_RE = re.compile(r"^[^\d]{0,3}\d+")


def _route_family(route_name: str) -> str:
    """'666烏塗窟' / '666華梵大學' -> '666', '251區' -> '251', '棕18' -> '棕18', '藍2' -> '藍2'."""
    m = _ROUTE_FAMILY_RE.match(route_name or "")
    return m.group(0) if m else (route_name or "")


def _final_bus_family(plan: dict[str, Any]) -> str:
    """Grouping key for the last bus leg: its bus line, or the pole itself when the pole is a
    multi-line hub (e.g. 捷運木柵站 with 660/666/679/795/819), whose 'best' bus changes with
    live ETAs and shouldn't make it collide with single-line options like 南港展覽館+679."""
    bus_legs = [leg for leg in plan.get("legs") or [] if leg.get("type") == "bus_pole"]
    if not bus_legs:
        return plan.get("kind", "")
    last = bus_legs[-1]
    families = {_route_family(r.get("route_name") or "") for r in last.get("routes") or []}
    if len(families) >= 3:
        return f"hub:{(last.get('pole') or {}).get('name', '')}"
    return _route_family(last.get("best_route_name") or "")


def _select_diverse_plans(plans: list[dict[str, Any]], limit: int = MAX_PLANS_SHOWN) -> list[dict[str, Any]]:
    """Keep ranking order but stop one bus line from filling the whole list.

    The same final bus line is shown at most PER_FAMILY_LIMIT times per plan kind (so
    "MRT + 912" appears via 市政府 and 象山, not also via 台北101), which leaves room for
    genuinely different ways home such as 台電大樓/古亭 + 949 or 景美/木柵 + 660/666.
    """
    selected: list[dict[str, Any]] = []
    counts: dict[tuple[str, str], int] = {}
    skipped: list[dict[str, Any]] = []
    for plan in plans:
        key = (plan.get("kind", ""), _final_bus_family(plan))
        if counts.get(key, 0) >= PER_FAMILY_LIMIT:
            skipped.append(plan)
            continue
        counts[key] = counts.get(key, 0) + 1
        selected.append(plan)
        if len(selected) >= limit:
            return selected
    # Few distinct options: top up with the near-duplicates, still in ranking order
    for plan in skipped:
        if len(selected) >= limit:
            break
        selected.append(plan)
    order = {id(p): i for i, p in enumerate(plans)}
    return sorted(selected, key=lambda p: order[id(p)])


def _is_forward_hub(
    from_lat: float, from_lon: float, hub: dict[str, Any], to_lat: float, to_lon: float
) -> bool:
    """Reject hubs that send the rider backwards (e.g. bus south to ride the MRT back north)."""
    origin_to_dest = haversine_m(from_lat, from_lon, to_lat, to_lon)
    hub_to_dest = haversine_m(hub["lat"], hub["lon"], to_lat, to_lon)
    return hub_to_dest < origin_to_dest * DETOUR_RATIO

LINE_NAMES: dict[str, str] = {
    "BL": "板南線",
    "G": "松山新店線",
    "R": "淡水信義線",
    "O": "中和新蘆線",
    "BR": "文湖線",
    "Y": "環狀線",
    "LB": "三鶯線",
    "V": "淡海輕軌",
    "K": "安坑輕軌",
}
# Out-of-station changes: (station code, station code, minutes on foot when no official figure)
STREET_TRANSFERS = (
    ("BL08", "Y17", 9.0), ("BL01", "LB01", 6.0), ("R27", "V01", 4.0), ("Y08", "K09", 5.0),
    ("G13", "BL12", 5.5), ("G13", "R10", 5.5),
)

# Ordered station code sequences per line (main + branches)
_CODE_ORDER_RE = re.compile(r"^([A-Z]+)(\d+)([A-Z]?)$")
BRANCH_SEP = "~"  # "O~1" = trains of the orange line's first branch


def _sort_line_code(code: str) -> tuple[int, str]:
    m = _CODE_ORDER_RE.match(code)
    if not m:
        return (999, code)
    return (int(m.group(2)), m.group(3))


class MrtGraph:
    """Weighted Greater Taipei metro + light-rail graph supporting Dijkstra shortest paths.

    Nodes are (station uid, service). A line with branches has one service per train pattern
    (O: 迴龍–南勢角, O~1: 蘆洲–南勢角; R~1: the 新北投 shuttle), so changing trains at the
    junction counts as a transfer instead of looking like a through ride.
    """

    def __init__(self, stations: list[dict[str, Any]]) -> None:
        self.stations: dict[str, dict[str, Any]] = {}
        self.by_code: dict[str, dict[str, Any]] = {}
        self.nodes: dict[tuple[str, str], str] = {}  # (uid, service) -> code
        self.edges: dict[tuple[str, str], list[tuple[tuple[str, str], float, int, int]]] = {}
        self.services: dict[str, list[str]] = {}  # service -> station codes in running order
        self._services_at: dict[str, list[str]] = {}  # uid -> services

        self._official_hops: dict[str, int] = (mrt_service._official_hops.get("TRTC") or {})
        self._official_transfers: dict[str, float] = (mrt_service._official_transfers or {})

        line_codes: dict[str, list[str]] = {}
        line_of: dict[str, str] = {}
        for st in stations:
            self.stations[st["uid"]] = st
            for c in st.get("codes") or []:
                self.by_code[c["code"]] = st
                line_of[c["code"]] = c["line"]
                line_codes.setdefault(c["line"], []).append(c["code"])

        branches_of = {line: rows for (sys_id, line), rows in LINE_BRANCHES.items() if sys_id in TAIPEI_SYSTEMS}
        for line, codes in line_codes.items():
            rows = branches_of.get(line, [])
            branch_codes = {c for _, chain, _ in rows for c in chain}
            main = sorted((c for c in codes if c not in branch_codes), key=_sort_line_code)
            self.services[line] = main
            for n, (junction, chain, through) in enumerate(rows, 1):
                if junction not in main:
                    continue
                trunk = main[: main.index(junction) + 1] if through else [junction]
                self.services[f"{line}{BRANCH_SEP}{n}"] = [*trunk, *(c for c in chain if c in self.by_code)]

        for svc, codes in self.services.items():
            for c in codes:
                uid = self.by_code[c]["uid"]
                self.nodes[(uid, svc)] = c
                self._services_at.setdefault(uid, []).append(svc)
            for c1, c2 in zip(codes, codes[1:]):
                n1, n2 = (self.by_code[c1]["uid"], svc), (self.by_code[c2]["uid"], svc)
                self._add_track_pair(n1, c1, n2, c2, self.base_line(svc))

        # Changes inside a station: official walking minutes + platform wait
        for uid, svcs in self._services_at.items():
            for s1 in svcs:
                for s2 in svcs:
                    l1, l2 = self.base_line(s1), self.base_line(s2)
                    if s1 == s2:
                        continue
                    code = self.nodes[(uid, s1)]
                    if l1 == l2 and code not in {row[0] for row in branches_of.get(l1, [])}:
                        continue  # same line, same platform: only worth it at the junction
                    w = self._transfer_minutes(code, self.nodes[(uid, s2)], fallback_walk=1.0 if l1 == l2 else 3.0)
                    self.edges.setdefault((uid, s1), []).append(((uid, s2), w, 0, 1))

        for c1, c2, walk in STREET_TRANSFERS:
            if c1 not in self.by_code or c2 not in self.by_code:
                continue
            u1, u2 = self.by_code[c1]["uid"], self.by_code[c2]["uid"]
            w = self._transfer_minutes(c1, c2, fallback_walk=walk)
            for s1 in (x for x in self._services_at[u1] if self.base_line(x) == line_of[c1]):
                for s2 in (x for x in self._services_at[u2] if self.base_line(x) == line_of[c2]):
                    self._add_bi_edge((u1, s1), (u2, s2), weight=w, stops=0, transfers=1)

    @staticmethod
    def base_line(svc: str) -> str:
        return svc.split(BRANCH_SEP)[0]

    def _transfer_minutes(self, c1: str, c2: str, fallback_walk: float = 3.0) -> float:
        walk = self._official_transfers.get(f"{c1}>{c2}")
        if walk is None:
            walk = self._official_transfers.get(f"{c2}>{c1}")
        if walk is None:
            walk = fallback_walk
        # Cross-platform / short transfers (<=2m walk) add ~1.5m effective wait; longer halls add ~2.0m
        wait_part = 1.5 if walk <= 2.0 else 2.0
        to_line = (_CODE_ORDER_RE.match(c2) or [None, ""])[1]
        wait_part = {"V": 6.0, "K": 6.0, "LB": 4.0, "Y": 3.5}.get(to_line, wait_part)  # longer headways
        return round(float(walk) + wait_part, 1)

    def _add_track_pair(
        self,
        n1: tuple[str, str],
        c1: str,
        n2: tuple[str, str],
        c2: str,
        line: str,
        default_w: Optional[float] = None,
    ) -> None:
        w12 = self._track_minutes(n1[0], n2[0], c1, c2, line, default_w)
        w21 = self._track_minutes(n2[0], n1[0], c2, c1, line, default_w)
        self.edges.setdefault(n1, []).append((n2, w12, 1, 0))
        self.edges.setdefault(n2, []).append((n1, w21, 1, 0))

    def _track_minutes(
        self,
        uid1: str,
        uid2: str,
        c1: str = "",
        c2: str = "",
        line: str = "",
        default_w: Optional[float] = None,
    ) -> float:
        if c1 and c2:
            sec = self._official_hops.get(f"{c1}>{c2}") or self._official_hops.get(f"{c2}>{c1}")
            if sec and 45 <= sec <= 420:
                return round(sec / 60.0, 2)
        if default_w is not None:
            return default_w
        s1, s2 = self.stations[uid1], self.stations[uid2]
        d = haversine_m(s1["lat"], s1["lon"], s2["lat"], s2["lon"])
        speed = 450.0 if line == "BR" else 390.0 if line == "Y" else 330.0 if line in ("V", "K") else 530.0
        return max(1.7, round(d / speed + 0.4, 1))

    def _add_bi_edge(
        self, n1: tuple[str, str], n2: tuple[str, str], weight: float, stops: int, transfers: int
    ) -> None:
        self.edges.setdefault(n1, []).append((n2, weight, stops, transfers))
        self.edges.setdefault(n2, []).append((n1, weight, stops, transfers))

    def _headsign(self, line: str, from_code: str, to_code: str) -> str:
        """Where the trains going that way end; several when more than one pattern serves the ride."""
        ends: list[str] = []
        for svc, codes in self.services.items():
            if self.base_line(svc) != line or from_code not in codes or to_code not in codes:
                continue
            end = codes[-1] if codes.index(to_code) > codes.index(from_code) else codes[0]
            name = self.by_code[end]["name"]
            if name not in ends:
                ends.append(name)
        return "／".join(ends) or LINE_NAMES.get(line, line)

    def shortest_path(self, origin_uid: str, dest_uid: str) -> Optional[dict[str, Any]]:
        cached = self._shortest_path_cached(origin_uid, dest_uid)
        if cached is None:
            return None
        return {**cached, "segments": [dict(s) for s in cached["segments"]]}

    @lru_cache(maxsize=4096)
    def _shortest_path_cached(self, origin_uid: str, dest_uid: str) -> Optional[dict[str, Any]]:
        if origin_uid == dest_uid:
            return None
        origin_st = self.stations.get(origin_uid)
        dest_st = self.stations.get(dest_uid)
        if not origin_st or not dest_st:
            return None

        pq: list[tuple[float, int, int, tuple[str, str]]] = []
        best: dict[tuple[str, str], tuple[float, int, int]] = {}
        parent: dict[tuple[str, str], Optional[tuple[tuple[str, str], float, int, int]]] = {}

        for svc in self._services_at.get(origin_uid, []):
            start_node = (origin_uid, svc)
            best[start_node] = (0.0, 0, 0)
            parent[start_node] = None
            heapq.heappush(pq, (0.0, 0, 0, start_node))

        target_node: Optional[tuple[str, str]] = None
        while pq:
            cost, xfer, stps, cur = heapq.heappop(pq)
            if cur[0] == dest_uid:
                target_node = cur
                break
            if best.get(cur, (1e9, 99, 999)) < (cost, xfer, stps):
                continue
            for nxt, w, ds, dx in self.edges.get(cur, ()):
                ncost = cost + w
                nxfer = xfer + dx
                nstps = stps + ds
                # Small preference for fewer transfers on near-ties
                score_cur = best.get(nxt)
                if score_cur is None or (ncost, nxfer, nstps) < score_cur:
                    best[nxt] = (ncost, nxfer, nstps)
                    parent[nxt] = (cur, w, ds, dx)
                    heapq.heappush(pq, (ncost, nxfer, nstps, nxt))

        if target_node is None:
            return None

        # Reconstruct path
        steps: list[tuple[tuple[str, str], tuple[str, str], float, int, int]] = []
        cur = target_node
        while parent.get(cur) is not None:
            prev, w, ds, dx = parent[cur]  # type: ignore[misc]
            steps.append((prev, cur, w, ds, dx))
            cur = prev
        steps.reverse()

        # Group contiguous steps on same line into clean segments
        segments: list[dict[str, Any]] = []
        for n_from, n_to, w, ds, dx in steps:
            if dx > 0:
                continue  # interchange hop
            svc = n_from[1]
            line = self.base_line(svc)
            if segments and segments[-1]["service"] == svc:
                seg = segments[-1]
                seg["to_uid"] = n_to[0]
                seg["to_name"] = self.stations[n_to[0]]["name"]
                seg["to_code"] = self.nodes[n_to]
                seg["stops"] += ds
                seg["raw_min"] += w
            else:
                segments.append(
                    {
                        "service": svc,
                        "line": line,
                        "line_name": LINE_NAMES.get(line, line),
                        "color": LINE_COLORS.get(line, "#0b8f83"),
                        "from_uid": n_from[0],
                        "from_name": self.stations[n_from[0]]["name"],
                        "from_code": self.nodes[n_from],
                        "to_uid": n_to[0],
                        "to_name": self.stations[n_to[0]]["name"],
                        "to_code": self.nodes[n_to],
                        "stops": ds,
                        "raw_min": w,
                    }
                )

        if not segments:
            return None

        for seg in segments:
            seg["est_min"] = max(2, round(seg["raw_min"]))
            seg["system"] = self.stations[seg["from_uid"]].get("system", "TRTC")
            seg["headsign"] = self._headsign(seg["line"], seg["from_code"], seg["to_code"])
            seg.pop("raw_min", None)
            seg.pop("service", None)

        total_cost, total_xfer, total_stops = best[target_node]
        return {
            "ride_min": max(2, round(total_cost)),
            "transfers": total_xfer,
            "total_stops": total_stops,
            "segments": segments,
        }


# ---- Intercity THSR / TRA timed with the real daily timetables ----
RAIL_BOARDING_BUFFER_MIN = {"THSR": 5, "TRA": 3}  # reach the platform this early
RAIL_ESTIMATED_WAIT_MIN = {"THSR": 15, "TRA": 20}  # only used when no timetable is available
RAIL_NON_PASSENGER_MARKERS = ("環島", "基地")  # round-island tour codes / depots, not for ordinary riders
RAIL_MAX_STATION_M = {"THSR": 40000, "TRA": 20000}
RAIL_MAJOR_GRADES = ("0", "1")  # TRA 特等／一等站 (臺北、臺中、萬華、板橋…); THSR rows carry no grade
STATION_WALK_MAX_M = 900  # farther than this, assume a local bus / MRT / taxi to the station


def _rail_candidates(rail_service: Any, mode: str, lat: float, lon: float) -> list[dict[str, Any]]:
    """3 nearest passenger stations plus up to 2 major ones (where express trains stop) in reach.

    Only-local stops near the target (e.g. 松竹 for 逢甲) would otherwise hide 臺中, where
    the 自強 / 普悠瑪 trains stop.
    """
    raw = rail_service.list_stations(mode=mode, lat=lat, lon=lon, limit=40).get("stations") or []
    stations = [
        s
        for s in raw
        if s.get("distance_m") is not None and not any(k in (s.get("name") or "") for k in RAIL_NON_PASSENGER_MARKERS)
    ]
    if not stations:
        return []
    nearest = stations[0]["distance_m"]
    limit_m = min(RAIL_MAX_STATION_M[mode], max(nearest * 2, nearest + 3000))
    in_reach = [s for s in stations if s["distance_m"] <= limit_m]
    picked = in_reach[:3]
    majors = [s for s in in_reach[3:] if str(s.get("grade") or "") in RAIL_MAJOR_GRADES]
    return (picked + majors[:2]) or stations[:1]


def _station_access(dist_m: Optional[float]) -> dict[str, Any]:
    """Minutes between a point and a rail station: walk when close, else local transit / taxi."""
    d = float(dist_m or 0)
    if d <= STATION_WALK_MAX_M:
        return {"by": "walk", "minutes": estimate_walk_minutes(d) if d > 40 else 0, "walk_m": round(d * 1.25), "dist_m": round(d)}
    # Local bus / MRT incl. waiting averages ~15 km/h door to door in Taiwanese cities
    return {"by": "transit", "minutes": min(90, 8 + round(d / 250.0)), "walk_m": 300, "dist_m": round(d)}


def _access_leg(direction: str, station: dict[str, Any], access: dict[str, Any]) -> dict[str, Any]:
    name = station["name"]
    if access["by"] == "walk":
        text = f"步行前往{name}站" if direction == "to_station" else f"出{name}站後步行至終點"
        return {"type": "walk", "text": text, "distance_m": access["walk_m"], "minutes": access["minutes"]}
    km = f"{access['dist_m'] / 1000:.1f}"
    shuttle = access.get("shuttle")
    if access["by"] == "taxi":
        why = (
            "台鐵接駁已收班" if access.get("late_reason") == "shuttle_ended"
            else "深夜公車／捷運多已收班"
        )
        text = (
            f"搭計程車前往{name}站（約 {km} 公里；{why}）"
            if direction == "to_station"
            else f"從{name}站搭計程車前往終點（約 {km} 公里；{why}）"
        )
    elif shuttle:
        text = (
            f"從{name}站轉台鐵{shuttle['station_name']}站 {shuttle['dep_time']} 開的"
            f"{shuttle['train_type'] or '列車'} {shuttle['train_no']} 次進市區，再前往終點（約 {km} 公里）"
        )
        if shuttle.get("tight"):
            text += f"・轉乘只有 {shuttle['change_min']} 分，下車請直接前往台鐵月台"
    else:
        text = (
            f"前往{name}站（約 {km} 公里，搭捷運／公車或計程車）"
            if direction == "to_station"
            else f"從{name}站前往終點（約 {km} 公里，轉乘當地捷運／公車或計程車）"
        )
    extra: dict[str, Any] = {}
    if access["by"] == "taxi":
        extra = {"by": "taxi", "late_reason": access.get("late_reason")}
    elif shuttle:
        extra = {"shuttle": shuttle}
    return {
        **extra,
        "type": "station_access",
        "direction": direction,
        "station_id": station["id"],
        "station_name": name,
        "distance_m": access["dist_m"],
        "minutes": access["minutes"],
        "text": text,
    }


# THSR stations whose town-centre link is a TRA shuttle: THSR id -> (TRA id, TRA name)
THSR_TRA_LINKS = {
    "1030": ("1194", "六家"),
    "1035": ("3160", "豐富"),
    "1040": ("3340", "新烏日"),
    "1060": ("4272", "沙崙"),
    "1070": ("4340", "新左營"),
}
THSR_TRA_LINK_WALK_MIN = 5  # THSR gate -> TRA platform (connected stations)
THSR_TRA_LINK_TIGHT_MIN = 8  # less time than this to change: warn the rider
THSR_TRA_LINK_MAX_WAIT_MIN = 60
# Local buses / MRT have mostly stopped in this window (minutes past midnight, wraps)
LATE_NIGHT_START_MIN = 23 * 60 + 30
LATE_NIGHT_END_MIN = 5 * 60 + 30


def _is_late_night(minute_of_day: int) -> bool:
    m = minute_of_day % 1440
    return m >= LATE_NIGHT_START_MIN or m < LATE_NIGHT_END_MIN


def _taxi_access(access: dict[str, Any], reason: str) -> dict[str, Any]:
    d = access["dist_m"]
    # ~30 km/h door to door plus a few minutes to get a car
    return {**access, "by": "taxi", "minutes": min(90, 5 + round(d / 500.0)), "walk_m": 0, "late_reason": reason}


def _timed_egress(
    rail_service: Any, mode: str, station: dict[str, Any], egress: dict[str, Any], train_date: str, arr_min: int
) -> dict[str, Any]:
    """Check the ride from the arrival station at the real arrival time.

    THSR stations linked to town by a TRA shuttle use that line's real next departure; any
    other non-walking ride after ~23:30 is assumed to be by taxi.
    """
    if egress["by"] != "transit":
        return egress
    link = THSR_TRA_LINKS.get(str(station["id"])) if mode == "THSR" else None
    if link:
        deps = rail_service.next_departures(
            "TRA", link[0], train_date, arr_min + THSR_TRA_LINK_WALK_MIN, THSR_TRA_LINK_MAX_WAIT_MIN, limit=1
        )
        if deps:
            dep = deps[0]
            wait = dep["dep_min"] - arr_min
            return {**egress, "minutes": max(egress["minutes"], wait + egress["minutes"] - 8), "shuttle": {
                "station_id": link[0], "station_name": link[1], "train_no": dep["train_no"],
                "train_type": dep["train_type"], "dep_time": dep["dep_time"],
                "change_min": wait, "tight": wait < THSR_TRA_LINK_TIGHT_MIN,
            }}
        if deps is not None:
            return _taxi_access(egress, "shuttle_ended")
    if _is_late_night(arr_min):
        return _taxi_access(egress, "late_night")
    return egress


def _timed_access(access: dict[str, Any], leave_min: int) -> dict[str, Any]:
    """Getting to the station very late at night / before the first buses: by taxi."""
    if access["by"] == "transit" and _is_late_night(leave_min):
        return _taxi_access(access, "late_night")
    return access


def _best_rail_itinerary(
    rail_service: Any,
    mode: str,
    orig_list: list[dict[str, Any]],
    dest_list: list[dict[str, Any]],
    t_mode: str,
    when: datetime,
) -> Optional[dict[str, Any]]:
    """Pick the best real train over the candidate station pairs; None if no timetable answer."""
    buffer = RAIL_BOARDING_BUFFER_MIN[mode]
    midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
    when_min = when.hour * 60 + when.minute
    best: Optional[dict[str, Any]] = None
    best_key: Optional[tuple[float, int]] = None
    for o_st in orig_list:
        access = _station_access(o_st["distance_m"])
        for d_st in dest_list:
            if o_st["id"] == d_st["id"]:
                continue
            egress = _station_access(d_st["distance_m"])
            for day_offset in ((0, -1) if t_mode == "arrive" else (0, 1)):
                train_date = (midnight + timedelta(days=day_offset)).strftime("%Y-%m-%d")
                if t_mode == "arrive":
                    trips = rail_service.find_trips(
                        mode, o_st["id"], d_st["id"], train_date,
                        latest_arr_min=when_min - egress["minutes"] - day_offset * 1440, limit=1,
                    )
                else:
                    earliest = when_min + access["minutes"] + buffer - day_offset * 1440
                    trips = rail_service.find_trips(
                        mode, o_st["id"], d_st["id"], train_date, earliest_dep_min=max(0, earliest), limit=1,
                    )
                if not trips:
                    continue  # None (no timetable) or [] (no train): try the other day
                trip = trips[0]
                base = day_offset * 1440
                # Arrive-by, or no train left today: leave just in time for the train instead of
                # telling the rider to set off now and wait at the station overnight.
                if t_mode == "arrive" or day_offset > 0:
                    leave_min = base + trip["dep_min"] - access["minutes"] - buffer
                else:
                    leave_min = when_min
                acc = _timed_access(access, leave_min)
                if acc is not access and (t_mode == "arrive" or day_offset > 0):
                    leave_min = base + trip["dep_min"] - acc["minutes"] - buffer
                egr = _timed_egress(rail_service, mode, d_st, egress, train_date, trip["arr_min"])
                arrive_min = base + trip["arr_min"] + egr["minutes"]
                xfers = (acc["by"] == "transit") + (egr["by"] == "transit") + bool(trip["transfer"])
                # now / depart: arrive earliest; arrive-by: leave latest. Fewer transfers breaks ties.
                key = (-leave_min, xfers) if t_mode == "arrive" else (arrive_min, xfers)
                if best_key is None or key < best_key:
                    best_key = key
                    best = {
                        "origin": o_st,
                        "dest": d_st,
                        "access": acc,
                        "egress": egr,
                        "trip": trip,
                        "train_date": train_date,
                        "day_offset": day_offset,
                        "transfers": xfers,
                        "rank_min": arrive_min - when_min if t_mode != "arrive" else None,
                        "leave_dt": midnight + timedelta(minutes=leave_min),
                        "arrive_dt": midnight + timedelta(minutes=arrive_min),
                    }
                break  # this pair has a train on the preferred day
    return best


def _timed_rail_plan(mode: str, icon: str, label: str, km: float, it: dict[str, Any]) -> dict[str, Any]:
    o_st, d_st, trip = it["origin"], it["dest"], it["trip"]
    xfer = trip.get("transfer")
    train_txt = f"{trip['train_type']} {trip['train_no']} 次"
    summary = f"搭{train_txt}，{trip['dep_time']} 從「{o_st['name']}站」出發，{trip['arr_time']} 到「{d_st['name']}站」（車程 {trip['duration_min']} 分）"
    if xfer:
        summary += f"，在{xfer['station']['name']}站轉乘 {xfer['leg2']['train_type']} {xfer['leg2']['train_no']} 次"
    if it["day_offset"] > 0:
        summary = f"今天已沒有合適班次，最早是明天這班：{summary}"
    total_min = max(1, round((it["arrive_dt"] - it["leave_dt"]).total_seconds() / 60))
    return {
        "id": f"intercity:{mode}:{o_st['id']}:{d_st['id']}",
        "kind": "intercity_rail",
        "kind_label": f"{icon} 跨縣市{label}",
        "total_min": total_min,
        "transfers": it["transfers"],
        "total_walk_m": it["access"]["walk_m"] + it["egress"]["walk_m"],
        "summary_text": f"{summary}・跨縣市約 {round(km)} 公里",
        "fixed_departure_dt": it["leave_dt"],
        "fixed_arrival_dt": it["arrive_dt"],
        "next_day": it["day_offset"] > 0,
        **({"rank_total_min": it["rank_min"]} if it["day_offset"] > 0 and it["rank_min"] is not None else {}),
        "legs": [
            _access_leg("to_station", o_st, it["access"]),
            {
                "type": "intercity_rail",
                "mode": mode,
                "label": label,
                "estimated": False,
                "origin_id": o_st["id"],
                "origin_name": o_st["name"],
                "origin_dist_m": o_st["distance_m"],
                "dest_id": d_st["id"],
                "dest_name": d_st["name"],
                "dest_dist_m": d_st["distance_m"],
                "train_no": trip["train_no"],
                "train_type": trip["train_type"],
                "dep_time": trip["dep_time"],
                "arr_time": trip["arr_time"],
                "ride_min": trip["duration_min"],
                "est_ride_min": trip["duration_min"],
                "transfer": xfer,
                "next_day": it["day_offset"] > 0,
                "target_date": it["train_date"],
            },
            _access_leg("from_station", d_st, it["egress"]),
        ],
    }


def taipei_metro_stations() -> list[dict[str, Any]]:
    return [{**st, "system": sys_id} for sys_id in TAIPEI_SYSTEMS for st in mrt_service._by_system.get(sys_id, [])]


class PlannerService:
    """Combines Greater Taipei direct buses, Taipei MRT, and Bus<->MRT transfer options."""

    def __init__(self) -> None:
        self._graph = MrtGraph(taipei_metro_stations())
        self._mrt_list = list(self._graph.stations.values())
        self._plan_lock = threading.Lock()
        self._plan_cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._hub_index_built_at: float = -1.0
        self._pole_to_mrt_hubs: dict[str, list[str]] = {}

    def _get_pole_to_mrt_hubs(self, idx: Any) -> dict[str, list[str]]:
        """Precompute bus pole -> nearby MRT station UIDs (<=420m) whenever StaticBusIndex rebuilds."""
        built_at = float(getattr(idx, "built_at", 0.0) or 0.0)
        if built_at == self._hub_index_built_at and self._pole_to_mrt_hubs:
            return self._pole_to_mrt_hubs
        mapping: dict[str, list[str]] = {}
        # Use idx.poles (dict pole_id -> pole) if available
        poles_dict = getattr(idx, "physical_by_id", None) or {}
        for pid, pole in poles_dict.items():
            plat, plon = pole.get("lat"), pole.get("lon")
            if plat is None or plon is None:
                continue
            hits: list[str] = []
            for hub in self._mrt_list:
                if abs(plat - hub["lat"]) > 0.0045 or abs(plon - hub["lon"]) > 0.0045:
                    continue
                if haversine_m(plat, plon, hub["lat"], hub["lon"]) <= 420.0:
                    hits.append(hub["uid"])
            if hits:
                mapping[pid] = hits
        self._pole_to_mrt_hubs = mapping
        self._hub_index_built_at = built_at
        return mapping

    def _nearest_mrt_stations(
        self, lat: float, lon: float, max_dist_m: float, limit: int = 3
    ) -> list[tuple[float, dict[str, Any]]]:
        hits: list[tuple[float, dict[str, Any]]] = []
        for st in self._mrt_list:
            d = haversine_m(lat, lon, st["lat"], st["lon"])
            if d <= max_dist_m:
                hits.append((d, st))
        hits.sort(key=lambda x: x[0])
        return hits[:limit]

    @staticmethod
    def _headway_wait(system: str, line: str, fallback: int, reach_min: int = 0) -> int:
        """Average wait from the official headway at that time of day."""
        clock = _plan_clock.get()
        minute, day_bit = service_time((clock.start if clock else datetime.now(TAIPEI_TZ)) + timedelta(minutes=reach_min))
        return transit_timetables.metro.wait_min(system, line, minute, day_bit) or fallback

    def _estimate_mrt_wait_min(
        self,
        origin_uid: str,
        first_line: str,
        from_code: str = "",
        to_code: str = "",
        reach_min: int = 0,
    ) -> tuple[int, str]:
        clock = _plan_clock.get()
        system = (self._graph.stations.get(origin_uid) or {}).get("system", "TRTC")
        usual = self._headway_wait(system, first_line, 6 if system != "TRTC" else 3, reach_min)
        usual_text = f"約 {usual} 分（預估班距）"
        if not tdx_service.is_configured or (clock is not None and clock.scheduled) or system != "TRTC":
            return usual, usual_text
        try:
            st = self._graph.stations[origin_uid]
            codes = {c["code"] for c in st.get("codes", [])}
            want_next = ""
            if from_code and to_code:
                path = mrt_service._shortest_line_path("TRTC", first_line, from_code, to_code)
                if path and len(path) > 1:
                    want_next = path[1]

            board = tdx_service.get_metro_liveboard("TRTC")
            # TDX Metro LiveBoard EstimateTime is reported in whole minutes (not seconds)
            mins_all: list[int] = []
            mins_dir: list[int] = []
            mins_short: list[int] = []  # right direction, but terminates before our stop
            for row in board:
                row_sid = str(row.get("StationID") or "").strip()
                row_sname = (row.get("StationName") or {}).get("Zh_tw", "").strip()
                if row_sid not in codes and row_sname != st["name"]:
                    continue
                if str(row.get("LineID") or "") != first_line:
                    continue
                raw_est = row.get("EstimateTime")
                if raw_est is None:
                    continue
                est_min = max(0, int(round(float(raw_est))))
                dest_id = ""
                if want_next and from_code:
                    dest_id = str(row.get("DestinationStationID") or row.get("DestinationStaionID") or "").strip()
                    if not dest_id:
                        dest_name = (row.get("DestinationStationName") or {}).get("Zh_tw", "").strip()
                        dest_id = mrt_service._line_name_to_code.get(("TRTC", first_line, dest_name), "")
                    if dest_id:
                        rpath = mrt_service._shortest_line_path("TRTC", first_line, from_code, dest_id)
                        if rpath and len(rpath) > 1 and rpath[1] == want_next:
                            (mins_dir if to_code in rpath else mins_short).append(est_min)
                if not dest_id:
                    mins_all.append(est_min)
            if mins_short and not mins_dir:
                w = min(mins_short) + usual
                return w, f"約 {w} 分（預估班距，前一班不到這站）"
            chosen = mins_dir or mins_all
            if chosen:
                best_min = min(chosen)
                return max(1, best_min), ("進站中" if best_min <= 0 else f"約 {best_min} 分進站")
        except Exception:
            logger.debug("Live MRT wait estimation skipped")
        return usual, usual_text

    @staticmethod
    def _pick_bus_wait_and_best(
        routes: list[dict[str, Any]], reach_pole_min: int, multi_route_pool: bool = False
    ) -> tuple[int, dict[str, Any]]:
        """Pick the route that gets the rider off the bus soonest.

        reach_pole_min is how many minutes from now the rider will be standing at the pole,
        so live ETAs (relative to now) can be compared against it. When multi_route_pool=True
        (e.g. a transfer stop or multi-bus corridor where several routes share the pole),
        combined headway frequency is used for routes with comparable ride times.
        """
        pool = [r for r in routes if not _is_special_route(r)] or routes
        reach_sec = reach_pole_min * 60

        def _single_wait(r: dict[str, Any]) -> int:
            hw = r.get("est_headway_min")
            if hw is None:
                return 6
            return max(3, min(60, round(hw * 0.55)))

        def _effective_wait(r: dict[str, Any]) -> int:
            if not multi_route_pool or len(pool) <= 1:
                return _single_wait(r)
            # Pool routes at the same pole whose ride time is within +6 min of this route
            peers = [p for p in pool if p["est_ride_min"] <= r["est_ride_min"] + 6]
            if len(peers) <= 1:
                return _single_wait(r)
            freq_sum = sum(1.0 / max(5.0, float(p.get("est_headway_min") or 12.0)) for p in peers)
            if freq_sum <= 0:
                return _single_wait(r)
            return max(2, min(60, round(0.55 / freq_sum)))

        def _route_wait_min(r: dict[str, Any]) -> tuple[int, int]:
            eta_sec = r["eta"]["seconds"]
            if r["eta"].get("status") == "timetable":
                return max(0, round((eta_sec - reach_sec) / 60)), eta_sec
            live_w: Optional[int] = None
            # Transfer stops (reach >= 10m) require at least a 60s safety buffer to catch a live bus;
            # origin stops allow a 20s brisk-walk margin.
            min_catch_sec = reach_sec + 60 if reach_pole_min >= 10 else reach_sec - 20
            if eta_sec is not None and eta_sec >= min_catch_sec:
                live_w = max(1, round((eta_sec - reach_sec) / 60))

            if reach_pole_min >= 10 or r["eta"].get("status") == "scheduled":
                # Future transfer stop: later departures will arrive at corridor headway;
                # never wait 70–170m for a long-horizon EstimateTime outlier.
                eff_w = _effective_wait(r)
                w = min(live_w, eff_w) if live_w is not None else eff_w
                return w, (eta_sec if live_w is not None else reach_sec + w * 60)

            # Origin pole (< 10 min walk): trust the live countdown up to 25m (frequent
            # routes) or up to 60m for low-frequency routes whose real gap is that long;
            # beyond that it is treated as an outlier and compared against the headway so
            # a 71m route never beats a frequent trunk line whose bus just left.
            hw = int(r.get("est_headway_min") or 12)
            trust_cap = max(25, min(60, round(hw * 1.5)))
            if live_w is not None and live_w <= trust_cap:
                return live_w, eta_sec
            next_w = min(trust_cap, max(5, hw))
            w = min(live_w, next_w) if live_w is not None else next_w
            return w, reach_sec + w * 60

        scored = []
        for r in pool:
            w_min, sort_sec = _route_wait_min(r)
            # Routes sharing the pole share one wait: name the frequent one, not one that rarely comes
            rare = 0.0 if r["eta"].get("seconds") is not None else min(6.0, float(r.get("est_headway_min") or 12) / 15)
            scored.append((w_min + r["est_ride_min"] + rare, sort_sec + r["est_ride_min"] * 60, r["est_ride_min"], w_min, r))
        scored.sort(key=lambda x: (x[0], x[1], x[2]))
        _, _, _, best_wait, best = scored[0]
        return best_wait, best

    @staticmethod
    def _routes_best_first(routes: list[dict[str, Any]], best: dict[str, Any]) -> list[dict[str, Any]]:
        """Put the recommended route first, keep the rest in ETA order."""
        return [best] + [r for r in routes if r is not best]

    @staticmethod
    def _first_pole_with_routes(poles: list[dict[str, Any]]) -> Optional[tuple[dict[str, Any], list[dict[str, Any]]]]:
        for pole in poles[:4]:
            routes = _usable_routes(pole.get("routes") or [])
            if routes:
                return pole, routes
        return None

    def _pick_best_pole_option(
        self,
        poles: list[dict[str, Any]],
        base_reach_min: int,
        multi_route_pool: bool = True,
    ) -> Optional[tuple[dict[str, Any], list[dict[str, Any]], int, dict[str, Any]]]:
        """Evaluate up to 6 nearby poles and return the one that arrives at destination fastest."""
        best_choice: Optional[tuple[int, int, dict[str, Any], list[dict[str, Any]], int, dict[str, Any]]] = None
        for pole in poles[:6]:
            reach_min = base_reach_min + pole["walk_min"]
            routes = _usable_routes(pole.get("routes") or [], reach_min)
            if not routes:
                continue
            wait_min, best_bus = self._pick_bus_wait_and_best(
                routes, reach_min, multi_route_pool=multi_route_pool
            )
            walk2_m = best_bus.get("dest_distance_m") or 0
            walk2_min = estimate_walk_minutes(walk2_m) if walk2_m > 40 else 0
            sub_total = pole["walk_min"] + wait_min + best_bus["est_ride_min"] + walk2_min
            total_walk = pole["distance_m"] + walk2_m
            cand = (sub_total, total_walk, pole, routes, wait_min, best_bus)
            if best_choice is None or (cand[0], cand[1]) < (best_choice[0], best_choice[1]):
                best_choice = cand
        if best_choice is None:
            return None
        _, _, pole, routes, wait_min, best_bus = best_choice
        return pole, routes, wait_min, best_bus

    def _build_bus_direct_plans(
        self, direct_res: dict[str, Any]
    ) -> list[dict[str, Any]]:
        candidates: list[tuple[set[str], dict[str, Any]]] = []
        for pole in (direct_res.get("poles") or [])[:8]:
            routes = _usable_routes(pole.get("routes") or [], pole["walk_min"])
            if not routes:
                continue
            walk1_min = pole["walk_min"]
            wait_min, best = self._pick_bus_wait_and_best(routes, walk1_min, multi_route_pool=True)
            routes = self._routes_best_first(routes, best)
            walk2_m = best.get("dest_distance_m") or 0
            walk2_min = estimate_walk_minutes(walk2_m) if walk2_m > 30 else 0
            total_min = walk1_min + wait_min + best["est_ride_min"] + walk2_min
            total_walk_m = pole["distance_m"] + walk2_m
            route_set = {r["route_name"] for r in routes}
            preview_names = "／".join(r["route_name"] for r in routes[:3]) + (
                f" 等 {len(routes)} 路" if len(routes) > 3 else ""
            )

            candidates.append(
                (
                    route_set,
                    {
                        "id": f"bus:{pole['pole_id']}",
                        "kind": "bus_direct",
                        "kind_label": f"🚌 直達公車（{len(routes)}路可搭）",
                        "total_min": total_min,
                        "transfers": 0,
                        "total_walk_m": total_walk_m,
                        "summary_text": f"在「{pole['name']}（{pole['compass']['short']}）」搭 {preview_names}",
                        "legs": [
                            {
                                "type": "walk",
                                "text": f"步行至公車站「{pole['name']}（{pole['compass']['label']}）」",
                                "distance_m": pole["distance_m"],
                                "minutes": walk1_min,
                            },
                            {
                                "type": "bus_pole",
                                "pole": {
                                    "pole_id": pole["pole_id"],
                                    "name": pole["name"],
                                    "address": pole["address"],
                                    "compass": pole["compass"],
                                    "lat": pole["lat"],
                                    "lon": pole["lon"],
                                    "distance_m": pole["distance_m"],
                                    "walk_min": pole["walk_min"],
                                    "summary": f"同站共 {len(routes)} 路直達・建議先搭 {best['route_name']}",
                                },
                                "routes": routes,
                                "best_route_name": best["route_name"],
                                "reach_min": walk1_min,
                                "wait_min": wait_min,
                                "ride_min": best["est_ride_min"],
                            },
                            *(
                                [
                                    {
                                        "type": "walk",
                                        "text": f"從「{best['dest_stop_name']}」步行至終點",
                                        "distance_m": walk2_m,
                                        "minutes": walk2_min,
                                    }
                                ]
                                if walk2_m > 40
                                else []
                            ),
                        ],
                    },
                )
            )

        # Sort by nearest/fastest boarding pole first, then drop downstream poles that only
        # repeat routes already available at a closer/faster stop.
        candidates.sort(key=lambda item: (item[1]["total_min"], item[1]["total_walk_m"]))
        plans: list[dict[str, Any]] = []
        covered_routes: set[str] = set()
        for rset, plan in candidates:
            if covered_routes and rset.issubset(covered_routes):
                continue
            plans.append(plan)
            covered_routes.update(rset)
            if len(plans) >= 3:
                break
        return plans

    def _build_mrt_plans(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> list[dict[str, Any]]:
        orig_mrts = self._nearest_mrt_stations(from_lat, from_lon, max_dist_m=1100.0, limit=2)
        dest_mrts = self._nearest_mrt_stations(to_lat, to_lon, max_dist_m=1100.0, limit=2)
        if not orig_mrts or not dest_mrts:
            return []

        best_plan: Optional[dict[str, Any]] = None
        for d1, o_st in orig_mrts:
            for d2, d_st in dest_mrts:
                if o_st["uid"] == d_st["uid"]:
                    continue
                path = self._graph.shortest_path(o_st["uid"], d_st["uid"])
                if not path:
                    continue
                walk1_min = estimate_walk_minutes(d1)
                walk2_min = estimate_walk_minutes(d2) if d2 > 40 else 0
                first_seg = path["segments"][0]
                wait_min, wait_text = self._estimate_mrt_wait_min(
                    o_st["uid"],
                    first_seg["line"],
                    first_seg.get("from_code", ""),
                    first_seg.get("to_code", ""),
                )
                total_min = walk1_min + MRT_GATE_MIN + wait_min + path["ride_min"] + MRT_GATE_MIN + walk2_min
                total_walk_m = round(d1 + d2)
                plan = {
                    "id": f"mrt:{o_st['uid']}->{d_st['uid']}",
                    "kind": "mrt",
                    "kind_label": "🚇 搭乘捷運" + ("（直達）" if path["transfers"] == 0 else f"（轉乘{path['transfers']}次）"),
                    "total_min": total_min,
                    "transfers": path["transfers"],
                    "total_walk_m": total_walk_m,
                    "summary_text": f"捷運 {o_st['name']} → {d_st['name']}（{path['total_stops']} 站）",
                    "legs": [
                        {
                            "type": "walk",
                            "text": f"步行至捷運「{o_st['name']}站」",
                            "distance_m": round(d1),
                            "minutes": walk1_min,
                        },
                        {
                            "type": "mrt",
                            "from_station": {"uid": o_st["uid"], "system": o_st.get("system", "TRTC"), "name": o_st["name"], "lat": o_st["lat"], "lon": o_st["lon"], "codes": o_st["codes"]},
                            "to_station": {"uid": d_st["uid"], "system": d_st.get("system", "TRTC"), "name": d_st["name"], "lat": d_st["lat"], "lon": d_st["lon"], "codes": d_st["codes"]},
                            "reach_min": walk1_min,
                            "wait_min": wait_min,
                            "wait_text": wait_text,
                            "ride_min": path["ride_min"],
                            "transfers": path["transfers"],
                            "total_stops": path["total_stops"],
                            "segments": path["segments"],
                        },
                        *(
                            [
                                {
                                    "type": "walk",
                                    "text": f"從捷運「{d_st['name']}站」步行至終點",
                                    "distance_m": round(d2),
                                    "minutes": walk2_min,
                                }
                            ]
                            if d2 > 40
                            else []
                        ),
                    ],
                }
                if best_plan is None or plan["total_min"] < best_plan["total_min"]:
                    best_plan = plan

        return [best_plan] if best_plan else []

    @staticmethod
    def _diverse_mrt_hubs(
        candidates: list[tuple[float, dict[str, Any]]], per_line: int = 5, max_total: int = 20
    ) -> list[dict[str, Any]]:
        """Pick top stations on EACH MRT line so one branch doesn't crowd out express hubs."""
        counts: dict[str, int] = {}
        selected: list[dict[str, Any]] = []
        for _, st in candidates:
            lines = [c["line"] for c in (st.get("codes") or [])] or ["?"]
            if any(counts.get(ln, 0) < per_line for ln in lines):
                selected.append(st)
                for ln in lines:
                    counts[ln] = counts.get(ln, 0) + 1
            if len(selected) >= max_total:
                break
        return selected

    def _origin_bus_reachable_mrt_hubs(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float, d_st: dict[str, Any], limit: int = 18
    ) -> list[dict[str, Any]]:
        """Discover MRT hubs actually reached by origin bus routes (e.g. 949 -> 台電大樓/古亭)."""
        idx = bus_service._static
        if idx is None:
            return []
        origin_poles = bus_service._query_grid_poles(idx, from_lat, from_lon, 550.0)
        if not origin_poles:
            return []
        pole_to_hubs = self._get_pole_to_mrt_hubs(idx)
        best_ride_to_hub: dict[str, float] = {}
        for _, opole in origin_poles[:10]:
            for r in opole["routes"]:
                rk, gb, r_pos = r["route_key"], r["go_back"], r.get("pos", 0)
                r_cum = bus_service.get_cum_min(rk, gb, r_pos, r.get("cum_min", 0.0))
                arr = idx.route_stops.get(rk, {}).get(gb, [])
                for st in arr[r_pos + 1 :]:
                    hub_uids = pole_to_hubs.get(st.get("pole_id") or "")
                    if not hub_uids:
                        continue
                    st_cum = bus_service.get_cum_min(rk, gb, st.get("pos", 0), st.get("cum_min", 0.0))
                    ride = max(2.0, st_cum - r_cum)
                    for uid in hub_uids:
                        if uid != d_st["uid"] and ride < best_ride_to_hub.get(uid, 1e9):
                            best_ride_to_hub[uid] = ride
        scored: list[tuple[float, dict[str, Any]]] = []
        for uid, bus_min in best_ride_to_hub.items():
            hub = self._graph.stations.get(uid)
            if not hub or haversine_m(from_lat, from_lon, hub["lat"], hub["lon"]) < 500.0:
                continue
            if not _is_forward_hub(from_lat, from_lon, hub, to_lat, to_lon):
                continue
            path = self._graph.shortest_path(uid, d_st["uid"])
            if not path:
                continue
            scored.append((bus_min + path["ride_min"] + TRANSFER_PENALTY_MIN * path["transfers"], hub))
        scored.sort(key=lambda x: x[0])
        return [st for _, st in scored[:limit]]

    def _build_bus_to_mrt_plans(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> list[dict[str, Any]]:
        dest_mrts = self._nearest_mrt_stations(to_lat, to_lon, max_dist_m=1100.0, limit=3)
        if not dest_mrts:
            return []
        # Keep closest station plus at most 1 nearby station serving a different MRT line
        picked_dests = [dest_mrts[0]]
        first_lines = {c["line"] for c in dest_mrts[0][1].get("codes", [])}
        for d_alt, st_alt in dest_mrts[1:]:
            alt_lines = {c["line"] for c in st_alt.get("codes", [])}
            if d_alt <= dest_mrts[0][0] + 350.0 and not alt_lines.issubset(first_lines):
                picked_dests.append((d_alt, st_alt))
                break

        d2_primary, d_st_primary = picked_dests[0]
        hubs = self._origin_bus_reachable_mrt_hubs(from_lat, from_lon, to_lat, to_lon, d_st_primary, limit=18)
        if not hubs:
            # Candidate MRT hubs near origin across all nearby MRT lines (up to 12km for express buses like 912/949)
            hub_candidates = [
                (d_hub, st)
                for d_hub, st in self._nearest_mrt_stations(from_lat, from_lon, max_dist_m=12000.0, limit=28)
                if st["uid"] != d_st_primary["uid"] and d_hub >= 500.0
            ]
            if not hub_candidates:
                return []
            hubs = self._diverse_mrt_hubs(hub_candidates, per_line=4, max_total=16)

        best_by_corridor: dict[tuple[str, str], dict[str, Any]] = {}
        for hub in hubs:
            if not _is_forward_hub(from_lat, from_lon, hub, to_lat, to_lon):
                continue
            # Pick the best destination MRT station among picked_dests for this hub
            best_dest_pair = None
            for d2_cand, d_st_cand in picked_dests:
                if hub["uid"] == d_st_cand["uid"]:
                    continue
                mp = self._graph.shortest_path(hub["uid"], d_st_cand["uid"])
                if not mp:
                    continue
                w2_cand = estimate_walk_minutes(d2_cand) if d2_cand > 40 else 0
                sc = mp["ride_min"] + TRANSFER_PENALTY_MIN * mp["transfers"] + w2_cand
                if best_dest_pair is None or sc < best_dest_pair[0]:
                    best_dest_pair = (sc, d2_cand, d_st_cand, mp)
            if best_dest_pair is None:
                continue
            _, d2, d_st, mrt_path = best_dest_pair
            bus_leg = bus_service.plan_direct_buses(
                from_lat, from_lon, hub["lat"], hub["lon"], from_radius_m=550.0, to_radius_m=420.0
            )
            picked = self._pick_best_pole_option(bus_leg.get("poles") or [], base_reach_min=0, multi_route_pool=True)
            if picked is None:
                continue
            pole, routes, bus_wait_min, best_bus = picked

            walk1_min = pole["walk_min"]
            routes = self._routes_best_first(routes, best_bus)
            walk2_min = estimate_walk_minutes(d2) if d2 > 40 else 0
            walk_to_station_min = estimate_walk_minutes(best_bus.get("dest_distance_m") or 0)
            xfer_min = walk_to_station_min + MRT_GATE_MIN + self._headway_wait(
                hub.get("system", "TRTC"), mrt_path["segments"][0]["line"], MRT_DEFAULT_WAIT_MIN,
                walk1_min + bus_wait_min + best_bus["est_ride_min"],
            )
            total_min = (
                walk1_min
                + bus_wait_min
                + best_bus["est_ride_min"]
                + xfer_min
                + mrt_path["ride_min"]
                + MRT_GATE_MIN
                + walk2_min
            )
            total_walk_m = round(pole["distance_m"] + best_bus.get("dest_distance_m", 0) + d2)
            preview_names = "／".join(r["route_name"] for r in routes[:3]) + (
                f" 等 {len(routes)} 路" if len(routes) > 3 else ""
            )

            plan = {
                "id": f"b2m:{pole['pole_id']}->{hub['uid']}->{d_st['uid']}",
                "kind": "bus_to_mrt",
                "kind_label": f"🚌→🚇 公車轉捷運（經 {hub['name']}）",
                "total_min": total_min,
                "transfers": 1 + mrt_path["transfers"],
                "total_walk_m": total_walk_m,
                "summary_text": f"搭 {preview_names} 到「捷運{hub['name']}」轉乘至「{d_st['name']}」",
                "legs": [
                    {
                        "type": "walk",
                        "text": f"步行至公車站「{pole['name']}（{pole['compass']['label']}）」",
                        "distance_m": pole["distance_m"],
                        "minutes": walk1_min,
                    },
                    {
                        "type": "bus_pole",
                        "pole": {
                            "pole_id": pole["pole_id"],
                            "name": pole["name"],
                            "address": pole["address"],
                            "compass": pole["compass"],
                            "lat": pole["lat"],
                            "lon": pole["lon"],
                            "distance_m": pole["distance_m"],
                            "walk_min": pole["walk_min"],
                            "summary": f"同站共 {len(routes)} 路車可達捷運{hub['name']}站",
                        },
                        "routes": routes,
                        "best_route_name": best_bus["route_name"],
                        "reach_min": walk1_min,
                        "wait_min": bus_wait_min,
                        "ride_min": best_bus["est_ride_min"],
                    },
                    {
                        "type": "mrt",
                        "after_bus": True,
                        "reach_min": walk1_min + bus_wait_min + best_bus["est_ride_min"],
                        "from_station": {"uid": hub["uid"], "system": hub.get("system", "TRTC"), "name": hub["name"], "lat": hub["lat"], "lon": hub["lon"], "codes": hub["codes"]},
                        "to_station": {"uid": d_st["uid"], "system": d_st.get("system", "TRTC"), "name": d_st["name"], "lat": d_st["lat"], "lon": d_st["lon"], "codes": d_st["codes"]},
                        "wait_min": xfer_min,
                        "wait_text": f"下車步行進站＋候車約 {xfer_min} 分",
                        "ride_min": mrt_path["ride_min"],
                        "transfers": mrt_path["transfers"],
                        "total_stops": mrt_path["total_stops"],
                        "segments": mrt_path["segments"],
                    },
                    *(
                        [
                            {
                                "type": "walk",
                                "text": f"從捷運「{d_st['name']}站」步行至終點",
                                "distance_m": round(d2),
                                "minutes": walk2_min,
                            }
                        ]
                        if d2 > 40
                        else []
                    ),
                ],
            }
            first_line = mrt_path["segments"][0]["line"]
            is_exp = bus_service.is_express_route(best_bus["route_key"]) or best_bus["route_name"] in EXPRESS_CORRIDOR_ROUTES
            bus_bucket = best_bus["route_name"] if is_exp else "local"
            corridor_key = (first_line, bus_bucket)
            prev = best_by_corridor.get(corridor_key)
            if prev is None or _rank_score(plan) < _rank_score(prev):
                best_by_corridor[corridor_key] = plan

        ranked = sorted(best_by_corridor.values(), key=_rank_score)
        return ranked[:6]

    def _bus_reachable_hubs(
        self,
        o_st: dict[str, Any],
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        limit: int = MRT_HUB_LIMIT,
    ) -> list[dict[str, Any]]:
        """MRT stations that have a bus pole (within a short walk) on a route reaching the
        destination, ranked by a rough MRT + walk + bus time. Data-driven, so hubs such as
        古亭/台電大樓 (949), 市政府 (912) and 木柵 (660/666) are found without hard-coding."""
        reach = bus_service.reachable_pole_rides(to_lat, to_lon)
        if not reach:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for st in self._mrt_list:
            if st["uid"] == o_st["uid"]:
                continue
            if haversine_m(st["lat"], st["lon"], to_lat, to_lon) < 500.0:
                continue  # the plain MRT plan already covers stations next to the destination
            if not _is_forward_hub(from_lat, from_lon, st, to_lat, to_lon):
                continue
            bus_mins = [
                reach[pid] + dist / 75.0
                for dist, pid in bus_service.pole_ids_near(st["lat"], st["lon"], MRT_HUB_WALK_M)
                if pid in reach
            ]
            if not bus_mins:
                continue
            path = self._graph.shortest_path(o_st["uid"], st["uid"])
            if not path:
                continue
            est = path["ride_min"] + TRANSFER_PENALTY_MIN * path["transfers"] + min(bus_mins)
            scored.append((est, st))
        scored.sort(key=lambda x: x[0])
        return [st for _, st in scored[:limit]]

    def _build_mrt_to_bus_plans(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> list[dict[str, Any]]:
        orig_mrts = self._nearest_mrt_stations(from_lat, from_lon, max_dist_m=1050.0, limit=3)
        if not orig_mrts:
            return []
        picked_origs = [orig_mrts[0]]
        first_lines = {c["line"] for c in orig_mrts[0][1].get("codes", [])}
        for d_alt, st_alt in orig_mrts[1:]:
            alt_lines = {c["line"] for c in st_alt.get("codes", [])}
            if d_alt <= orig_mrts[0][0] + 350.0 and not alt_lines.issubset(first_lines):
                picked_origs.append((d_alt, st_alt))
                break

        d1_primary, o_st_primary = picked_origs[0]

        hubs = self._bus_reachable_hubs(o_st_primary, from_lat, from_lon, to_lat, to_lon)
        if not hubs:
            # Destination outside bus-route data: fall back to "MRT stations near the destination"
            hub_candidates = [
                (d_hub + 0.45 * haversine_m(from_lat, from_lon, st["lat"], st["lon"]), st)
                for d_hub, st in self._nearest_mrt_stations(to_lat, to_lon, max_dist_m=12500.0, limit=36)
                if st["uid"] != o_st_primary["uid"] and d_hub >= 500.0
            ]
            hub_candidates.sort(key=lambda x: x[0])
            hubs = self._diverse_mrt_hubs(hub_candidates, per_line=5, max_total=22)
        if not hubs:
            return []

        best_by_corridor: dict[tuple[str, str], dict[str, Any]] = {}
        for hub in hubs:
            if not _is_forward_hub(from_lat, from_lon, hub, to_lat, to_lon):
                continue
            best_orig_pair = None
            for d1_cand, o_st_cand in picked_origs:
                if o_st_cand["uid"] == hub["uid"]:
                    continue
                mp = self._graph.shortest_path(o_st_cand["uid"], hub["uid"])
                if not mp:
                    continue
                w1_cand = estimate_walk_minutes(d1_cand)
                sc = w1_cand + mp["ride_min"] + TRANSFER_PENALTY_MIN * mp["transfers"]
                if best_orig_pair is None or sc < best_orig_pair[0]:
                    best_orig_pair = (sc, d1_cand, o_st_cand, mp)
            if best_orig_pair is None:
                continue
            _, d1, o_st, mrt_path = best_orig_pair
            walk1_min = estimate_walk_minutes(d1)
            first_seg = mrt_path["segments"][0]
            mrt_wait_min, mrt_wait_text = self._estimate_mrt_wait_min(
                o_st["uid"],
                first_seg["line"],
                first_seg.get("from_code", ""),
                first_seg.get("to_code", ""),
            )
            base_after_mrt_min = walk1_min + MRT_GATE_MIN + mrt_wait_min + mrt_path["ride_min"] + MRT_GATE_MIN

            bus_leg = bus_service.plan_direct_buses(
                hub["lat"], hub["lon"], to_lat, to_lon, from_radius_m=460.0, to_radius_m=600.0
            )
            picked = self._pick_best_pole_option(
                bus_leg.get("poles") or [], base_reach_min=base_after_mrt_min, multi_route_pool=True
            )
            if picked is None:
                continue
            pole, routes, bus_wait_min, best_bus = picked
            routes = self._routes_best_first(routes, best_bus)

            reach_pole_min = base_after_mrt_min + pole["walk_min"]
            walk2_m = best_bus.get("dest_distance_m") or 0
            walk2_min = estimate_walk_minutes(walk2_m) if walk2_m > 40 else 0
            total_min = reach_pole_min + bus_wait_min + best_bus["est_ride_min"] + walk2_min
            total_walk_m = round(d1 + pole["distance_m"] + walk2_m)

            exit_hint = MRT_EXIT_HINTS.get(hub["name"], "")
            preview_names = "／".join(r["route_name"] for r in routes[:3]) + (
                f" 等 {len(routes)} 路" if len(routes) > 3 else ""
            )
            pole_summary = (
                f"{exit_hint}・走 {pole['distance_m']}m 至「{pole['name']}」轉乘（{len(routes)} 路可達）"
                if exit_hint
                else f"出站走 {pole['distance_m']}m 至「{pole['name']}」・共 {len(routes)} 路車直達終點"
            )

            plan = {
                "id": f"m2b:{o_st['uid']}->{hub['uid']}->{pole['pole_id']}",
                "kind": "mrt_to_bus",
                "kind_label": f"🚇→🚌 捷運轉公車（經 {hub['name']}）",
                "total_min": total_min,
                "transfers": 1 + mrt_path["transfers"],
                "total_walk_m": total_walk_m,
                "summary_text": (
                    f"搭捷運至「{hub['name']}」（{exit_hint}）轉 {preview_names}"
                    if exit_hint
                    else f"搭捷運至「{hub['name']}」出站轉 {preview_names}"
                ),
                "legs": [
                    {
                        "type": "walk",
                        "text": f"步行至捷運「{o_st['name']}站」",
                        "distance_m": round(d1),
                        "minutes": walk1_min,
                    },
                    {
                        "type": "mrt",
                        "from_station": {"uid": o_st["uid"], "system": o_st.get("system", "TRTC"), "name": o_st["name"], "lat": o_st["lat"], "lon": o_st["lon"], "codes": o_st["codes"]},
                        "to_station": {"uid": hub["uid"], "system": hub.get("system", "TRTC"), "name": hub["name"], "lat": hub["lat"], "lon": hub["lon"], "codes": hub["codes"]},
                        "reach_min": walk1_min,
                        "wait_min": mrt_wait_min,
                        "wait_text": mrt_wait_text,
                        "ride_min": mrt_path["ride_min"],
                        "transfers": mrt_path["transfers"],
                        "total_stops": mrt_path["total_stops"],
                        "segments": mrt_path["segments"],
                        "exit_hint": exit_hint,
                    },
                    {
                        "type": "bus_pole",
                        "pole": {
                            "pole_id": pole["pole_id"],
                            "name": pole["name"],
                            "address": pole["address"],
                            "compass": pole["compass"],
                            "lat": pole["lat"],
                            "lon": pole["lon"],
                            "distance_m": pole["distance_m"],
                            "walk_min": pole["walk_min"],
                            "summary": pole_summary,
                        },
                        "routes": routes,
                        "best_route_name": best_bus["route_name"],
                        "reach_min": reach_pole_min,
                        "wait_min": bus_wait_min,
                        "ride_min": best_bus["est_ride_min"],
                    },
                    *(
                        [
                            {
                                "type": "walk",
                                "text": f"從「{best_bus['dest_stop_name']}」步行至終點",
                                "distance_m": walk2_m,
                                "minutes": walk2_min,
                            }
                        ]
                        if walk2_m > 40
                        else []
                    ),
                ],
            }
            # One plan per (bus line, MRT station). Grouping by MRT *line* used to let
            # 動物園+236區 hide 木柵+660 (both on 文湖線); _select_diverse_plans in plan_trip
            # now trims near-duplicates across the whole list instead.
            corridor_key = (hub["uid"], pole["pole_id"])

            prev = best_by_corridor.get(corridor_key)
            if prev is None or _rank_score(plan) < _rank_score(prev):
                best_by_corridor[corridor_key] = plan

        ranked = sorted(best_by_corridor.values(), key=_rank_score)
        # Keep more than the top few: plan_trip's diversity pass decides what to show,
        # so slower-but-different options (e.g. 古亭/台電大樓 + 949) aren't lost here.
        return ranked[:12]

    def _build_bus_to_bus_plans(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        direct_route_names: set[str],
    ) -> list[dict[str, Any]]:
        """Find 1-transfer Bus->Bus corridors across the full stop graph (e.g. 風動石, 博嘉國小, 捷運木柵站)."""
        # Routes that already go direct are excluded from leg 1: transferring off a
        # direct bus is never the better plan.
        clock = _plan_clock.get()
        raw_xfers = bus_service.plan_bus_transfers(
            from_lat=from_lat,
            from_lon=from_lon,
            to_lat=to_lat,
            to_lon=to_lon,
            exclude_route_names=direct_route_names,
            **({"scheduled": True} if clock is not None and clock.scheduled else {}),
        )
        return self._bus_to_bus_from_groups(raw_xfers, direct_route_names)

    def _bus_to_bus_from_groups(
        self, raw_xfers: list[dict[str, Any]], direct_route_names: set[str]
    ) -> list[dict[str, Any]]:
        """Turn transfer groups (origin pole, transfer pole, leg 1 / leg 2 routes) into plans."""
        if not raw_xfers:
            return []

        scored_candidates: list[tuple[float, int, set[str], str, dict[str, Any]]] = []
        for grp in raw_xfers:
            pole1 = grp["origin_pole"]
            pole2 = grp["xfer_pole"]
            routes1 = _usable_routes(grp["leg1_routes"], grp["origin_walk_min"])
            non_direct1 = [r for r in routes1 if r["route_name"] not in direct_route_names]
            if not non_direct1:
                continue

            walk1_min = grp["origin_walk_min"]
            wait1_min, best1 = self._pick_bus_wait_and_best(non_direct1, walk1_min, multi_route_pool=True)
            routes1_sorted = self._routes_best_first(non_direct1, best1)

            xfer_walk_m = grp["xfer_walk_m"]
            xfer_walk_min = estimate_walk_minutes(xfer_walk_m) if xfer_walk_m > 30 else 0
            reach_pole2_min = walk1_min + wait1_min + best1["est_ride_min"] + max(1, xfer_walk_min)
            routes2 = _usable_routes(grp["leg2_routes"], reach_pole2_min)
            if not routes2:
                continue
            wait2_min, best2 = self._pick_bus_wait_and_best(routes2, reach_pole2_min, multi_route_pool=True)
            routes2_sorted = self._routes_best_first(routes2, best2)

            walk3_m = best2.get("dest_distance_m") or 0
            walk3_min = estimate_walk_minutes(walk3_m) if walk3_m > 40 else 0
            total_min = (
                walk1_min
                + wait1_min
                + best1["est_ride_min"]
                + xfer_walk_min
                + wait2_min
                + best2["est_ride_min"]
                + walk3_min
            )
            total_walk_m = round(grp["origin_dist"] + xfer_walk_m + walk3_m)

            leg1_preview = "／".join(r["route_name"] for r in routes1_sorted[:3]) + (
                f"等{len(routes1_sorted)}路" if len(routes1_sorted) > 3 else ""
            )
            leg2_preview = "／".join(r["route_name"] for r in routes2_sorted[:4]) + (
                f"等{len(routes2_sorted)}路" if len(routes2_sorted) > 4 else ""
            )
            same_stop = xfer_walk_m <= 30
            kind_label = (
                f"🚌→🚌 同站轉乘（於 {pole2['name']}）"
                if same_stop
                else f"🚌→🚌 公車轉乘（於 {pole2['name']}）"
            )
            xfer_note = "原站牌直接轉乘" if same_stop else f"步行 {xfer_walk_m}m 轉乘"

            plan = {
                "id": f"b2b:{pole1['pole_id']}->{pole2['pole_id']}",
                "kind": "bus_to_bus",
                "kind_label": kind_label,
                "total_min": total_min,
                "transfers": 1,
                "total_walk_m": total_walk_m,
                "summary_text": f"搭 {leg1_preview} 至「{pole2['name']}」{xfer_note} {leg2_preview}",
                "legs": [
                    {
                        "type": "walk",
                        "text": f"步行至公車站「{pole1['name']}（{pole1['compass']['label']}）」",
                        "distance_m": grp["origin_dist"],
                        "minutes": walk1_min,
                    },
                    {
                        "type": "bus_pole",
                        "pole": {
                            "pole_id": pole1["pole_id"],
                            "name": pole1["name"],
                            "address": pole1["address"],
                            "compass": pole1["compass"],
                            "lat": pole1["lat"],
                            "lon": pole1["lon"],
                            "distance_m": grp["origin_dist"],
                            "walk_min": walk1_min,
                            "summary": f"同站共 {len(routes1_sorted)} 路車可達「{pole2['name']}」（建議搭 {best1['route_name']}）",
                        },
                        "routes": routes1_sorted,
                        "best_route_name": best1["route_name"],
                        "reach_min": walk1_min,
                        "wait_min": wait1_min,
                        "ride_min": best1["est_ride_min"],
                    },
                    *(
                        [
                            {
                                "type": "walk",
                                "text": f"下車步行轉乘至「{pole2['name']}（{pole2['compass']['label']}）」",
                                "distance_m": xfer_walk_m,
                                "minutes": xfer_walk_min,
                            }
                        ]
                        if xfer_walk_m > 30
                        else []
                    ),
                    {
                        "type": "bus_pole",
                        "pole": {
                            "pole_id": pole2["pole_id"],
                            "name": pole2["name"],
                            "address": pole2["address"],
                            "compass": pole2["compass"],
                            "lat": pole2["lat"],
                            "lon": pole2["lon"],
                            "distance_m": xfer_walk_m,
                            "walk_min": xfer_walk_min,
                            "summary": f"{xfer_note}・同站共 {len(routes2_sorted)} 路車直達終點",
                        },
                        "routes": routes2_sorted,
                        "best_route_name": best2["route_name"],
                        "reach_min": reach_pole2_min,
                        "wait_min": wait2_min,
                        "ride_min": best2["est_ride_min"],
                    },
                    *(
                        [
                            {
                                "type": "walk",
                                "text": f"從「{best2['dest_stop_name']}」步行至終點",
                                "distance_m": walk3_m,
                                "minutes": walk3_min,
                            }
                        ]
                        if walk3_m > 40
                        else []
                    ),
                ],
            }
            leg1_set = {r["route_name"] for r in routes1_sorted}
            leg2_set = {r["route_name"] for r in routes2_sorted}
            # Slight tie-breaker for hubs with many Leg-2 choices (e.g. 風動石/博嘉國小 has 10+ buses)
            sort_score = total_min - min(len(routes2_sorted), 8) * 0.25 + (xfer_walk_m / 200.0)
            scored_candidates.append((sort_score, total_walk_m, leg1_set, leg2_set, pole2.get("norm_name") or pole2["name"], plan))

        scored_candidates.sort(key=lambda item: (item[0], item[1]))
        selected_plans: list[dict[str, Any]] = []
        seen_corridors: list[tuple[set[str], set[str]]] = []
        used_hubs: set[str] = set()
        for _, _, leg1_set, leg2_set, hub_norm, plan in scored_candidates:
            if hub_norm in used_hubs:
                continue
            is_dup = any(
                leg1_set.issubset(c1) and len(leg2_set & c2) >= max(1, int(len(leg2_set) * 0.7))
                for c1, c2 in seen_corridors
            )
            if is_dup:
                continue
            selected_plans.append(plan)
            used_hubs.add(hub_norm)
            seen_corridors.append((leg1_set, leg2_set))
            if len(selected_plans) >= 4:
                break
        return selected_plans

    # ---- In-city planning outside Greater Taipei (city_transit_service) ----

    @staticmethod
    def _detect_city(from_lat: float, from_lon: float, to_lat: float, to_lon: float) -> Optional[str]:
        from backend.services.city_transit_service import city_transit_service

        def taipei_covered(lat: float, lon: float) -> bool:
            return bool(bus_service.pole_ids_near(lat, lon, 500.0))

        try:
            return city_transit_service.detect_city(from_lat, from_lon, to_lat, to_lon, taipei_covered=taipei_covered)
        except Exception:
            logger.exception("City detection failed")
            return None

    @staticmethod
    def _metro_kind_label(path: dict[str, Any]) -> tuple[str, str]:
        lines = {s["line"] for s in path.get("segments") or []}
        if lines == {"KL_C"}:
            icon, name = "🚈", "輕軌"
        elif "KL_C" in lines:
            icon, name = "🚇", "捷運＋輕軌"
        else:
            icon, name = "🚇", "捷運"
        return icon, name

    @staticmethod
    def _metro_leg(graph: Any, o_st: dict[str, Any], d_st: dict[str, Any], path: dict[str, Any], wait_min: int, wait_text: str) -> dict[str, Any]:
        return {
            "type": "mrt",
            "from_station": graph.station_payload(o_st),
            "to_station": graph.station_payload(d_st),
            "wait_min": wait_min,
            "wait_text": wait_text,
            "ride_min": path["ride_min"],
            "transfers": path["transfers"],
            "total_stops": path["total_stops"],
            "segments": path["segments"],
        }

    def _build_city_plans(
        self,
        code: str,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        prio: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        from backend.services.city_transit_service import CITY_CONFIGS, city_transit_service as cts

        cfg = CITY_CONFIGS[code]
        info: dict[str, Any] = {"code": code, "name": cfg["name"], "live_eta": False, "notices": []}
        direct_res: dict[str, Any] = {"poles": [], "total_direct_routes": 0, "updated_at": None}
        plans: list[dict[str, Any]] = []
        straight_m = haversine_m(from_lat, from_lon, to_lat, to_lon)
        idx = cts.get_index(code)
        graph = cts.metro(code) if prio != "bus_only" else None

        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = {}
        reach: dict[int, list[tuple[float, int, int, int, float]]] = {}
        if idx is None:
            info["notices"].append(f"暫時取不到{cfg['name']}公車路線資料（TDX），先只列出捷運與步行方案，請稍後再試")
        else:
            if idx.near(from_lat, from_lon, 600.0):
                live, warn, live_ok = cts.origin_live_etas(from_lat, from_lon)
                info["live_eta"] = live_ok
                if warn:
                    info["notices"].append(warn)
            poles = cts.direct_poles(idx, from_lat, from_lon, to_lat, to_lon, live)
            direct_res = {
                "poles": poles,
                "total_direct_routes": len({r["route_name"] for p in poles for r in _usable_routes(p["routes"])}),
                "updated_at": datetime.now(TAIPEI_TZ).strftime("%H:%M:%S"),
            }
            plans.extend(self._build_bus_direct_plans(direct_res))
            direct_names = {r["route_name"] for p in poles for r in _usable_routes(p["routes"])}
            if straight_m > 900.0 and prio != "bus_only":
                reach = cts.reach_destination(idx, to_lat, to_lon)
                groups = cts.transfer_groups(idx, from_lat, from_lon, to_lat, to_lon, live, reach)
                plans.extend(self._bus_to_bus_from_groups(groups, direct_names))

        if graph is not None:
            plans.extend(self._city_metro_plans(graph, from_lat, from_lon, to_lat, to_lon))
            if idx is not None and straight_m > 900.0:
                plans.extend(self._city_bus_to_metro_plans(cts, idx, graph, from_lat, from_lon, to_lat, to_lon, live))
                plans.extend(self._city_metro_to_bus_plans(cts, idx, graph, from_lat, from_lon, to_lat, to_lon, reach))
        info["notices"].insert(
            0,
            f"{cfg['name']}市區規劃：公車站序來自 TDX "
            + ("備用資料（暫時連不上每日資料），" if idx is not None and idx.bundled else "每日資料，")
            + "車程依距離估算；"
            + ("起站即時到站來自 TDX，" if info["live_eta"] else "")
            + "其他公車依班表，沒有班表的依班距估算",
        )
        return plans, info, direct_res

    def _city_metro_plans(
        self, graph: Any, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> list[dict[str, Any]]:
        """Walk -> metro / light rail -> walk; up to two plans that end on different lines."""
        cands: list[dict[str, Any]] = []
        for d1, o_st in graph.nearest(from_lat, from_lon, 1100.0, limit=3):
            for d2, d_st in graph.nearest(to_lat, to_lon, 1100.0, limit=3):
                path = graph.shortest_path(o_st["key"], d_st["key"])
                if not path:
                    continue
                walk1 = estimate_walk_minutes(d1)
                walk2 = estimate_walk_minutes(d2) if d2 > 40 else 0
                wait = self._headway_wait(path["segments"][0]["system"], path["first_line"], graph.line_wait(path["first_line"]))
                total = walk1 + MRT_GATE_MIN + wait + path["ride_min"] + MRT_GATE_MIN + walk2
                icon, name = self._metro_kind_label(path)
                o_name, d_name = station_label(o_st["name"]), station_label(d_st["name"])
                cands.append(
                    {
                        "id": f"cmrt:{o_st['key']}->{d_st['key']}",
                        "kind": "mrt",
                        "kind_label": f"{icon} 搭乘{name}" + ("（直達）" if path["transfers"] == 0 else f"（轉乘{path['transfers']}次）"),
                        "total_min": total,
                        "transfers": path["transfers"],
                        "total_walk_m": round(d1 + d2),
                        "summary_text": f"{name} {o_st['name']} → {d_st['name']}（{path['total_stops']} 站）",
                        "legs": [
                            {"type": "walk", "text": f"步行至{name}「{o_name}」", "distance_m": round(d1), "minutes": walk1},
                            {**self._metro_leg(graph, o_st, d_st, path, wait, f"約 {wait} 分（預估班距）"), "reach_min": walk1},
                            *(
                                [{"type": "walk", "text": f"從「{d_name}」步行至終點", "distance_m": round(d2), "minutes": walk2}]
                                if d2 > 40
                                else []
                            ),
                        ],
                        "_last_line": path["segments"][-1]["line"],
                    }
                )
        cands.sort(key=lambda p: (_rank_score(p), p["total_walk_m"]))
        out: list[dict[str, Any]] = []
        seen_lines: set[str] = set()
        for p in cands:
            line = p.pop("_last_line")
            if line in seen_lines or len(out) >= 2:
                continue
            seen_lines.add(line)
            out.append(p)
        return out

    def _city_bus_to_metro_plans(
        self,
        cts: Any,
        idx: Any,
        graph: Any,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        live: dict[tuple[str, str, str], tuple[dict[str, Any], str]],
    ) -> list[dict[str, Any]]:
        dest_sts = graph.nearest(to_lat, to_lon, 1100.0, limit=2)
        if not dest_sts:
            return []
        dest_keys = {st["key"] for _, st in dest_sts}
        hubs = {
            st["key"]: st
            for st in graph.stations.values()
            if st["key"] not in dest_keys
            and haversine_m(from_lat, from_lon, st["lat"], st["lon"]) > 900.0
            and _is_forward_hub(from_lat, from_lon, st, to_lat, to_lon)
        }
        if not hubs:
            return []
        rides = cts.bus_rides_to_points(idx, from_lat, from_lon, [(k, s["lat"], s["lon"]) for k, s in hubs.items()], live)
        out: list[dict[str, Any]] = []
        for key, poles in rides.items():
            hub = hubs[key]
            best_dest = None
            for d2, d_st in dest_sts:
                path = graph.shortest_path(key, d_st["key"])
                if not path:
                    continue
                w2 = estimate_walk_minutes(d2) if d2 > 40 else 0
                sc = path["ride_min"] + TRANSFER_PENALTY_MIN * path["transfers"] + w2
                if best_dest is None or sc < best_dest[0]:
                    best_dest = (sc, d2, d_st, path)
            if best_dest is None:
                continue
            _, d2, d_st, path = best_dest
            picked = self._pick_best_pole_option(poles, base_reach_min=0, multi_route_pool=True)
            if picked is None:
                continue
            pole, routes, bus_wait, best_bus = picked
            routes = self._routes_best_first(routes, best_bus)
            to_st_m = best_bus.get("dest_distance_m") or 0
            to_st_min = estimate_walk_minutes(to_st_m) if to_st_m > 30 else 0
            m_wait = self._headway_wait(path["segments"][0]["system"], path["first_line"], graph.line_wait(path["first_line"]))
            walk2 = estimate_walk_minutes(d2) if d2 > 40 else 0
            total = (
                pole["walk_min"] + bus_wait + best_bus["est_ride_min"] + to_st_min + MRT_GATE_MIN
                + m_wait + path["ride_min"] + MRT_GATE_MIN + walk2
            )
            icon, name = self._metro_kind_label(path)
            preview = "／".join(r["route_name"] for r in routes[:3]) + (f" 等 {len(routes)} 路" if len(routes) > 3 else "")
            out.append(
                {
                    "id": f"cb2m:{pole['pole_id']}->{key}->{d_st['key']}",
                    "kind": "bus_to_mrt",
                    "kind_label": f"🚌→{icon} 公車轉{name}（經 {hub['name']}）",
                    "total_min": total,
                    "transfers": 1 + path["transfers"],
                    "total_walk_m": round(pole["distance_m"] + to_st_m + d2),
                    "summary_text": f"搭 {preview} 到「{station_label(hub['name'])}」轉{name}至「{d_st['name']}」",
                    "legs": [
                        {
                            "type": "walk",
                            "text": f"步行至公車站「{pole['name']}（{pole['compass']['label']}）」",
                            "distance_m": pole["distance_m"],
                            "minutes": pole["walk_min"],
                        },
                        {
                            "type": "bus_pole",
                            "pole": {**{k: pole[k] for k in ("pole_id", "name", "address", "compass", "lat", "lon", "distance_m", "walk_min")},
                                     "summary": f"同站共 {len(routes)} 路車可達{station_label(hub['name'])}"},
                            "routes": routes,
                            "best_route_name": best_bus["route_name"],
                            "reach_min": pole["walk_min"],
                            "wait_min": bus_wait,
                            "ride_min": best_bus["est_ride_min"],
                        },
                        *(
                            [{"type": "walk", "text": f"從「{best_bus['dest_stop_name']}」下車步行至「{station_label(hub['name'])}」",
                              "distance_m": round(to_st_m), "minutes": to_st_min}]
                            if to_st_m > 30
                            else []
                        ),
                        {
                            **self._metro_leg(graph, hub, d_st, path, m_wait, f"約 {m_wait} 分（預估班距）"),
                            "reach_min": pole["walk_min"] + bus_wait + best_bus["est_ride_min"] + to_st_min,
                        },
                        *(
                            [{"type": "walk", "text": f"從「{station_label(d_st['name'])}」步行至終點", "distance_m": round(d2), "minutes": walk2}]
                            if d2 > 40
                            else []
                        ),
                    ],
                }
            )
        out.sort(key=_rank_score)
        return out[:3]

    def _city_metro_to_bus_plans(
        self,
        cts: Any,
        idx: Any,
        graph: Any,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        reach: dict[int, list[tuple[float, int, int, int, float]]],
    ) -> list[dict[str, Any]]:
        orig_sts = graph.nearest(from_lat, from_lon, 1100.0, limit=2)
        if not orig_sts or not reach:
            return []
        out: list[dict[str, Any]] = []
        for hub in graph.stations.values():
            if any(hub["key"] == o["key"] for _, o in orig_sts):
                continue
            if haversine_m(hub["lat"], hub["lon"], to_lat, to_lon) < 500.0:
                continue  # the plain metro plan covers stations next to the destination
            if not _is_forward_hub(from_lat, from_lon, hub, to_lat, to_lon):
                continue
            poles = cts.poles_from_point_to_dest(idx, hub["lat"], hub["lon"], reach)
            if not poles:
                continue
            best_orig = None
            for d1, o_st in orig_sts:
                path = graph.shortest_path(o_st["key"], hub["key"])
                if not path:
                    continue
                sc = estimate_walk_minutes(d1) + path["ride_min"] + TRANSFER_PENALTY_MIN * path["transfers"]
                if best_orig is None or sc < best_orig[0]:
                    best_orig = (sc, d1, o_st, path)
            if best_orig is None:
                continue
            _, d1, o_st, path = best_orig
            walk1 = estimate_walk_minutes(d1)
            m_wait = self._headway_wait(path["segments"][0]["system"], path["first_line"], graph.line_wait(path["first_line"]))
            base = walk1 + MRT_GATE_MIN + m_wait + path["ride_min"] + MRT_GATE_MIN
            picked = self._pick_best_pole_option(poles, base_reach_min=base, multi_route_pool=True)
            if picked is None:
                continue
            pole, routes, bus_wait, best_bus = picked
            routes = self._routes_best_first(routes, best_bus)
            walk3_m = best_bus.get("dest_distance_m") or 0
            walk3 = estimate_walk_minutes(walk3_m) if walk3_m > 40 else 0
            total = base + pole["walk_min"] + bus_wait + best_bus["est_ride_min"] + walk3
            icon, name = self._metro_kind_label(path)
            preview = "／".join(r["route_name"] for r in routes[:3]) + (f" 等 {len(routes)} 路" if len(routes) > 3 else "")
            out.append(
                {
                    "id": f"cm2b:{o_st['key']}->{hub['key']}->{pole['pole_id']}",
                    "kind": "mrt_to_bus",
                    "kind_label": f"{icon}→🚌 {name}轉公車（經 {hub['name']}）",
                    "total_min": total,
                    "transfers": 1 + path["transfers"],
                    "total_walk_m": round(d1 + pole["distance_m"] + walk3_m),
                    "summary_text": f"搭{name}至「{hub['name']}」出站轉 {preview}",
                    "legs": [
                        {"type": "walk", "text": f"步行至{name}「{station_label(o_st['name'])}」", "distance_m": round(d1), "minutes": walk1},
                        {**self._metro_leg(graph, o_st, hub, path, m_wait, f"約 {m_wait} 分（預估班距）"), "reach_min": walk1},
                        {
                            "type": "bus_pole",
                            "pole": {**{k: pole[k] for k in ("pole_id", "name", "address", "compass", "lat", "lon", "distance_m", "walk_min")},
                                     "summary": f"出站走 {pole['distance_m']}m 至「{pole['name']}」・共 {len(routes)} 路車直達終點"},
                            "routes": routes,
                            "best_route_name": best_bus["route_name"],
                            "reach_min": base + pole["walk_min"],
                            "wait_min": bus_wait,
                            "ride_min": best_bus["est_ride_min"],
                        },
                        *(
                            [{"type": "walk", "text": f"從「{best_bus['dest_stop_name']}」步行至終點", "distance_m": walk3_m, "minutes": walk3}]
                            if walk3_m > 40
                            else []
                        ),
                    ],
                }
            )
        out.sort(key=_rank_score)
        # One plan per destination-side bus pole: different stations feeding the same bus are near-duplicates
        seen: set[str] = set()
        picked_plans: list[dict[str, Any]] = []
        for p in out:
            pole_id = p["legs"][2]["pole"]["pole_id"]
            if pole_id in seen:
                continue
            seen.add(pole_id)
            picked_plans.append(p)
            if len(picked_plans) >= 3:
                break
        return picked_plans

    @staticmethod
    def _scheduled_poles(direct_res: dict[str, Any]) -> list[dict[str, Any]]:
        """Direct poles for a chosen time: only routes in service then, without tonight's live data."""
        out = []
        for pole in direct_res.get("poles") or []:
            routes = _usable_routes(pole.get("routes") or [], pole.get("walk_min") or 0)
            if routes:
                out.append({**pole, "routes": routes, "direct_count": len(routes), "summary": f"共 {len(routes)} 路直達"})
        return out

    @staticmethod
    def _parse_target_dt(time_mode: str, target_time: str, now_tpe: datetime) -> tuple[str, datetime]:
        mode = (time_mode or "now").strip().lower()
        if mode not in {"now", "depart", "arrive"}:
            mode = "now"
        raw = (target_time or "").strip()
        if mode == "now" or not raw:
            return "now", now_tpe
        # Accept "YYYY-MM-DDTHH:MM", "YYYY-MM-DD HH:MM", or "HH:MM"
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(raw[:16], fmt).replace(tzinfo=TAIPEI_TZ)
                return mode, parsed
            except ValueError:
                pass
        try:
            hh, mm = raw[:5].split(":")
            parsed = now_tpe.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            return mode, parsed
        except Exception:
            return "now", now_tpe

    def plan_trip(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        priority: str = "fastest",
        time_mode: str = "now",
        target_time: str = "",
    ) -> dict[str, Any]:
        token = _plan_clock.set(None)
        try:
            return self._plan_trip(from_lat, from_lon, to_lat, to_lon, priority, time_mode, target_time)
        finally:
            _plan_clock.reset(token)

    def _plan_trip(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        priority: str,
        time_mode: str,
        target_time: str,
    ) -> dict[str, Any]:
        prio = priority if priority in {"fastest", "least_walk", "least_transfer", "bus_only"} else "fastest"
        now_tpe = datetime.now(TAIPEI_TZ)
        t_mode, target_dt = self._parse_target_dt(time_mode, target_time, now_tpe)
        t_key = "" if t_mode == "now" else target_dt.strftime("%Y-%m-%dT%H:%M")
        cache_key = (round(from_lat, 3), round(from_lon, 3), round(to_lat, 3), round(to_lon, 3), prio, t_mode, t_key)
        now_mono = time.monotonic()
        with self._plan_lock:
            hit = self._plan_cache.get(cache_key)
            if hit is not None and hit[0] > now_mono:
                return hit[1]

        straight_m = haversine_m(from_lat, from_lon, to_lat, to_lon)
        start_dt = now_tpe if t_mode == "now" else target_dt
        if t_mode == "arrive":  # rough start time; each plan is checked again with its real one
            start_dt = target_dt - timedelta(minutes=min(120, 15 + round(straight_m / 300.0)))
        _plan_clock.set(PlanClock(start=start_dt, scheduled=t_mode != "now"))
        city_code = self._detect_city(from_lat, from_lon, to_lat, to_lon) if straight_m < 60000.0 else None
        city_info: Optional[dict[str, Any]] = None
        plans: list[dict[str, Any]] = []
        if city_code:
            # Outside Greater Taipei: city buses (TDX stop sequences) + local metro / light rail
            city_plans, city_info, direct_res = self._build_city_plans(
                city_code, from_lat, from_lon, to_lat, to_lon, prio
            )
            if t_mode == "arrive":
                city_plans = self._city_plans_arriving(
                    city_plans, start_dt, target_dt, city_code, from_lat, from_lon, to_lat, to_lon, prio
                )
            plans.extend(city_plans)
        else:
            direct_res = bus_service.plan_direct_buses(
                from_lat=from_lat,
                from_lon=from_lon,
                to_lat=to_lat,
                to_lon=to_lon,
                from_radius_m=550.0,
                to_radius_m=600.0,
            )
            plans.extend(self._build_bus_direct_plans(direct_res))

        if straight_m > 900.0 and prio != "bus_only" and not city_code:
            direct_names = {
                r["route_name"]
                for p in (direct_res.get("poles") or [])
                for r in _usable_routes(p.get("routes") or [])
            }
            plans.extend(self._build_bus_to_bus_plans(from_lat, from_lon, to_lat, to_lon, direct_names))

        if prio != "bus_only":
            if straight_m <= 1300.0:
                walk_min = estimate_walk_minutes(straight_m)
                walk_m = round(straight_m * 1.25)
                plans.append(
                    {
                        "id": "walk:direct",
                        "kind": "walk",
                        "kind_label": "🚶 直接步行",
                        "total_min": walk_min,
                        "transfers": 0,
                        "total_walk_m": walk_m,
                        "summary_text": f"距離僅約 {walk_m}m，直接走路最快免等車",
                        "legs": [
                            {
                                "type": "walk",
                                "text": "依街道路線步行前往終點",
                                "distance_m": walk_m,
                                "minutes": walk_min,
                            }
                        ],
                    }
                )

            if not city_code:
                plans.extend(self._build_mrt_plans(from_lat, from_lon, to_lat, to_lon))

            if straight_m > 900.0 and not city_code:
                plans.extend(self._build_bus_to_mrt_plans(from_lat, from_lon, to_lat, to_lon))
                plans.extend(self._build_mrt_to_bus_plans(from_lat, from_lon, to_lat, to_lon))

            if straight_m >= 28000.0:
                plans.extend(
                    self._build_intercity_rail_plans(
                        from_lat, from_lon, to_lat, to_lon, straight_m, t_mode=t_mode, target_dt=target_dt
                    )
                )

        if straight_m >= COACH_MIN_TRIP_M:
            plans.extend(self._build_coach_plans(from_lat, from_lon, to_lat, to_lon, t_mode, start_dt, target_dt))

        target_date_str = target_dt.strftime("%Y-%m-%d")
        out_of_service: set[str] = set()
        for p in plans:
            mins = int(p["total_min"])
            fixed_dep = p.pop("fixed_departure_dt", None)
            fixed_arr = p.pop("fixed_arrival_dt", None)
            if fixed_dep is not None and fixed_arr is not None:
                # Timed by a real train: leave / arrive come from the timetable, not a guess
                dep_dt, arr_dt = fixed_dep, fixed_arr
            elif t_mode == "arrive":
                arr_dt = target_dt
                dep_dt = target_dt - timedelta(minutes=mins)
            elif t_mode == "depart":
                dep_dt = target_dt
                arr_dt = target_dt + timedelta(minutes=mins)
            else:
                dep_dt = now_tpe
                arr_dt = now_tpe + timedelta(minutes=mins)
            if not _plan_runs(p, dep_dt, live_now=t_mode == "now"):
                out_of_service.add(p["id"])
            p["departure_time"] = dep_dt.strftime("%H:%M")
            p["arrival_time"] = arr_dt.strftime("%H:%M")
            p["departure_date"] = dep_dt.strftime("%Y-%m-%d")
            p["arrival_date"] = arr_dt.strftime("%Y-%m-%d")
            p["crosses_midnight"] = p["arrival_date"] != p["departure_date"]
            p["is_past_departure"] = t_mode == "arrive" and dep_dt < now_tpe
            for leg in p.get("legs") or []:
                if leg.get("type") == "bus_pole" and leg.get("routes"):
                    leg["side_check"] = _side_check(leg["routes"][0])
                    _label_city_pole(p, leg)
                if leg.get("type") == "intercity_rail" and not leg.get("target_date"):
                    leg["target_date"] = p["departure_date"]

        plans = [p for p in plans if p["id"] not in out_of_service]
        service_notice = ""
        if out_of_service or _is_late_night(start_dt.hour * 60 + start_dt.minute):
            if not any(p["kind"] != "walk" for p in plans):
                service_notice = (
                    "這個時間捷運與附近公車都已收班或還沒發車。捷運約 06:00 開始營運，"
                    "可改選 06:00 之後出發，或改搭計程車。"
                )
            elif out_of_service:
                service_notice = "這個時間部分捷運或公車已收班，以下只列出還搭得到的方案。"

        if prio == "least_walk":
            plans.sort(key=lambda p: (p["total_walk_m"] // 120, _effective_min(p), p["transfers"]))
        elif prio == "least_transfer":
            plans.sort(key=lambda p: (p["transfers"], _effective_min(p), p["total_walk_m"]))
        else:  # fastest or bus_only: each transfer counts as a few extra minutes when ranking
            plans.sort(key=lambda p: (_rank_score(p), p["transfers"], p["total_walk_m"]))

        # Assign recommendation tags
        if plans:
            fastest_id = min(plans, key=_effective_min)["id"]
            least_walk_id = min(plans, key=lambda p: p["total_walk_m"])["id"]
            for idx, p in enumerate(plans):
                tags: list[str] = []
                if idx == 0:
                    tags.append("⭐ 最推薦")
                if p["id"] == fastest_id:
                    tags.append("⚡ 最快抵達")
                if p["transfers"] == 0 and p["kind"] != "walk":
                    tags.append("🔄 直達免轉乘")
                if p["id"] == least_walk_id and p["kind"] != "walk":
                    tags.append("🚶 走路最少")
                p["badges"] = tags[:2]

        result = {
            "priority": prio,
            "time_mode": t_mode,
            "target_time": target_dt.strftime("%Y-%m-%dT%H:%M") if t_mode != "now" else "",
            "target_date": target_date_str,
            "target_label": target_dt.strftime("%m/%d %H:%M") if t_mode != "now" else "",
            "now_time": now_tpe.strftime("%H:%M"),
            "plans": _select_diverse_plans(plans),
            "service_notice": service_notice,
            "direct_poles": self._scheduled_poles(direct_res) if t_mode != "now" else direct_res.get("poles", []),
            "total_direct_routes": direct_res.get("total_direct_routes", 0),
            "updated_at": direct_res.get("updated_at"),
            "city": city_info,
        }
        with self._plan_lock:
            if len(self._plan_cache) >= 200:
                self._plan_cache.clear()
            self._plan_cache[cache_key] = (time.monotonic() + 20.0, result)
        return result

    def _city_plans_arriving(
        self, plans: list[dict[str, Any]], start: datetime, target: datetime, *args: Any
    ) -> list[dict[str, Any]]:
        """"Arrive by" with timetabled buses: start earlier until their real times fit.

        plans were built for a rough start time; those without a scheduled bus are kept as they are
        (the caller counts back from the target).
        """

        def timetabled(p: dict[str, Any]) -> bool:
            return any(
                leg["type"] == "bus_pole" and (leg["routes"][0].get("eta") or {}).get("status") == "timetable"
                for leg in p["legs"]
            )

        out = {p["id"]: p for p in plans if not timetabled(p)}
        fits: dict[str, dict[str, Any]] = {}
        for earlier in (0, 30, 60, 90):
            begin = start - timedelta(minutes=earlier)
            if earlier:
                _plan_clock.set(PlanClock(start=begin, scheduled=True))
                plans = self._build_city_plans(*args)[0]
            late = False
            for p in plans:
                if not timetabled(p) or p["id"] in fits:
                    continue
                if begin + timedelta(minutes=int(p["total_min"])) > target:
                    late = True
                    continue
                slack = _trim_first_wait(p)
                p["fixed_departure_dt"] = begin + timedelta(minutes=slack)
                p["fixed_arrival_dt"] = p["fixed_departure_dt"] + timedelta(minutes=int(p["total_min"]))
                fits[p["id"]] = p
            if fits or not late:
                break
        _plan_clock.set(PlanClock(start=start, scheduled=True))
        return list(out.values()) + [p for i, p in fits.items() if i not in out]

    def _build_coach_plans(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float,
        t_mode: str, start: datetime, target: datetime,
    ) -> list[dict[str, Any]]:
        """公路客運／國道客運: one coach, timed with its timetable, plus the way to and from its stops."""
        index = coach_service.index()
        if index is None:
            return []
        arrive = t_mode == "arrive"
        base_min, day_bit = service_time(target if arrive else start)
        base_dt = target if arrive else start
        plans: list[dict[str, Any]] = []
        for c in index.corridors((from_lat, from_lon), (to_lat, to_lon)):
            a, b = c["from"], c["to"]
            trip_m = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
            if trip_m < COACH_MIN_TRIP_M * 0.6 or trip_m < 1.5 * (a["distance_m"] + b["distance_m"]):
                continue  # mostly spent getting to and from the coach
            access, egress = _station_access(a["distance_m"]), _station_access(b["distance_m"])
            if arrive:
                rides = index.timed(c, day_bit, arrive_by=base_min - egress["minutes"])
            else:
                rides = index.timed(c, day_bit, after=base_min + access["minutes"] + COACH_BUFFER_MIN)
            if not rides:
                continue
            best = rides[0]
            if arrive:
                leave = best["at"] - COACH_BUFFER_MIN - access["minutes"]
            else:
                leave = base_min
            access = _timed_access(access, leave % 1440)
            if egress["by"] == "transit" and _is_late_night(best["arrive"] % 1440):
                egress = _taxi_access(egress, "late_night")
            end = best["arrive"] + egress["minutes"]
            reach = access["minutes"]
            routes = []
            for x in rides[:6]:
                if x["at"] < leave + reach:
                    continue
                table, r = index.table, x["route"]
                names = [table.stops[s][1] for s in r["s"][x["i"]: x["j"] + 1]]
                seconds = (x["at"] - leave) * 60
                routes.append({
                    "route_key": f"TDX:{r['route']}",
                    "route_name": r["n"],
                    "go_back": str(r["d"]),
                    "dest_go_back": str(r["d"]),
                    "headsign": table.stops[r["s"][-1]][1],
                    "stop_key": f"TDX:{table.stops[r['s'][x['i']]][0]}",
                    "eta": {
                        "seconds": seconds, "status": "timetable", "sort_key": seconds,
                        "label": f"約每 {x['gap']} 分" if x.get("gap") else f"{to_clock(x['at'])} 班表",
                    },
                    "next_times": [to_clock(t) for t in x.get("following") or []],
                    "next_stop": names[1] if len(names) > 1 else "",
                    "approaching_bus": None,
                    "est_ride_min": x["ride"],
                    "est_headway_min": x.get("gap") or 60,
                    "stops_count": x["j"] - x["i"],
                    "dest_stop_name": b["name"],
                    "dest_distance_m": round(b["distance_m"]),
                    "via_stops": names if len(names) <= 40 else names[:20] + ["…"] + names[-19:],
                    "nationwide": True,
                    "coach": True,
                })
            if not routes:
                continue
            following = index.table.stops[best["route"]["s"][best["i"] + 1]]
            if haversine_m(a["lat"], a["lon"], following[2], following[3]) <= 2000:
                compass = with_next_stop(bearing_to_zh(initial_bearing(a["lat"], a["lon"], following[2], following[3])), [following[1]])
            else:  # straight on to the motorway: the direction of a far stop says nothing about the kerb
                compass = {"label": f"下一站 {following[1]}", "short": "站", "arrow": "→"}
            leave_dt = base_dt + timedelta(minutes=leave - base_min)
            plans.append({
                "id": f"coach:{a['uid']}:{b['uid']}",
                "kind": "coach",
                "kind_label": "🚌 公路／國道客運",
                "total_min": end - leave,
                "transfers": int(access["by"] != "walk") + int(egress["by"] != "walk"),
                "total_walk_m": access["walk_m"] + egress["walk_m"],
                "summary_text": f"{to_clock(best['at'])} 在「{a['name']}」搭客運 {best['route']['n']} 到「{b['name']}」（依班表，車程為估算）",
                "fixed_departure_dt": leave_dt,
                "fixed_arrival_dt": leave_dt + timedelta(minutes=end - leave),
                "legs": [
                    _coach_access_leg("to_station", a, access),
                    {
                        "type": "bus_pole",
                        "coach": True,
                        "pole": {
                            "pole_id": f"TW:{a['uid']}", "name": a["name"], "address": "", "lat": a["lat"], "lon": a["lon"],
                            "compass": {k: compass[k] for k in ("label", "short", "arrow")},
                            "distance_m": round(a["distance_m"]), "walk_min": estimate_walk_minutes(a["distance_m"]),
                            "summary": f"共 {len(routes)} 條客運可到・建議先搭 {best['route']['n']}",
                        },
                        "routes": routes,
                        "best_route_name": best["route"]["n"],
                        "reach_min": reach,
                        "wait_min": best["at"] - leave - reach,
                        "ride_min": best["ride"],
                    },
                    _coach_access_leg("from_station", b, egress),
                ],
            })
        plans.sort(key=lambda p: (p["total_min"], p["total_walk_m"]))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in plans:
            name = p["legs"][1]["best_route_name"]
            if name in seen:
                continue
            seen.add(name)
            out.append(p)
            if len(out) >= 3:
                break
        return out

    @staticmethod
    def _build_intercity_rail_plans(
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        straight_m: float,
        t_mode: str = "now",
        target_dt: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """THSR & TRA plans for trips >= 28 km, timed with the real daily timetables.

        Tries the few nearest stations at each end and keeps the itinerary that arrives
        earliest (or, for "arrive by", leaves latest). Falls back to a labelled estimate
        when the timetable can't be obtained right now.
        """
        from backend.services.rail_service import rail_service

        when = target_dt or datetime.now(TAIPEI_TZ)
        out: list[dict[str, Any]] = []
        km = straight_m / 1000.0
        for mode, icon, label, speed_kmh in (
            ("THSR", "🚄", "台灣高鐵", 185.0),
            ("TRA", "🚆", "台灣鐵路（台鐵）", 82.0),
        ):
            orig_list = _rail_candidates(rail_service, mode, from_lat, from_lon)
            dest_list = _rail_candidates(rail_service, mode, to_lat, to_lon)
            if not orig_list or not dest_list:
                continue
            # THSR stations far from both ends (e.g. Hualien / Taitung) are no help
            if mode == "THSR" and (orig_list[0]["distance_m"] > 35000 or dest_list[0]["distance_m"] > 35000):
                continue
            best = _best_rail_itinerary(rail_service, mode, orig_list, dest_list, t_mode, when)
            if best is not None:
                out.append(_timed_rail_plan(mode, icon, label, km, best))
                continue
            o_st, d_st = orig_list[0], dest_list[0]
            if o_st["id"] == d_st["id"]:
                continue
            rail_km = haversine_m(o_st["lat"], o_st["lon"], d_st["lat"], d_st["lon"]) / 1000.0
            est_ride = max(15, round(rail_km / speed_kmh * 60))
            access = _station_access(o_st["distance_m"])
            egress = _station_access(d_st["distance_m"])
            buffer = RAIL_BOARDING_BUFFER_MIN[mode]
            out.append(
                {
                    "id": f"intercity:{mode}:{o_st['id']}:{d_st['id']}",
                    "kind": "intercity_rail",
                    "kind_label": f"{icon} 跨縣市{label}",
                    "total_min": access["minutes"] + buffer + RAIL_ESTIMATED_WAIT_MIN[mode] + est_ride + egress["minutes"],
                    "transfers": 1,
                    "total_walk_m": access["walk_m"] + egress["walk_m"],
                    "summary_text": (
                        f"從「{o_st['name']}站」搭{label}至「{d_st['name']}站」"
                        f"（暫時取不到時刻表，車程約 {est_ride} 分為估算・跨縣市約 {round(km)} 公里）"
                    ),
                    "legs": [
                        _access_leg("to_station", o_st, access),
                        {
                            "type": "intercity_rail",
                            "mode": mode,
                            "label": label,
                            "estimated": True,
                            "origin_id": o_st["id"],
                            "origin_name": o_st["name"],
                            "origin_dist_m": o_st["distance_m"],
                            "dest_id": d_st["id"],
                            "dest_name": d_st["name"],
                            "dest_dist_m": d_st["distance_m"],
                            "est_ride_min": est_ride,
                        },
                        _access_leg("from_station", d_st, egress),
                    ],
                }
            )
        return out


planner_service = PlannerService()
