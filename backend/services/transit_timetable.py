"""Official timetables kept on disk: metro first / last trains and headways, bus and coach departures.

Files come from tools/update_timetable_data.py (TDX open data) and cost no API calls. All clock
values are minutes of the service day: before 03:00 counts as the previous day (00:30 -> 1470).
Day masks: Monday 1 … Sunday 64, national holiday 128.
"""

from __future__ import annotations

import gzip
import json
import logging
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from backend.config import DATA_DIR

logger = logging.getLogger(__name__)

TIMETABLE_DIR = DATA_DIR / "timetable"
CUTOVER_MIN = 3 * 60
MAX_CITIES = 3  # parsed files kept in memory (~6 MB per city, coaches 18 MB)
COACH_DWELL_MIN = 0.2


def coach_speed(gap_m: float) -> float:
    """m/min between two coach stops: motorway, main road, town."""
    return 1150.0 if gap_m > 8000 else 700.0 if gap_m > 2500 else 400.0


def to_minute(hhmm: Any) -> Optional[int]:
    try:
        h, m = str(hhmm).split(":")[:2]
        v = int(h) * 60 + int(m)
    except (ValueError, TypeError):
        return None
    return v + 1440 if v < CUTOVER_MIN else v


def to_clock(minute: float) -> str:
    v = round(minute) % 1440
    return f"{v // 60:02d}:{v % 60:02d}"


def service_time(when: datetime) -> tuple[int, int]:
    """(minute of the service day, day bit)."""
    minute = when.hour * 60 + when.minute
    day = when
    if minute < CUTOVER_MIN:
        minute += 1440
        day = when - timedelta(days=1)
    return minute, 1 << day.weekday()


def _load(name: str) -> Optional[dict[str, Any]]:
    path = Path(TIMETABLE_DIR) / name
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Timetable %s unreadable: %s", name, exc)
        return None


