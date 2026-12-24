"""Intercity coaches (公路客運 / 國道客運) planned from the timetables on disk; no API calls.

The rides themselves come from TDX's daily stop sequences and departures. Travel times between
stops are estimated from the distances (see transit_timetable.coach_speed).
"""

from __future__ import annotations

import math
import threading
from typing import Any, Optional

from backend.geo import haversine_m
from backend.services.transit_timetable import BusTimetable, transit_timetables

ACCESS_RADIUS_M = 8000.0
MAX_WAIT_MIN = 120
MAX_CORRIDORS = 40
SAME_STREET_M = 400.0


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat * 50), math.floor(lon * 50)  # ~2.2 x 2 km


class CoachIndex:
    def __init__(self, table: BusTimetable) -> None:
        self.table = table
        self.at: dict[int, list[tuple[int, int]]] = {}
        for ri, r in enumerate(table.routes):
            if not table.has_times(r):
                continue  # without departures there is nothing reliable to suggest
            for pos, si in enumerate(r["s"]):
                self.at.setdefault(si, []).append((ri, pos))
        self.grid: dict[tuple[int, int], list[int]] = {}
        for si in self.at:
            s = table.stops[si]
            self.grid.setdefault(_cell(s[2], s[3]), []).append(si)

    def near(self, lat: float, lon: float, radius: float) -> list[tuple[float, int]]:
        gy, gx = _cell(lat, lon)
        span = math.ceil(radius / 2000.0)
        out = []
        for y in range(gy - span, gy + span + 1):
            for x in range(gx - span, gx + span + 1):
                for si in self.grid.get((y, x), ()):
                    s = self.table.stops[si]
                    d = haversine_m(lat, lon, s[2], s[3])
                    if d <= radius:
                        out.append((d, si))
        out.sort()
        return out

    def corridors(self, a: tuple[float, float], b: tuple[float, float]) -> list[dict[str, Any]]:
        """Rides grouped by boarding and alighting place, least travel at the two ends first."""

        def nearest(p: tuple[float, float], boarding: bool) -> dict[int, tuple[float, int]]:
            best: dict[int, tuple[float, int]] = {}
            for d, si in self.near(*p, ACCESS_RADIUS_M):
                for ri, pos in self.at[si]:
                    r = self.table.routes[ri]
                    if ri in best:
                        continue
                    if boarding and (pos in (r.get("nb") or ()) or pos == len(r["s"]) - 1):
                        continue
                    if not boarding and (pos in (r.get("na") or ()) or pos == 0):
                        continue
                    best[ri] = (d, pos)
            return best

        ends = nearest(b, False)
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for ri, (d1, i) in nearest(a, True).items():
            hit = ends.get(ri)
            if not hit or hit[1] <= i:
                continue
            r = self.table.routes[ri]
            x, y = self.table.stops[r["s"][i]], self.table.stops[r["s"][hit[1]]]
            g = groups.setdefault((x[1], y[1]), {
                "from": {"uid": x[0], "name": x[1], "lat": x[2], "lon": x[3], "distance_m": d1},
                "to": {"uid": y[0], "name": y[1], "lat": y[2], "lon": y[3], "distance_m": hit[0]},
                "rides": [],
            })
            g["rides"].append((ri, i, hit[1]))
        out = sorted(groups.values(), key=lambda g: g["from"]["distance_m"] + g["to"]["distance_m"])
        return out[:MAX_CORRIDORS]

    def timed(self, corridor: dict[str, Any], day_bit: int, *, after: Optional[int] = None,
              arrive_by: Optional[int] = None) -> list[dict[str, Any]]:
        """Each route's best ride: the next one at or after `after`, or the last one in by `arrive_by`."""
        out: dict[str, dict[str, Any]] = {}
        for ri, i, j in corridor["rides"]:
            r = self.table.routes[ri]
            ride = self.table.ride_min(r, i, j)
            if arrive_by is not None:
                runs = [t for t in self.table.departures(r, i, day_bit) if arrive_by - MAX_WAIT_MIN <= t + ride <= arrive_by]
                hit: Optional[dict[str, Any]] = {"at": runs[-1]} if runs else None
            else:
                hit = self.table.next(r, i, after or 0, day_bit)
                if hit and (hit.get("ended") or hit["at"] - (after or 0) > MAX_WAIT_MIN):
                    hit = None
            if hit is None:
                continue
            row = {**hit, "route": r, "i": i, "j": j, "ride": ride, "arrive": hit["at"] + ride}
            prev = out.get(r["n"])
            better = prev is None or (row["at"] > prev["at"] if arrive_by is not None else row["arrive"] < prev["arrive"])
            if better:
                out[r["n"]] = row
        return sorted(out.values(), key=(lambda x: -x["at"]) if arrive_by is not None else (lambda x: x["arrive"]))


class CoachService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._index: Optional[CoachIndex] = None
        self._loaded = False

    def index(self) -> Optional[CoachIndex]:
        with self._lock:
            if not self._loaded:
                table = transit_timetables.city("InterCity")
                self._index = CoachIndex(table) if table else None
                self._loaded = True
            return self._index


coach_service = CoachService()