class MetroTimetable:
    """First / last trains by station and destination, plus headways by line."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: Optional[dict[tuple[str, str], list[tuple[str, str, Optional[int], int, int]]]] = None
        self._headways: list[tuple[str, str, int, int, float, int]] = []

    def _ensure(self) -> dict[tuple[str, str], list[tuple[str, str, Optional[int], int, int]]]:
        if self._rows is not None:
            return self._rows
        with self._lock:
            if self._rows is None:
                data = _load("metro.json.gz") or {}
                rows: dict[tuple[str, str], list[tuple[str, str, Optional[int], int, int]]] = {}
                for sys_id, code, dest, dest_name, first, last, days in data.get("firstLast") or []:
                    end = to_minute(last)
                    if end is not None:
                        rows.setdefault((sys_id, code), []).append((dest, dest_name, to_minute(first), end, days))
                heads = []
                for sys_id, line, a, b, lo, hi, days in data.get("headways") or []:
                    s, e = to_minute(a), to_minute(b)
                    if s is None or e is None:
                        continue
                    if e <= s:
                        e += 1440
                    heads.append((sys_id, line, s, e, ((lo or hi) + (hi or lo)) / 2.0, days))
                self._headways = heads
                self._rows = rows
        return self._rows

    def rows(self, sys_id: str, code: str, day_bit: int) -> list[tuple[str, str, Optional[int], int]]:
        """(destination code, destination name, first, last) running on that day."""
        return [r[:4] for r in self._ensure().get((sys_id, code), ()) if r[4] & day_bit]

    def has_line(self, sys_id: str, codes: Any) -> bool:
        rows = self._ensure()
        return any((sys_id, c) in rows for c in codes)

    def wait_min(self, sys_id: str, line: str, minute: int, day_bit: int) -> Optional[int]:
        """Half the official headway, or None when the operator publishes none for this time."""
        self._ensure()
        hits = [h[4] for h in self._headways if h[0] == sys_id and h[1] == line and h[2] <= minute < h[3] and h[5] & day_bit]
        return max(1, round(max(hits) / 2.0)) if hits else None


class BusTimetable:
    """Departures of one city's (or the intercity coaches') routes, looked up by RouteUID."""

    def __init__(self, data: dict[str, Any], *, coach: bool = False) -> None:
        self.coach = coach
        self.generated_at = data.get("generatedAt") or ""
        self.stops: list[list[Any]] = data.get("stops") or []
        self.routes: list[dict[str, Any]] = data.get("routes") or []
        self.stop_ix = {s[0]: ix for ix, s in enumerate(self.stops)}
        self.by_route: dict[tuple[str, int], list[int]] = {}
        for ix, r in enumerate(self.routes):
            self.by_route.setdefault((r["route"], int(r["d"])), []).append(ix)

    def ride_min(self, r: dict[str, Any], i: int, j: int) -> int:
        """Minutes from stop position i to j, from the distances between stops."""
        from backend.geo import bus_hop_min, haversine_m

        cum = r.get("_cum")
        if cum is None:
            cum = [0.0]
            for a, b in zip(r["s"], r["s"][1:]):
                sa, sb = self.stops[a], self.stops[b]
                gap = haversine_m(sa[2], sa[3], sb[2], sb[3])
                road = gap * 1.2
                cum.append(cum[-1] + (road / coach_speed(road) + COACH_DWELL_MIN if self.coach else bus_hop_min(gap)))
            r["_cum"] = cum
        return max(1, round(cum[j] - cum[i])) if j > i else 0

    @staticmethod
    def has_times(r: dict[str, Any]) -> bool:
        return bool(r.get("t") or r.get("f"))

    def departures(self, r: dict[str, Any], i: int, day_bit: int) -> list[int]:
        """Scheduled minutes at stop position i on that day (timetabled trips only)."""
        off = self.ride_min(r, 0, i)
        return sorted(m + off for t, days in r.get("t") or () if days & day_bit and (m := to_minute(t)) is not None)

    def next(self, r: dict[str, Any], i: int, minute: int, day_bit: int) -> Optional[dict[str, Any]]:
        """Next bus at stop position i: {"at", "gap"?}; {"ended": True} when none is left; None = no timetable."""
        if not self.has_times(r):
            return None
        later = [t for t in self.departures(r, i, day_bit) if t >= minute]
        best: Optional[dict[str, Any]] = {"at": later[0], "following": later[1:4]} if later else None
        off = self.ride_min(r, 0, i)
        for a, b, lo, hi, days in r.get("f") or ():
            s, e = to_minute(a), to_minute(b)
            if s is None or e is None or not days & day_bit:
                continue
            s, e = s + off, e + off
            if e < s:
                e += 1440
            gap = (lo + hi) / 2.0
            if s <= minute <= e:
                cand = {"at": minute + max(1, round(gap / 2)), "gap": round(gap)}
            elif s > minute:
                cand = {"at": s, "gap": round(gap)}
            else:
                continue
            if best is None or cand["at"] < best["at"]:
                best = cand
        return best or {"ended": True}


    def side_check(self, route_uid: str, direction: int, stop_uid: str) -> Optional[dict[str, str]]:
        """{"next", "wrong_next"}: the route's next stop here, and at the same stop across the road."""
        from backend.geo import haversine_m

        a = self.stop_ix.get(stop_uid)
        for ix in self.by_route.get((route_uid, direction), ()) if a is not None else ():
            seq = self.routes[ix]["s"]
            if a not in seq[:-1]:
                continue
            here, following = self.stops[a], self.stops[seq[seq.index(a) + 1]][1]
            wrong = ""
            for ox in self.by_route.get((route_uid, 1 - direction), ()):
                other = self.routes[ox]["s"]
                for p, q in zip(other, other[1:]):
                    s = self.stops[p]
                    if s[1] == here[1] and 12.0 <= haversine_m(here[2], here[3], s[2], s[3]) <= 200.0 and self.stops[q][1] != following:
                        wrong = wrong or self.stops[q][1]
            return {"next": following, "wrong_next": wrong}
        return None

    def next_between(
        self, route_uid: str, direction: int, from_uid: str, to_uid: str, minute: int, day_bit: int
    ) -> Optional[dict[str, Any]]:
        """next() over every variant of the route that serves both stops in that order."""
        a, b = self.stop_ix.get(from_uid), self.stop_ix.get(to_uid)
        if a is None or b is None:
            return None
        best: Optional[dict[str, Any]] = None
        ended = unknown = False
        for ix in self.by_route.get((route_uid, direction), ()):
            r = self.routes[ix]
            if a not in r["s"] or b not in r["s"][r["s"].index(a) + 1:]:
                continue
            hit = self.next(r, r["s"].index(a), minute, day_bit)
            if hit is None:
                unknown = True
            elif hit.get("ended"):
                ended = True
            elif best is None or hit["at"] < best["at"]:
                best = hit
        return best or ({"ended": True} if ended and not unknown else None)


class TransitTimetables:
    """Lazy, size-limited access to the per-city files."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cities: OrderedDict[str, Optional[BusTimetable]] = OrderedDict()
        self.metro = MetroTimetable()

    def city(self, tdx_name: str) -> Optional[BusTimetable]:
        with self._lock:
            if tdx_name in self._cities:
                self._cities.move_to_end(tdx_name)
                return self._cities[tdx_name]
            data = _load(f"bus_{tdx_name}.json.gz")
            table = BusTimetable(data, coach=tdx_name == "InterCity") if data else None
            self._cities[tdx_name] = table
            while len(self._cities) > MAX_CITIES:
                self._cities.popitem(last=False)
            return table


transit_timetables = TransitTimetables()
