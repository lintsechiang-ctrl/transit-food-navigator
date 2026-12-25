"""Greater Taipei (Taipei + New Taipei) free bus open data service."""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Optional

import requests

from backend.config import LOCAL_CACHE_DIR
from backend.http_client import pooled_get

logger = logging.getLogger(__name__)

from backend.geo import (
    angular_diff,
    bearing_to_zh,
    estimate_walk_minutes,
    extract_address_direction_hint,
    haversine_m,
    initial_bearing,
    strip_direction_hint,
    with_next_stop,
)

CITY_SOURCES: dict[str, str] = {
    "TPE": "https://tcgbusfs.blob.core.windows.net/blobbus",
    "NTPC": "https://tcgbusfs.blob.core.windows.net/ntpcbus",
}

STATIC_TTL_SECONDS = 6 * 3600
DYNAMIC_TTL_SECONDS = 20
DYNAMIC_TTL_ALERT_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = 18


def _fetch_gz_json(city: str, filename: str) -> list[dict[str, Any]]:
    base = CITY_SOURCES[city]
    url = f"{base}/{filename}"
    resp = pooled_get(requests, url, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    raw = gzip.decompress(resp.content)
    data = json.loads(raw)
    if isinstance(data, list):
        return data
    items = data.get("BusInfo", [])
    return items if isinstance(items, list) else []


def _fetch_static(city: str, filename: str) -> list[dict[str, Any]]:
    """A daily feed, or its last good copy on this computer when the source is broken."""
    copy = LOCAL_CACHE_DIR / "bus_static" / f"{city}_{filename}"
    try:
        rows = _fetch_gz_json(city, filename)
        if not rows:
            raise ValueError("empty feed")
    except Exception as exc:
        try:
            rows = json.loads(gzip.decompress(copy.read_bytes()))
        except Exception:
            raise exc
        logger.warning("Bus feed %s/%s is broken (%s); using the last good copy", city, filename, type(exc).__name__)
        return rows
    if os.getenv("TESTING") != "1":
        try:
            copy.parent.mkdir(parents=True, exist_ok=True)
            tmp = copy.with_suffix(".tmp")
            tmp.write_bytes(gzip.compress(json.dumps(rows, ensure_ascii=False).encode("utf-8"), 6))
            tmp.replace(copy)
        except Exception as exc:
            logger.warning("Could not keep a copy of the bus feed: %s", exc)
    return rows


def _fetch_gz_json_safe(city: str, filename: str) -> list[dict[str, Any]]:
    try:
        return _fetch_gz_json(city, filename)
    except Exception:
        return []


def format_crowd(level_raw: Any, remaining_num: Any = None) -> Optional[dict[str, Any]]:
    """Format BusSeatEvent Level (0=舒適, 1=普通, 2=擁擠) into structured UI payload."""
    if level_raw is None or level_raw == "":
        return None
    try:
        lv = int(float(level_raw))
    except (TypeError, ValueError):
        return None

    rem: Optional[int] = None
    try:
        if remaining_num is not None and remaining_num != "":
            rem = int(float(remaining_num))
    except (TypeError, ValueError):
        rem = None

    if lv == 0:
        return {"level": 0, "code": "comfortable", "label": "舒適", "filled": 1, "remaining_num": rem}
    if lv == 1:
        return {"level": 1, "code": "normal", "label": "普通", "filled": 2, "remaining_num": rem}
    if lv == 2:
        return {"level": 2, "code": "crowded", "label": "擁擠", "filled": 3, "remaining_num": rem}
    return None


def _norm_name(name: str) -> str:
    return re.sub(r"[\s\(\)（）]", "", name or "").strip()


def _safe_float(val: Any) -> Optional[float]:
    try:
        v = float(val)
        if v == 0.0 or not (-90 <= v <= 180):
            return None
        return v
    except (TypeError, ValueError):
        return None


def _safe_azimuth(val: Any) -> Optional[float]:
    """Parse bus compass azimuth in [0, 360] (preserving 0 deg North and >180 deg West)."""
    try:
        v = float(val)
        if not (0.0 <= v <= 360.0):
            return None
        return v
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def format_eta(raw_sec: Any) -> dict[str, Any]:
    """Convert raw EstimateTime string/int into structured display payload."""
    if raw_sec is None:
        return {
            "seconds": None,
            "status": "unknown",
            "label": "無資料",
            "sort_key": 999999,
        }
    try:
        sec = int(float(raw_sec))
    except (TypeError, ValueError):
        return {
            "seconds": None,
            "status": "unknown",
            "label": "無資料",
            "sort_key": 999999,
        }

    if sec == -1:
        return {"seconds": None, "status": "not_departed", "label": "未發車", "sort_key": 900000}
    if sec == -2:
        return {"seconds": None, "status": "no_stop", "label": "交管不停", "sort_key": 920000}
    if sec == -3:
        return {"seconds": None, "status": "last_passed", "label": "末班已過", "sort_key": 940000}
    if sec == -4:
        return {"seconds": None, "status": "not_operating", "label": "今日未營運", "sort_key": 960000}
    if sec < 0:
        return {"seconds": None, "status": "not_departed", "label": "未發車", "sort_key": 910000}

    if sec <= 60:
        return {"seconds": sec, "status": "arriving", "label": "進站中", "sort_key": sec}
    if sec <= 180:
        mins = max(2, round(sec / 60))
        return {"seconds": sec, "status": "soon", "label": f"{mins}分", "sort_key": sec}
    mins = max(3, round(sec / 60))
    return {"seconds": sec, "status": "eta", "label": f"{mins}分", "sort_key": sec}


LONG_GAP_M = 1100.0  # no stop for this long: expressway, tunnel, bridge
SAME_GAP_M = 500.0  # both ends this close: the routes use the same road


def _long_gaps(route_stops: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, tuple[str, float, list[str]]]:
    """Long gaps between stops, each with the same gap on other routes (912, 915, 647 all use 信義快速道路)."""
    gaps: list[tuple[dict[str, Any], dict[str, Any], float]] = []
    cells: dict[tuple[int, int], list[int]] = {}
    for dirs in route_stops.values():
        for arr in dirs.values():
            for a, b in zip(arr, arr[1:]):
                m = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
                if m >= LONG_GAP_M:
                    cells.setdefault((int(a["lat"] * 200), int(a["lon"] * 200)), []).append(len(gaps))
                    gaps.append((a, b, m))
    out: dict[str, tuple[str, float, list[str]]] = {}
    for a, b, m in gaps:
        y, x = int(a["lat"] * 200), int(a["lon"] * 200)
        same = [
            q["stop_key"]
            for dy in (-1, 0, 1) for dx in (-1, 0, 1) for i in cells.get((y + dy, x + dx), ())
            for p, q, n in (gaps[i],)
            if q["stop_key"] != b["stop_key"] and abs(n - m) <= 0.2 * m
            and haversine_m(a["lat"], a["lon"], p["lat"], p["lon"]) <= SAME_GAP_M
            and haversine_m(b["lat"], b["lon"], q["lat"], q["lon"]) <= SAME_GAP_M
        ]
        out[b["stop_key"]] = (a["stop_key"], m, same)
    return out


def _grid_cell(lat: float, lon: float) -> tuple[int, int]:
    return (int(lat * 200), int(lon * 200))


def _format_hhmm(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) == 4 and s.isdigit():
        return f"{s[:2]}:{s[2:]}"
    return s


def _parse_window(first_raw: Any, last_raw: Any) -> Optional[tuple[int, int]]:
    """('0545', '2300') -> (345, 1380); a last bus after midnight gets +1440. None if unknown."""
    vals: list[int] = []
    for raw in (first_raw, last_raw):
        s = str(raw or "").strip()
        if len(s) != 4 or not s.isdigit() or int(s[:2]) > 24 or int(s[2:]) > 59:
            return None
        vals.append(int(s[:2]) * 60 + int(s[2:]))
    first, last = vals
    if first == last == 0:
        return None
    return first, last if last >= first else last + 1440


def _service_windows(r: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """Departure windows from the terminal, keyed by go_back plus 'h' for the weekend timetable."""
    out: dict[str, tuple[int, int]] = {}
    for key, first, last in (
        ("0", "goFirstBusTime", "goLastBusTime"),
        ("1", "backFirstBusTime", "backLastBusTime"),
        ("0h", "holidayGoFirstBusTime", "holidayGoLastBusTime"),
        ("1h", "holidayBackFirstBusTime", "holidayBackLastBusTime"),
    ):
        w = _parse_window(r.get(first), r.get(last))
        if w:
            out[key] = w
    return out


def _parse_headway_min(
    peak_raw: str, offpeak_raw: str = "", headway_desc: str = "", bustime_desc: str = ""
) -> int:
    """Parse Taipei/NTPC headway strings ('0406' -> 5m, '15-20' -> 18m, '0000' -> 26m fixed schedule)
    and fall back to headwayDesc / busTimeDesc intervals or fixed departure timetables."""
    for raw in (peak_raw, offpeak_raw):
        s = (raw or "").strip()
        if not s:
            continue
        if len(s) == 4 and s.isdigit():
            lo, hi = int(s[:2]), int(s[2:])
            if lo == 0 and hi == 0:
                continue
            vals = [v for v in (lo, hi) if 0 < v <= 120]
            if vals:
                return max(3, round(sum(vals) / len(vals)))
        nums = [int(x) for x in re.findall(r"\d+", s) if 0 < int(x) <= 120]
        if nums:
            return max(3, round(sum(nums[:2]) / len(nums[:2])))

    # Parse descriptive headway text (e.g. "15-25分", "20~30分") or fixed timetables ("0800 0830 0900")
    desc_text = f"{headway_desc or ''} {bustime_desc or ''}".strip()
    if desc_text:
        m = re.search(r"(\d{1,2})\s*[-~～]\s*(\d{1,2})\s*分", desc_text)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if 2 <= lo <= hi <= 90:
                return max(4, round((lo + hi) / 2))
        times: list[int] = []
        for hh, mm in re.findall(r"(?<!\d)([01]\d|2[0-3]):?([0-5]\d)(?!\d)", desc_text):
            t_min = int(hh) * 60 + int(mm)
            if not times or t_min > times[-1]:
                times.append(t_min)
        if len(times) >= 3:
            gaps = sorted(times[i] - times[i - 1] for i in range(1, len(times)) if 5 <= times[i] - times[i - 1] <= 120)
            if gaps:
                med = gaps[len(gaps) // 2]
                return max(6, min(45, int(round(med))))

    if (peak_raw or "").strip() == "0000" or (offpeak_raw or "").strip() == "0000":
        return 26
    if not (peak_raw or "").strip() and not (offpeak_raw or "").strip():
        return 20
    return 12


def _clock_min(raw: Any) -> Optional[int]:
    s = str(raw or "").strip()
    if len(s) != 4 or not s.isdigit() or int(s[2:]) > 59:
        return None
    return int(s[:2]) * 60 + int(s[2:])


def _official_headways(
    raw: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]], path_routes: dict[str, str]
) -> dict[str, dict[int, tuple[list[tuple[int, int, int]], list[int]]]]:
    """route_key -> weekday (0 = Monday) -> (headway bands [(from, to, minutes)], fixed departures).

    raw: city -> (GetSemiTimeTable rows, GetTimeTable rows). Both list departures from the terminal
    and do not say which direction. DateValue counts the days from 1 = Sunday.
    """
    out: dict[str, dict[int, tuple[list[tuple[int, int, int]], list[int]]]] = {}
    for city, (bands, departures) in raw.items():
        for is_band, rows in ((True, bands), (False, departures)):
            for x in rows:
                day = str(x.get("DateValue") or "")
                if str(x.get("DateType")) != "0" or day not in ("1", "2", "3", "4", "5", "6", "7"):
                    continue
                path = f"{city}:{str(x.get('PathAttributeId') or '').strip()}"
                table = out.setdefault(path_routes.get(path, path), {}).setdefault((int(day) - 2) % 7, ([], []))
                if is_band:
                    start, end = _clock_min(x.get("StartTime")), _clock_min(x.get("EndTime"))
                    gaps = [int(v) for v in (x.get("LongHeadway"), x.get("LowHeadway")) if str(v or "").isdigit() and int(v) > 0]
                    if start is not None and end is not None and gaps:
                        table[0].append((start, end if end > start else end + 1440, round(sum(gaps) / len(gaps))))
                else:
                    at = _clock_min(x.get("DepartureTime"))
                    if at is not None:
                        table[1].append(at + 1440 if at < 3 * 60 else at)
    for days in out.values():
        for day, (bands_, times) in days.items():
            days[day] = (sorted(bands_), sorted(set(times)))
    return out


@dataclass
class StaticBusIndex:
    built_at: float
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    route_stops: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)
    # Fast-road gaps: stop_key -> (previous stop_key, metres, same gap on other routes)
    long_gaps: dict[str, tuple[str, float, list[str]]] = field(default_factory=dict)
    stop_lookup: dict[str, dict[str, Any]] = field(default_factory=dict)
    physical_stops: list[dict[str, Any]] = field(default_factory=list)
    physical_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    grid: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    # The live vehicle feed (GetBusData) often reports a sub-route ``pathAttributeId``
    # instead of the route ``Id``; map "city:pathAttributeId" -> route_key.
    path_routes: dict[str, str] = field(default_factory=dict)
    # Official headways and departures, see _official_headways
    headways: dict[str, dict[int, tuple[list[tuple[int, int, int]], list[int]]]] = field(default_factory=dict)


def _data_age_seconds(data_time: Any) -> Optional[float]:
    """Age of a bus GPS record ("2026-12-24 00:20:38", Taiwan time); None when missing or unreadable."""
    try:
        dt = datetime.fromisoformat(str(data_time or "").strip().replace("/", "-"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return max(0.0, time.time() - dt.timestamp())


class BusService:
    """Greater Taipei real-time bus service with physical pole anti-wrong-side clustering."""

    def __init__(self) -> None:
        self._static_lock = threading.Lock()
        self._dynamic_lock = threading.Lock()
        self._static: Optional[StaticBusIndex] = None
        self._static_retry_after: float = 0.0
        self._dynamic_at: float = 0.0
        self._dynamic_retry_after: float = 0.0
        self._eta_by_stop: dict[str, int] = {}
        self._buses_by_route_dir: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._crowd_by_bus_id: dict[str, dict[str, Any]] = {}
        self._dyn_seg_min: dict[str, float] = {}
        self._dyn_cum_by_route_dir: dict[tuple[str, str], list[float]] = {}
        self._fast_polling: bool = False

    def set_fast_polling(self, enabled: bool) -> None:
        """Use shorter dynamic cache TTL while active bus alerts are running."""
        self._fast_polling = bool(enabled)

    def dynamic_updated_at(self) -> float:
        """When live ETA / positions were last fetched successfully (epoch seconds)."""
        return self._dynamic_at

    def get_cum_min(self, route_key: str, gb: str, pos: int, fallback: float = 0.0) -> float:
        """Return live-calibrated cumulative minutes at (route_key, gb, pos), falling back to static."""
        cums = self._dyn_cum_by_route_dir.get((route_key, gb))
        if cums and 0 <= pos < len(cums):
            return cums[pos]
        return fallback

    def runs_at(self, route_key: str, stop_key: str, when: datetime) -> Optional[bool]:
        """Whether the route still serves this stop at `when` by its first/last bus; None if unknown."""
        idx = self._static
        meta = idx.routes.get(route_key) if idx else None
        stop = idx.stop_lookup.get(stop_key) if idx else None
        if not meta or not stop:
            return None
        gb = stop["go_back"]
        windows = meta.get("service_windows") or {}
        cum = self.get_cum_min(route_key, gb, stop.get("pos", 0), stop.get("cum_min", 0.0))
        minute = when.hour * 60 + when.minute
        known = False
        # After midnight the bus may belong to the previous day's timetable
        for day, m in ((when, minute), (when - timedelta(days=1), minute + 1440)):
            window = (windows.get(f"{gb}h") if day.weekday() >= 5 else None) or windows.get(gb)
            if window is None:
                continue
            known = True
            if window[0] + cum - 10 <= m <= window[1] + cum + 3:
                return True
        return False if known else None

    def headway_at(self, route_key: str, stop_key: str, when: datetime) -> Optional[int]:
        """Official minutes between buses at this stop around `when`; None when nothing is published."""
        idx = self._static
        days = idx.headways.get(route_key) if idx else None
        if not days:
            return None
        minute, day = when.hour * 60 + when.minute, when
        if minute < 3 * 60:  # after midnight: the previous day's timetable
            minute, day = minute + 1440, when - timedelta(days=1)
        bands, times = days.get(day.weekday()) or ([], [])
        stop = idx.stop_lookup.get(stop_key)
        if stop:  # the tables are for the terminal; this bus left there earlier
            minute -= round(self.get_cum_min(route_key, stop["go_back"], stop.get("pos", 0), stop.get("cum_min", 0.0)))
        for start, end, gap in bands:
            if start <= minute < end:
                return gap
        if len(times) < 2:
            return None
        i = next((n for n, t in enumerate(times) if t >= minute), len(times) - 1)
        return max(3, times[max(1, i)] - times[max(1, i) - 1])

    def is_express_route(self, route_key: str) -> bool:
        idx = self._static
        if idx is None:
            return False
        return bool((idx.routes.get(route_key) or {}).get("is_express"))

    def _build_static_index(self) -> StaticBusIndex:
        with ThreadPoolExecutor(max_workers=8) as pool:
            timetable_feeds = {
                city: [pool.submit(_fetch_static, city, f) for f in ("GetSemiTimeTable.gz", "GetTimeTable.gz")]
                for city in ("TPE", "NTPC")
            }
            feeds = {
                city: (pool.submit(_fetch_static, city, "GetRoute.gz"), pool.submit(_fetch_static, city, "GetStop.gz"))
                for city in ("TPE", "NTPC")
            }
            raw_routes: dict[str, list[dict[str, Any]]] = {}
            raw_stops: dict[str, list[dict[str, Any]]] = {}
            failed: Optional[Exception] = None
            for city, (f_routes, f_stops) in feeds.items():
                try:
                    raw_routes[city], raw_stops[city] = f_routes.result(), f_stops.result()
                except Exception as exc:
                    raw_routes.pop(city, None)
                    failed = exc
            # One city is better than none, but never replace a complete index with a partial one
            if failed is not None and (not raw_stops or self._static is not None):
                raise failed
            if failed is not None:
                logger.warning("Bus feeds of one city are unavailable; serving the other: %s", failed)
            raw_headways: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
            for city, futures in timetable_feeds.items():
                rows: list[list[dict[str, Any]]] = []
                for f in futures:
                    try:
                        rows.append(f.result())
                    except Exception as exc:  # only makes the wait estimate rougher
                        logger.warning("Bus timetable of %s unavailable: %s", city, type(exc).__name__)
                        rows.append([])
                raw_headways[city] = (rows[0], rows[1])

        routes: dict[str, dict[str, Any]] = {}
        path_routes: dict[str, str] = {}
        for city, items in raw_routes.items():
            for r in items:
                rid = str(r.get("Id", "")).strip()
                if not rid:
                    continue
                route_key = f"{city}:{rid}"
                path_id = str(r.get("pathAttributeId") or "").strip()
                if path_id and path_id != rid:
                    path_routes[f"{city}:{path_id}"] = route_key
                if route_key in routes:  # GetRoute repeats a route once per sub-route
                    windows = routes[route_key]["service_windows"]
                    for key, (first, last) in _service_windows(r).items():
                        old = windows.get(key, (first, last))
                        windows[key] = (min(old[0], first), max(old[1], last))
                    continue
                dep = (r.get("departureZh") or "").strip()
                dest = (r.get("destinationZh") or "").strip()
                peak_hw = (r.get("peakHeadway") or "").strip()
                off_hw = (r.get("offPeakHeadway") or "").strip()
                hw_desc = (r.get("headwayDesc") or "").strip()
                bt_desc = (r.get("busTimeDesc") or "").strip()
                seg_buf = (r.get("segmentBufferZh") or "").strip()
                routes[route_key] = {
                    "route_key": route_key,
                    "city": city,
                    "route_id": rid,
                    "name": (r.get("nameZh") or str(rid)).strip(),
                    "departure": dep,
                    "destination": dest,
                    "provider": (r.get("providerName") or "").strip(),
                    "ticket_desc": (r.get("ticketPriceDescriptionZh") or "").strip(),
                    "first_bus": _format_hhmm(r.get("goFirstBusTime", "")),
                    "last_bus": _format_hhmm(r.get("goLastBusTime", "")),
                    "service_windows": _service_windows(r),
                    "headway_peak": peak_hw,
                    "headway_offpeak": off_hw,
                    "est_headway_min": _parse_headway_min(peak_hw, off_hw, hw_desc, bt_desc),
                    "holiday_desc": (r.get("holidayHeadwayDesc") or "").strip(),
                    "is_express": any(k in seg_buf for k in ("國道", "快速", "高架")),
                }

        # Group stops by (route_key, goBack)
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for city, items in raw_stops.items():
            for s in items:
                rid = str(s.get("routeId", "")).strip()
                sid = str(s.get("Id", "")).strip()
                if not rid or not sid:
                    continue
                lat = _safe_float(s.get("latitude"))
                lon = _safe_float(s.get("longitude"))
                if lat is None or lon is None or not (24.5 <= lat <= 25.5 and 121.0 <= lon <= 122.2):
                    continue
                gb = str(s.get("goBack", "0")).strip()
                if gb not in ("0", "1"):
                    gb = "0"
                route_key = f"{city}:{rid}"
                stop_key = f"{city}:{sid}"
                entry = {
                    "stop_key": stop_key,
                    "city": city,
                    "stop_id": sid,
                    "route_key": route_key,
                    "name": (s.get("nameZh") or "").strip(),
                    "seq": _safe_int(s.get("seqNo"), 0),
                    "go_back": gb,
                    "lat": lat,
                    "lon": lon,
                    "address": (s.get("address") or "").strip(),
                    "stop_location_id": str(s.get("stopLocationId") or "").strip(),
                }
                grouped.setdefault((route_key, gb), []).append(entry)

        route_stops: dict[str, dict[str, list[dict[str, Any]]]] = {}
        stop_lookup: dict[str, dict[str, Any]] = {}

        # Compute exact bearing and next 2 stops along each route direction
        for (route_key, gb), arr in grouped.items():
            arr.sort(key=lambda x: x["seq"])
            route_meta = routes.get(route_key)
            if route_meta:
                headsign = (
                    route_meta["destination"] if gb == "0" else route_meta["departure"]
                ) or (arr[-1]["name"] if arr else "")
                route_name = route_meta["name"]
            else:
                headsign = arr[-1]["name"] if arr else ""
                route_name = route_key

            n = len(arr)
            cum_min = 0.0
            for i, st in enumerate(arr):
                seg_min = 0.0
                if i > 0:
                    seg_d = haversine_m(arr[i - 1]["lat"], arr[i - 1]["lon"], st["lat"], st["lon"])
                    if seg_d >= 1100.0:
                        # Expressway / tunnel / bridge segment without intermediate stops (~49 km/h)
                        seg_min = (seg_d * 1.15) / 820.0 + 0.30
                        if route_meta is not None:
                            route_meta["is_express"] = True
                    elif st["lon"] >= 121.578 or seg_d >= 450.0:
                        # Suburban provincial highway / sparse-stop corridor (e.g. 深坑文山路・北深路)
                        seg_min = (seg_d * 1.18) / 560.0 + 0.28
                    else:
                        # Urban road with traffic signals & boarding dwell
                        seg_min = (seg_d * 1.20) / 410.0 + 0.40
                    cum_min += seg_min

                bearing: Optional[float] = None
                # Look forward to next distinct coordinate stop
                for j in range(i + 1, min(n, i + 4)):
                    d = haversine_m(st["lat"], st["lon"], arr[j]["lat"], arr[j]["lon"])
                    if d >= 8.0:
                        bearing = initial_bearing(st["lat"], st["lon"], arr[j]["lat"], arr[j]["lon"])
                        break
                # Fallback to previous stop -> current stop
                if bearing is None:
                    for j in range(i - 1, max(-1, i - 4), -1):
                        d = haversine_m(arr[j]["lat"], arr[j]["lon"], st["lat"], st["lon"])
                        if d >= 8.0:
                            bearing = initial_bearing(arr[j]["lat"], arr[j]["lon"], st["lat"], st["lon"])
                            break
                if bearing is None:
                    bearing = extract_address_direction_hint(st["address"])

                next_stops = [arr[k]["name"] for k in range(i + 1, min(n, i + 3)) if arr[k]["name"]]
                st["pos"] = i
                st["static_seg_min"] = round(seg_min, 3)
                st["cum_min"] = round(cum_min, 2)
                st["bearing"] = bearing
                st["compass"] = with_next_stop(bearing_to_zh(bearing), next_stops[:1])
                st["next_stops"] = next_stops
                st["headsign"] = headsign
                st["route_name"] = route_name
                st["loop_into"] = None
                stop_lookup[st["stop_key"]] = st

            route_stops.setdefault(route_key, {})[gb] = arr

        # Same stop on the other side of the road: its next stop is how a rider notices the mistake
        for dirs in route_stops.values():
            for gb, arr in dirs.items():
                others = {}
                for other in dirs.get("1" if gb == "0" else "0", []):
                    if other["next_stops"]:
                        others.setdefault(other["name"], other)
                for st in arr:
                    other = others.get(st["name"])
                    if other and st["next_stops"] and 12.0 <= haversine_m(st["lat"], st["lon"], other["lat"], other["lon"]) <= 200.0:
                        st["compass"] = with_next_stop(st["compass"], st["next_stops"][:1], other["next_stops"][0])

        # Detect one-way turnaround loops (e.g. 912 at 市政府, 949 around 台電大樓/古亭/師大, 棕21/綠1)
        for route_key, dirs in route_stops.items():
            if "0" not in dirs or "1" not in dirs:
                continue
            for gb_a, gb_b in (("0", "1"), ("1", "0")):
                arr_a, arr_b = dirs[gb_a], dirs[gb_b]
                if len(arr_a) < 4 or len(arr_b) < 4:
                    continue
                gap_m = haversine_m(arr_a[-1]["lat"], arr_a[-1]["lon"], arr_b[0]["lat"], arr_b[0]["lon"])
                if gap_m > 1100.0:
                    continue
                # Walk backwards from the end of gb_a through stops on the one-way turnaround loop
                # (up to 18 stops / 3.2km; allow at most 1 shared pass-through stop name if the stop before it is unique).
                b_all_norms = {_norm_name(s["name"]) for s in arr_b}
                bridge_min = max(0.8, (gap_m * 1.25) / 380.0 + 0.5)
                min_idx = max(0, len(arr_a) - 18)
                shared_used = 0
                for k in range(len(arr_a) - 1, min_idx - 1, -1):
                    st_a = arr_a[k]
                    if _norm_name(st_a["name"]) in b_all_norms:
                        if shared_used == 0 and k - 1 >= min_idx and _norm_name(arr_a[k - 1]["name"]) not in b_all_norms:
                            shared_used += 1
                        else:
                            break
                    if haversine_m(st_a["lat"], st_a["lon"], arr_a[-1]["lat"], arr_a[-1]["lon"]) > 3200.0:
                        break
                    rem_stops = (len(arr_a) - 1 - k) + 1
                    rem_min = (arr_a[-1]["cum_min"] - st_a["cum_min"]) + bridge_min
                    st_a["loop_into"] = {
                        "next_gb": gb_b,
                        "extra_stops": rem_stops,
                        "extra_min": round(rem_min, 2),
                        "bridge_min": round(bridge_min, 2),
                        "headsign": arr_b[0]["headsign"],
                    }

        # Cluster route-stops into physical poles without merging opposite sides of road
        physical_stops: list[dict[str, Any]] = []
        grid: dict[tuple[int, int], list[int]] = {}

        for st in stop_lookup.values():
            norm = _norm_name(st["name"])
            if not norm:
                continue
            cx, cy = _grid_cell(st["lat"], st["lon"])
            matched_idx: Optional[int] = None

            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for idx in grid.get((cx + dx, cy + dy), ()):
                        pole = physical_stops[idx]
                        if pole["norm_name"] != norm:
                            continue
                        dist = haversine_m(st["lat"], st["lon"], pole["lat"], pole["lon"])
                        if dist > 25.0:
                            continue
                        same_loc_id = (
                            bool(st["stop_location_id"])
                            and st["city"] == pole["city"]
                            and st["stop_location_id"] == pole["stop_location_id"]
                        )
                        if same_loc_id:
                            matched_idx = idx
                            break
                        b1 = st["bearing"]
                        b2 = pole["bearing"]
                        if b1 is not None and b2 is not None:
                            ang = angular_diff(b1, b2)
                            if ang <= 65.0 or (dist <= 12.0 and ang <= 115.0):
                                matched_idx = idx
                                break
                    if matched_idx is not None:
                        break
                if matched_idx is not None:
                    break

            route_ref = {
                "stop_key": st["stop_key"],
                "seq": st["seq"],
                "pos": st["pos"],
                "cum_min": st["cum_min"],
                "loop_into": st["loop_into"],
                "route_key": st["route_key"],
                "route_name": st["route_name"],
                "go_back": st["go_back"],
                "headsign": st["headsign"],
                "next_stops": st["next_stops"],
                "city": st["city"],
                "bearing": st["bearing"],
            }

            if matched_idx is not None:
                pole = physical_stops[matched_idx]
                # Deduplicate same route+direction on same pole
                exists = any(
                    r["route_key"] == route_ref["route_key"] and r["go_back"] == route_ref["go_back"]
                    for r in pole["routes"]
                )
                if not exists:
                    pole["routes"].append(route_ref)
                if not pole["address"] and st["address"]:
                    pole["address"] = st["address"]
                if pole["bearing"] is None and st["bearing"] is not None:
                    pole["bearing"] = st["bearing"]
                    pole["compass"] = bearing_to_zh(st["bearing"])
                st["pole_id"] = pole["pole_id"]
            else:
                pole_id = f"P{len(physical_stops)}"
                pole = {
                    "pole_id": pole_id,
                    "city": st["city"],
                    "name": st["name"],
                    "norm_name": norm,
                    "lat": st["lat"],
                    "lon": st["lon"],
                    "address": st["address"],
                    "bearing": st["bearing"],
                    "compass": st["compass"],
                    "stop_location_id": st["stop_location_id"],
                    "routes": [route_ref],
                    "opposite_pole_ids": [],
                }
                idx = len(physical_stops)
                physical_stops.append(pole)
                grid.setdefault((cx, cy), []).append(idx)
                st["pole_id"] = pole_id

        # Prefer official address direction hint (e.g. "(向南)") for pole compass if present
        for pole in physical_stops:
            addr_hint = extract_address_direction_hint(pole["address"])
            if addr_hint is not None:
                pole["bearing"] = addr_hint
                pole["compass"] = bearing_to_zh(addr_hint)

        # Link opposite-side poles (same name, within 140m, bearing diff >= 100 deg)
        for idx, pole in enumerate(physical_stops):
            cx, cy = _grid_cell(pole["lat"], pole["lon"])
            opps: list[str] = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for other_idx in grid.get((cx + dx, cy + dy), ()):
                        if other_idx == idx:
                            continue
                        other = physical_stops[other_idx]
                        if other["norm_name"] != pole["norm_name"]:
                            continue
                        dist = haversine_m(pole["lat"], pole["lon"], other["lat"], other["lon"])
                        if dist > 140.0:
                            continue
                        if pole["bearing"] is not None and other["bearing"] is not None:
                            if angular_diff(pole["bearing"], other["bearing"]) >= 100.0:
                                opps.append(other["pole_id"])
                        elif dist >= 12.0:
                            opps.append(other["pole_id"])
            pole["opposite_pole_ids"] = opps[:3]

        physical_by_id = {p["pole_id"]: p for p in physical_stops}
        for pole in physical_stops:
            names = [r["next_stops"][0] for r in pole["routes"] if r["next_stops"]]
            pole["compass"] = with_next_stop(pole["compass"], names)
            pole["address"] = strip_direction_hint(pole["address"])
        for pole in physical_stops:
            for oid in pole["opposite_pole_ids"][:1]:
                names = [r["next_stops"][0] for r in pole["routes"] if r["next_stops"]]
                pole["compass"] = with_next_stop(pole["compass"], names, str(physical_by_id[oid]["compass"].get("next") or ""))
        for st in stop_lookup.values():
            st["address"] = strip_direction_hint(st["address"])
        return StaticBusIndex(
            built_at=time.time(),
            routes=routes,
            route_stops=route_stops,
            long_gaps=_long_gaps(route_stops),
            stop_lookup=stop_lookup,
            physical_stops=physical_stops,
            physical_by_id=physical_by_id,
            grid=grid,
            path_routes=path_routes,
            headways=_official_headways(raw_headways, path_routes),
        )

    def side_check(self, stop_key: str) -> Optional[dict[str, str]]:
        """{"next", "wrong_next"}: next stop of this route here, and on the wrong side of the road."""
        st = self._static.stop_lookup.get(stop_key) if self._static is not None else None
        compass = (st or {}).get("compass") or {}
        if not compass.get("next"):
            return None
        return {"next": str(compass["next"]), "wrong_next": str(compass.get("wrong_next") or "")}

    def _get_static(self) -> StaticBusIndex:
        now = time.time()
        with self._static_lock:
            if self._static is not None and (
                (now - self._static.built_at) < STATIC_TTL_SECONDS or now < self._static_retry_after
            ):
                return self._static
            try:
                self._static = self._build_static_index()
                if len({r["city"] for r in self._static.routes.values()}) == 1:
                    self._static.built_at = now - STATIC_TTL_SECONDS  # half the data: try again in 5 minutes
                    self._static_retry_after = now + 300.0
                    return self._static
                self._static_retry_after = 0.0
                return self._static
            except Exception:
                if self._static is not None:
                    logger.exception("Static bus index rebuild failed; keeping stale cache for 5 minutes")
                    self._static_retry_after = now + 300.0
                    return self._static
                raise

    def _refresh_dynamic(self, idx: StaticBusIndex) -> None:
        now = time.time()
        ttl = DYNAMIC_TTL_ALERT_SECONDS if self._fast_polling else DYNAMIC_TTL_SECONDS
        with self._dynamic_lock:
            if self._eta_by_stop and (
                (now - self._dynamic_at) < ttl or now < self._dynamic_retry_after
            ):
                return

            try:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    f_tpe_e = pool.submit(_fetch_gz_json, "TPE", "GetEstimateTime.gz")
                    f_ntpc_e = pool.submit(_fetch_gz_json, "NTPC", "GetEstimateTime.gz")
                    f_tpe_b = pool.submit(_fetch_gz_json, "TPE", "GetBusData.gz")
                    f_ntpc_b = pool.submit(_fetch_gz_json, "NTPC", "GetBusData.gz")
                    f_tpe_c = pool.submit(_fetch_gz_json_safe, "TPE", "BusSeatEvent.gz")

                    eta_raw: dict[str, list[dict[str, Any]]] = {}
                    bus_raw: dict[str, list[dict[str, Any]]] = {}
                    errs: list[Exception] = []
                    for city, f_e, f_b in (("TPE", f_tpe_e, f_tpe_b), ("NTPC", f_ntpc_e, f_ntpc_b)):
                        try:
                            e_res = f_e.result()
                            b_res = f_b.result()
                            eta_raw[city] = e_res
                            bus_raw[city] = b_res
                        except Exception as exc:
                            errs.append(exc)
                    if not eta_raw:
                        raise errs[0]
                    if errs:
                        logger.warning("Partial bus feed refresh error (kept available city): %s", errs[0])
                    crowd_raw = f_tpe_c.result()
            except Exception:
                if self._eta_by_stop:
                    logger.exception("Dynamic bus refresh failed; backing off 15s and serving stale snapshot")
                    self._dynamic_retry_after = time.time() + 15.0
                    return
                raise

            crowd_map: dict[str, dict[str, Any]] = {}
            for c in crowd_raw:
                bid = str(c.get("BusID") or "").strip()
                if not bid:
                    continue
                formatted = format_crowd(c.get("Level"), c.get("RemainingNum"))
                if formatted is not None:
                    crowd_map[bid] = formatted

            fetched_eta_cities = set(eta_raw.keys())
            fetched_bus_cities = set(bus_raw.keys())
            eta_map: dict[str, int] = {}
            for sk, prev_val in self._eta_by_stop.items():
                if sk.split(":", 1)[0] not in fetched_eta_cities:
                    eta_map[sk] = prev_val
            for city, items in eta_raw.items():
                for item in items:
                    sid = str(item.get("StopID", "")).strip()
                    if not sid:
                        continue
                    stop_key = f"{city}:{sid}"
                    try:
                        val = int(float(item.get("EstimateTime")))
                    except (TypeError, ValueError):
                        continue
                    prev = eta_map.get(stop_key)
                    # Keep soonest non-negative ETA if duplicates exist
                    if prev is None or (val >= 0 and (prev < 0 or val < prev)):
                        eta_map[stop_key] = val

            bus_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for (rk, gb_prev), prev_buses in self._buses_by_route_dir.items():
                if rk.split(":", 1)[0] not in fetched_bus_cities:
                    bus_map[(rk, gb_prev)] = prev_buses
            for city, items in bus_raw.items():
                for b in items:
                    rid = str(b.get("RouteID", "")).strip()
                    gb = str(b.get("GoBack", "")).strip()
                    if not rid or gb not in ("0", "1"):
                        continue
                    lat = _safe_float(b.get("Latitude"))
                    lon = _safe_float(b.get("Longitude"))
                    if lat is None or lon is None:
                        continue
                    route_key = f"{city}:{rid}"
                    if route_key not in idx.route_stops:
                        route_key = idx.path_routes.get(route_key, route_key)
                    bid = str(b.get("BusID") or "").strip()
                    stops = idx.route_stops.get(route_key, {}).get(gb, [])
                    nearest_seq: Optional[int] = None
                    nearest_pos: Optional[int] = None
                    nearest_name: str = ""
                    if stops:
                        nearest_d = 450.0
                        for st in stops:
                            # Fast bounding-box pre-filter (~550m) to skip expensive trig haversine_m
                            if abs(lat - st["lat"]) > 0.005 or abs(lon - st["lon"]) > 0.005:
                                continue
                            d = haversine_m(lat, lon, st["lat"], st["lon"])
                            if d < nearest_d:
                                nearest_d = d
                                nearest_seq = st["seq"]
                                nearest_pos = st["pos"]
                                nearest_name = st["name"]

                    bus_map.setdefault((route_key, gb), []).append(
                        {
                            "bus_id": bid,
                            "low_floor": str(b.get("CarType", "")) in ("1", "2"),
                            "crowd": crowd_map.get(bid),
                            "nearest_seq": nearest_seq,
                            "nearest_pos": nearest_pos,
                            "nearest_name": nearest_name,
                            "azimuth": _safe_azimuth(b.get("Azimuth")),
                            "lat": lat,
                            "lon": lon,
                            "speed": b.get("Speed"),
                            "data_time": b.get("DataTime"),
                        }
                    )

            if crowd_map or "TPE" in fetched_eta_cities:
                self._crowd_by_bus_id = crowd_map or self._crowd_by_bus_id
            self._eta_by_stop = eta_map
            self._buses_by_route_dir = bus_map
            self._update_live_segment_times(idx, eta_map)
            self._dynamic_at = time.time()
            self._dynamic_retry_after = 0.0

    def _update_live_segment_times(self, idx: StaticBusIndex, eta_map: dict[str, int]) -> None:
        """Calibrate per-stop travel times across all Greater Taipei routes from live ETA deltas."""
        dyn_cums: dict[tuple[str, str], list[float]] = {}
        dyn_seg = self._dyn_seg_min
        # Fast roads: what each route shows now, so routes on the same road can share it
        gap_obs: dict[str, float] = {}
        for sk, (sk_prev, m, _same) in idx.long_gaps.items():
            a, b = eta_map.get(sk_prev), eta_map.get(sk)
            if a is None or b is None or a < 0:
                continue
            speed = m / max(1, b - a) * 3.6
            if b > a and 8.0 <= speed <= 100.0:  # outside this the two times belong to different buses
                gap_obs[sk] = (b - a) / 60.0
        for rk, dirs in idx.route_stops.items():
            for gb, arr in dirs.items():
                if not arr:
                    continue
                cums: list[float] = [0.0] * len(arr)
                acc = 0.0
                for i in range(1, len(arr)):
                    st_prev = arr[i - 1]
                    st_cur = arr[i]
                    sk = st_cur.get("stop_key")
                    sk_prev = st_prev.get("stop_key")
                    stat_seg = float(st_cur.get("static_seg_min") or max(0.3, st_cur.get("cum_min", 0.0) - st_prev.get("cum_min", 0.0)))
                    e_prev = eta_map.get(sk_prev) if sk_prev else None
                    e_cur = eta_map.get(sk) if sk else None
                    max_dt = max(240.0, stat_seg * 180.0)
                    gap = idx.long_gaps.get(sk) if sk else None
                    if gap is not None:
                        # Same road, same moment: with enough routes their median beats one odd reading
                        seen = [gap_obs[k] for k in gap[2] if k in gap_obs]
                        own = gap_obs.get(sk)
                        if own is not None:
                            seen = seen + [own] if len(seen) >= 3 else [own]
                        obs = median(seen) if seen else None
                        e_prev, e_cur = (0, obs * 60.0) if obs is not None else (None, None)
                    if sk and e_prev is not None and e_cur is not None and e_prev >= 0 and e_cur >= 0 and 5 <= (e_cur - e_prev) <= max_dt:
                        obs_min = (e_cur - e_prev) / 60.0
                        prev_est = dyn_seg.get(sk, stat_seg)
                        seg_min = round(0.70 * obs_min + 0.30 * prev_est, 3)
                        dyn_seg[sk] = seg_min
                    else:
                        prev_est = dyn_seg.get(sk) if sk else None
                        if sk and prev_est is not None:
                            seg_min = round(0.85 * prev_est + 0.15 * stat_seg, 3)
                            dyn_seg[sk] = seg_min
                        else:
                            seg_min = stat_seg
                    acc += seg_min
                    cums[i] = round(acc, 2)
                dyn_cums[(rk, gb)] = cums
        self._dyn_cum_by_route_dir = dyn_cums

    def _ensure_ready(self) -> StaticBusIndex:
        idx = self._get_static()
        self._refresh_dynamic(idx)
        return idx

    def start_background_warmup(self) -> None:
        """Warm up static and dynamic bus caches in a background daemon thread."""
        def _run() -> None:
            try:
                self._ensure_ready()
                logger.info("Background bus warmup completed")
            except Exception:
                logger.warning("Background bus warmup failed; will retry on request")

        threading.Thread(target=_run, daemon=True, name="bus-warmup").start()

    def _query_grid_poles(
        self, idx: StaticBusIndex, lat: float, lon: float, radius_m: float
    ) -> list[tuple[float, dict[str, Any]]]:
        radius_m = max(80.0, min(float(radius_m), 1500.0))
        cell_span = max(1, int(radius_m / 450.0) + 1)
        cx, cy = _grid_cell(lat, lon)

        candidates: list[tuple[float, dict[str, Any]]] = []
        seen_indices: set[int] = set()
        for dx in range(-cell_span, cell_span + 1):
            for dy in range(-cell_span, cell_span + 1):
                for p_idx in idx.grid.get((cx + dx, cy + dy), ()):
                    if p_idx in seen_indices:
                        continue
                    seen_indices.add(p_idx)
                    pole = idx.physical_stops[p_idx]
                    dist = haversine_m(lat, lon, pole["lat"], pole["lon"])
                    if dist <= radius_m:
                        candidates.append((dist, pole))
        candidates.sort(key=lambda x: x[0])
        return candidates

    def _find_approaching_bus(
        self, _idx: StaticBusIndex, route_key: str, go_back: str, target_seq: int, target_pos: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        live_buses = self._buses_by_route_dir.get((route_key, go_back), [])
        best_bus: Optional[dict[str, Any]] = None
        best_metric = -1
        for bus in live_buses:
            if target_pos is not None and bus.get("nearest_pos") is not None:
                npos = bus["nearest_pos"]
                if npos <= target_pos and npos > best_metric:
                    best_metric = npos
                    best_bus = {
                        "bus_id": bus["bus_id"],
                        "low_floor": bus["low_floor"],
                        "crowd": bus.get("crowd"),
                        "stops_away": max(0, target_pos - npos),
                        "nearest_name": bus.get("nearest_name") or "",
                    }
            else:
                nearest_seq = bus.get("nearest_seq")
                if nearest_seq is not None and nearest_seq <= target_seq and nearest_seq > best_metric:
                    best_metric = nearest_seq
                    best_bus = {
                        "bus_id": bus["bus_id"],
                        "low_floor": bus["low_floor"],
                        "crowd": bus.get("crowd"),
                        "stops_away": max(0, target_seq - nearest_seq),
                        "nearest_name": bus.get("nearest_name") or "",
                    }
        if best_bus is None:
            best_bus = self._bus_before_terminal(_idx, route_key, go_back, target_seq, target_pos)
        return best_bus

    def _bus_before_terminal(
        self, idx: StaticBusIndex, route_key: str, go_back: str, target_seq: int, target_pos: Optional[int]
    ) -> Optional[dict[str, Any]]:
        """For a stop at the start of a direction, the next bus is still finishing the other direction."""
        dirs = idx.route_stops.get(route_key, {})
        if target_pos is None:
            target_pos = next((st["pos"] for st in dirs.get(go_back, []) if st["seq"] == target_seq), None)
        if target_pos is None or target_pos > 3:
            return None
        other = "1" if go_back == "0" else "0"
        other_len = len(dirs.get(other, []))
        if not other_len:
            return None
        best: Optional[dict[str, Any]] = None
        for bus in self._buses_by_route_dir.get((route_key, other), []):
            npos = bus.get("nearest_pos")
            if npos is None or (best is not None and npos <= best["_npos"]):
                continue
            best = {**bus, "_npos": npos}
        if best is None:
            return None
        return {
            "bus_id": best["bus_id"],
            "low_floor": best["low_floor"],
            "crowd": best.get("crowd"),
            "stops_away": max(0, other_len - 1 - best["_npos"]) + target_pos + 1,
            "nearest_name": best.get("nearest_name") or "",
        }

    def get_nearby_physical_stops(
        self, lat: float, lon: float, radius_m: float = 450.0, limit: int = 30
    ) -> list[dict[str, Any]]:
        idx = self._ensure_ready()
        candidates = self._query_grid_poles(idx, lat, lon, radius_m)
        results: list[dict[str, Any]] = []
        for dist, pole in candidates[:limit]:
            routes_out: list[dict[str, Any]] = []
            for r in pole["routes"]:
                eta = format_eta(self._eta_by_stop.get(r["stop_key"]))
                approaching = (
                    self._find_approaching_bus(idx, r["route_key"], r["go_back"], r["seq"])
                    if eta["seconds"] is not None
                    else None
                )
                routes_out.append(
                    {
                        "route_key": r["route_key"],
                        "route_name": r["route_name"],
                        "go_back": r["go_back"],
                        "headsign": r["headsign"],
                        "next_stops": r["next_stops"],
                        "city": r["city"],
                        "eta": eta,
                        "approaching_bus": approaching,
                    }
                )
            routes_out.sort(key=lambda x: (x["eta"]["sort_key"], x["route_name"]))

            opposites = []
            for oid in pole["opposite_pole_ids"]:
                op = idx.physical_by_id.get(oid)
                if op:
                    opposites.append(
                        {
                            "pole_id": op["pole_id"],
                            "name": op["name"],
                            "address": op["address"],
                            "compass": op["compass"],
                            "lat": op["lat"],
                            "lon": op["lon"],
                            "route_count": len(op["routes"]),
                        }
                    )

            results.append(
                {
                    "pole_id": pole["pole_id"],
                    "city": pole["city"],
                    "name": pole["name"],
                    "lat": pole["lat"],
                    "lon": pole["lon"],
                    "address": pole["address"],
                    "compass": pole["compass"],
                    "distance_m": round(dist),
                    "walk_min": estimate_walk_minutes(dist),
                    "opposite_poles": opposites,
                    "routes": routes_out,
                }
            )
        return results

    def search_routes(self, query: str, limit: int = 25) -> dict[str, Any]:
        idx = self._get_static()
        q = (query or "").strip()
        if not q:
            return {"routes": [], "stops": []}

        q_lower = q.lower()
        route_hits: list[tuple[int, dict[str, Any]]] = []
        for r in idx.routes.values():
            name = r["name"]
            name_lower = name.lower()
            if name_lower == q_lower:
                score = 0
            elif name_lower.startswith(q_lower):
                score = 1
            elif q_lower in name_lower:
                score = 2
            elif q_lower in r["departure"].lower() or q_lower in r["destination"].lower():
                score = 3
            else:
                continue
            route_hits.append((score, r))

        route_hits.sort(key=lambda x: (x[0], len(x[1]["name"]), x[1]["name"], x[1]["city"]))

        stop_hits: list[dict[str, Any]] = []
        if len(q) >= 2:
            for p in idx.physical_stops:
                if q_lower in p["name"].lower():
                    stop_hits.append(
                        {
                            "pole_id": p["pole_id"],
                            "name": p["name"],
                            "address": p["address"],
                            "compass": p["compass"],
                            "lat": p["lat"],
                            "lon": p["lon"],
                            "route_names": sorted({r["route_name"] for r in p["routes"]})[:8],
                        }
                    )
                    if len(stop_hits) >= 12:
                        break

        return {
            "routes": [r for _, r in route_hits[:limit]],
            "stops": stop_hits,
        }

    def get_route_detail(
        self,
        route_key: str,
        user_lat: Optional[float] = None,
        user_lon: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        idx = self._ensure_ready()
        route = idx.routes.get(route_key)
        if not route:
            return None

        dirs_raw = idx.route_stops.get(route_key, {})
        directions_out: dict[str, Any] = {}

        for gb in ("0", "1"):
            raw_list = dirs_raw.get(gb, [])
            if not raw_list:
                continue
            headsign = (
                route["destination"] if gb == "0" else route["departure"]
            ) or raw_list[-1]["name"]

            # Match live buses on (route_key, gb) to nearest stop within 250m
            live_buses = self._buses_by_route_dir.get((route_key, gb), [])
            buses_by_stop_key: dict[str, list[dict[str, Any]]] = {}
            for bus in live_buses:
                best_sk = None
                best_d = 250.0
                for st in raw_list:
                    d = haversine_m(bus["lat"], bus["lon"], st["lat"], st["lon"])
                    if d < best_d:
                        best_d = d
                        best_sk = st["stop_key"]
                if best_sk:
                    buses_by_stop_key.setdefault(best_sk, []).append(
                        {
                            "bus_id": bus["bus_id"],
                            "low_floor": bus["low_floor"],
                            "crowd": bus.get("crowd"),
                            "lat": bus["lat"],
                            "lon": bus["lon"],
                        }
                    )

            stops_out: list[dict[str, Any]] = []
            nearest_stop: Optional[dict[str, Any]] = None
            nearest_dist = 1e9

            for pos_idx, st in enumerate(raw_list, start=1):
                eta = format_eta(self._eta_by_stop.get(st["stop_key"]))
                dist_m = (
                    round(haversine_m(user_lat, user_lon, st["lat"], st["lon"]))
                    if user_lat is not None and user_lon is not None
                    else None
                )
                walk_min = estimate_walk_minutes(dist_m) if dist_m is not None else None
                item = {
                    "stop_key": st["stop_key"],
                    "stop_no": pos_idx,
                    "pole_id": st.get("pole_id"),
                    "name": st["name"],
                    "seq": st["seq"],
                    "lat": st["lat"],
                    "lon": st["lon"],
                    "address": st["address"],
                    "compass": st["compass"],
                    "next_stops": st["next_stops"],
                    "eta": eta,
                    "buses": buses_by_stop_key.get(st["stop_key"], []),
                    "distance_m": dist_m,
                    "walk_min": walk_min,
                }
                stops_out.append(item)
                if dist_m is not None and dist_m < nearest_dist:
                    nearest_dist = dist_m
                    nearest_stop = item

            # If user is standing on the one-way turnaround loop (e.g. 949 at 台電大樓/古亭
            # boarding toward 深坑) much closer than this direction's first stop, surface it.
            if user_lat is not None and user_lon is not None:
                other_gb = "1" if gb == "0" else "0"
                best_loop_st = None
                best_loop_dist = 800.0
                for lst in dirs_raw.get(other_gb, []):
                    linfo = lst.get("loop_into")
                    if not linfo or linfo.get("next_gb") != gb:
                        continue
                    ld = haversine_m(user_lat, user_lon, lst["lat"], lst["lon"])
                    if ld < best_loop_dist:
                        best_loop_dist = ld
                        best_loop_st = lst
                if best_loop_st is not None and best_loop_dist + 250.0 < nearest_dist:
                    loop_eta = format_eta(self._eta_by_stop.get(best_loop_st["stop_key"]))
                    loop_dist_m = round(best_loop_dist)
                    loop_item = {
                        "stop_key": best_loop_st["stop_key"],
                        "stop_no": 0,
                        "pole_id": best_loop_st.get("pole_id"),
                        "name": f"{best_loop_st['name']}（原車折返往{headsign}）",
                        "seq": best_loop_st["seq"],
                        "lat": best_loop_st["lat"],
                        "lon": best_loop_st["lon"],
                        "address": best_loop_st["address"],
                        "compass": best_loop_st["compass"],
                        "next_stops": best_loop_st["next_stops"],
                        "eta": loop_eta,
                        "buses": [],
                        "distance_m": loop_dist_m,
                        "walk_min": estimate_walk_minutes(loop_dist_m),
                        "via_turnaround": True,
                    }
                    stops_out.insert(0, loop_item)
                    nearest_stop = loop_item
                    nearest_dist = best_loop_dist

            recommended_stop = None
            if nearest_stop is not None:
                eta_sec = nearest_stop["eta"]["seconds"]
                walk_sec = (nearest_stop["walk_min"] or 1) * 60
                if eta_sec is None:
                    catch_status = "unknown"
                    catch_text = "尚無預估進站時間"
                elif eta_sec >= walk_sec + 60:
                    catch_status = "ok"
                    catch_text = f"走路約 {nearest_stop['walk_min']} 分，公車還有 {nearest_stop['eta']['label']} → 來得及"
                elif eta_sec >= walk_sec - 30:
                    catch_status = "hurry"
                    catch_text = f"走路約 {nearest_stop['walk_min']} 分，公車 {nearest_stop['eta']['label']} → 需快步"
                else:
                    catch_status = "missed"
                    catch_text = f"走路約 {nearest_stop['walk_min']} 分，這班僅剩 {nearest_stop['eta']['label']} → 可能趕不上"

                recommended_stop = {
                    **nearest_stop,
                    "catch_status": catch_status,
                    "catch_text": catch_text,
                }

            directions_out[gb] = {
                "go_back": gb,
                "headsign": headsign,
                "label": f"往 {headsign}",
                "stops": stops_out,
                "recommended_stop": recommended_stop,
            }

        # Attach opposite-direction stop for map anti-wrong-side display:
        # prefer same-name stop within 250m, else nearest opposite stop within 150m; otherwise None.
        for gb, d in directions_out.items():
            other_gb = "1" if gb == "0" else "0"
            rec = d.get("recommended_stop")
            other_stops = (directions_out.get(other_gb) or {}).get("stops") or []
            if not rec or not other_stops:
                d["opposite_stop"] = None
                continue
            same_name_best = None
            same_name_dist = 250.0
            near_best = None
            near_dist = 150.0
            for s in other_stops:
                dist = haversine_m(rec["lat"], rec["lon"], s["lat"], s["lon"])
                if s.get("name") == rec.get("name") and dist <= same_name_dist:
                    same_name_dist = dist
                    same_name_best = s
                if dist <= near_dist:
                    near_dist = dist
                    near_best = s
            d["opposite_stop"] = same_name_best or near_best

        return {
            "route": route,
            "directions": directions_out,
            "updated_at": round(self._dynamic_at),
        }

    def suggest_places(
        self, query: str, mrt_stations: list[dict[str, Any]], limit: int = 16
    ) -> list[dict[str, Any]]:
        """Autocomplete MRT stations and bus stop names for origin/destination picking."""
        q = (query or "").strip().lower()
        if not q:
            return []
        idx = self._get_static()

        hits: list[tuple[int, dict[str, Any]]] = []
        seen_mrt: set[str] = set()
        for st in mrt_stations:
            sname = (st.get("name") or "").strip()
            if not sname or sname in seen_mrt:
                continue
            s_lower = sname.lower()
            full_lower = f"捷運{s_lower}站"
            if s_lower == q or full_lower == q:
                score = 0
            elif s_lower.startswith(q) or full_lower.startswith(q):
                score = 1
            elif q in full_lower:
                score = 2
            else:
                continue
            seen_mrt.add(sname)
            codes = "/".join(c["code"] for c in st.get("codes", []))
            hits.append(
                (
                    score,
                    {
                        "type": "mrt",
                        "name": f"捷運{sname}站",
                        "subtitle": f"捷運站・{codes}" if codes else "捷運站",
                        "lat": st["lat"],
                        "lon": st["lon"],
                    },
                )
            )

        stop_groups: dict[str, dict[str, Any]] = {}
        for pole in idx.physical_stops:
            pname = pole["name"]
            p_lower = pname.lower()
            if p_lower == q:
                score = 0
            elif p_lower.startswith(q):
                score = 1
            elif q in p_lower:
                score = 2
            else:
                continue
            grp = stop_groups.get(pole["norm_name"])
            if grp is None:
                stop_groups[pole["norm_name"]] = {
                    "score": score,
                    "name": pname,
                    "city": pole["city"],
                    "lats": [pole["lat"]],
                    "lons": [pole["lon"]],
                    "routes": {r["route_name"] for r in pole["routes"]},
                }
            else:
                grp["score"] = min(grp["score"], score)
                grp["lats"].append(pole["lat"])
                grp["lons"].append(pole["lon"])
                grp["routes"].update(r["route_name"] for r in pole["routes"])

        for grp in stop_groups.values():
            city_zh = "台北" if grp["city"] == "TPE" else "新北"
            sample_routes = "、".join(sorted(grp["routes"])[:4])
            hits.append(
                (
                    grp["score"] + 0,
                    {
                        "type": "stop",
                        "name": grp["name"],
                        "subtitle": f"{city_zh}公車站・{sample_routes}",
                        "lat": sum(grp["lats"]) / len(grp["lats"]),
                        "lon": sum(grp["lons"]) / len(grp["lons"]),
                    },
                )
            )

        hits.sort(key=lambda x: (x[0], 0 if x[1]["type"] == "mrt" else 1, len(x[1]["name"]), x[1]["name"]))
        return [item for _, item in hits[:limit]]

    def plan_direct_buses(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        from_radius_m: float = 500.0,
        to_radius_m: float = 550.0,
    ) -> dict[str, Any]:
        """Find direct bus routes from A to B and group them by exact boarding pole."""
        idx = self._ensure_ready()
        origin_poles = self._query_grid_poles(idx, from_lat, from_lon, from_radius_m)
        dest_poles = self._query_grid_poles(idx, to_lat, to_lon, to_radius_m)

        # Map (route_key, go_back) -> list of candidate alighting stops near destination
        dest_by_route_dir: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for dest_dist, dpole in dest_poles:
            for r in dpole["routes"]:
                dest_by_route_dir.setdefault((r["route_key"], r["go_back"]), []).append(
                    {
                        "stop_key": r["stop_key"],
                        "go_back": r["go_back"],
                        "seq": r["seq"],
                        "pos": r.get("pos", r["seq"]),
                        "cum_min": r.get("cum_min", 0.0),
                        "name": dpole["name"],
                        "address": dpole["address"],
                        "lat": dpole["lat"],
                        "lon": dpole["lon"],
                        "dest_distance_m": round(dest_dist),
                    }
                )

        pole_cards: list[dict[str, Any]] = []
        unique_route_names: set[str] = set()

        for origin_dist, opole in origin_poles:
            walk_min = estimate_walk_minutes(origin_dist)
            walk_sec = walk_min * 60
            matched_by_route: dict[tuple[str, str], dict[str, Any]] = {}

            for r in opole["routes"]:
                r_pos = r.get("pos", r["seq"])
                r_cum = self.get_cum_min(r["route_key"], r["go_back"], r_pos, r.get("cum_min", 0.0))
                same_dir_cands = dest_by_route_dir.get((r["route_key"], r["go_back"])) or []
                forward = [d for d in same_dir_cands if d["pos"] > r_pos]
                via_loop = False
                loop_info = r.get("loop_into")

                if not forward and loop_info:
                    loop_cands = dest_by_route_dir.get((r["route_key"], loop_info["next_gb"])) or []
                    if loop_cands:
                        forward = loop_cands
                        via_loop = True

                if not forward:
                    continue

                best_dest = min(forward, key=lambda d: (d["dest_distance_m"], d["pos"]))
                if via_loop and loop_info:
                    stops_count = loop_info["extra_stops"] + best_dest["pos"]
                    arr_a = idx.route_stops.get(r["route_key"], {}).get(r["go_back"], [])
                    end_cum = self.get_cum_min(r["route_key"], r["go_back"], len(arr_a) - 1, arr_a[-1]["cum_min"]) if arr_a else r_cum
                    extra_dyn = max(0.5, end_cum - r_cum) + float(loop_info.get("bridge_min", 1.2))
                    dest_cum = self.get_cum_min(r["route_key"], loop_info["next_gb"], best_dest["pos"], best_dest["cum_min"])
                    seg_min = extra_dyn + dest_cum
                    effective_headsign = loop_info["headsign"] or r["headsign"]
                    dest_go_back = loop_info["next_gb"]
                else:
                    stops_count = max(1, best_dest["pos"] - r_pos)
                    dest_cum = self.get_cum_min(r["route_key"], r["go_back"], best_dest["pos"], best_dest["cum_min"])
                    seg_min = dest_cum - r_cum
                    effective_headsign = r["headsign"]
                    dest_go_back = r["go_back"]

                est_ride_min = max(2, round(seg_min))
                eta = format_eta(self._eta_by_stop.get(r["stop_key"]))
                eta_sec = eta["seconds"]
                route_meta = idx.routes.get(r["route_key"]) or {}
                est_headway_min = route_meta.get("est_headway_min", 12)

                if eta_sec is None:
                    catch_status = "unknown"
                elif eta_sec >= walk_sec + 60:
                    catch_status = "ok"
                elif eta_sec >= walk_sec - 30:
                    catch_status = "hurry"
                else:
                    catch_status = "missed"

                approaching = (
                    self._find_approaching_bus(idx, r["route_key"], r["go_back"], r["seq"], r_pos)
                    if eta_sec is not None
                    else None
                )

                candidate_item = {
                    "route_key": r["route_key"],
                    "route_name": r["route_name"],
                    "stop_key": r["stop_key"],
                    "go_back": r["go_back"],
                    "dest_go_back": dest_go_back,
                    "dest_stop_key": best_dest["stop_key"],
                    "dest_seq": best_dest["seq"],
                    "dest_pos": best_dest["pos"],
                    "dest_lat": best_dest["lat"],
                    "dest_lon": best_dest["lon"],
                    "via_turnaround": via_loop,
                    "headsign": effective_headsign,
                    "city": r["city"],
                    "next_stops": r["next_stops"],
                    "eta": eta,
                    "est_headway_min": est_headway_min,
                    "catch_status": catch_status,
                    "stops_count": stops_count,
                    "est_ride_min": est_ride_min,
                    "dest_stop_name": best_dest["name"],
                    "dest_distance_m": best_dest["dest_distance_m"],
                    "approaching_bus": approaching,
                }

                dedup_key = (r["route_name"], dest_go_back)
                prev = matched_by_route.get(dedup_key)
                if prev is None or candidate_item["eta"]["sort_key"] < prev["eta"]["sort_key"]:
                    matched_by_route[dedup_key] = candidate_item

            if not matched_by_route:
                continue

            routes_list = sorted(
                matched_by_route.values(),
                key=lambda x: (x["eta"]["sort_key"], x["stops_count"], x["route_name"]),
            )
            for item in routes_list:
                unique_route_names.add(item["route_name"])

            soonest = routes_list[0]
            pole_cards.append(
                {
                    "pole_id": opole["pole_id"],
                    "name": opole["name"],
                    "address": opole["address"],
                    "compass": opole["compass"],
                    "lat": opole["lat"],
                    "lon": opole["lon"],
                    "distance_m": round(origin_dist),
                    "walk_min": walk_min,
                    "direct_count": len(routes_list),
                    "soonest_sort_key": soonest["eta"]["sort_key"],
                    "summary": f"共 {len(routes_list)} 路直達・最快 {soonest['route_name']}（{soonest['eta']['label']}）",
                    "routes": routes_list,
                }
            )

        pole_cards.sort(
            key=lambda p: (
                0 if p["soonest_sort_key"] < 900000 else 1,
                int(p["distance_m"] // 60),
                p["soonest_sort_key"],
                -p["direct_count"],
            )
        )

        return {
            "origin": {"lat": from_lat, "lon": from_lon},
            "destination": {"lat": to_lat, "lon": to_lon},
            "from_radius_m": from_radius_m,
            "to_radius_m": to_radius_m,
            "poles": pole_cards[:12],
            "total_direct_routes": len(unique_route_names),
            "updated_at": round(self._dynamic_at),
        }

    def list_live_buses_on_route(self, route_key: str) -> list[dict[str, Any]]:
        """Return all currently active vehicles (with plate bus_id) on a route across both directions."""
        idx = self._ensure_ready()
        route = idx.routes.get(route_key)
        if not route:
            return []
        dirs = idx.route_stops.get(route_key, {})
        out: list[dict[str, Any]] = []
        for gb in ("0", "1"):
            stops = dirs.get(gb, [])
            headsign = (route["destination"] if gb == "0" else route["departure"]) or (
                stops[-1]["name"] if stops else ""
            )
            for b in self._buses_by_route_dir.get((route_key, gb), []):
                if not b.get("bus_id"):
                    continue
                out.append(
                    {
                        "bus_id": b["bus_id"],
                        "go_back": gb,
                        "headsign": headsign,
                        "nearest_name": b.get("nearest_name") or "",
                        "nearest_pos": b.get("nearest_pos"),
                        "low_floor": b.get("low_floor", False),
                        "crowd": b.get("crowd"),
                        "lat": b["lat"],
                        "lon": b["lon"],
                    }
                )
        return out

    def track_bus_for_alighting(
        self,
        route_key: str,
        bus_id: str,
        dest_go_back: str,
        dest_stop_name: str,
        dest_pos: Optional[int] = None,
        dest_lat: Optional[float] = None,
        dest_lon: Optional[float] = None,
    ) -> dict[str, Any]:
        """Track a specific bus plate (bus_id) toward an alighting stop, even across turnaround loops."""
        idx = self._ensure_ready()
        route = idx.routes.get(route_key)
        dirs = idx.route_stops.get(route_key, {})
        dest_stops = dirs.get(dest_go_back, [])

        target_st: Optional[dict[str, Any]] = None
        if dest_pos is not None and 0 <= dest_pos < len(dest_stops):
            target_st = dest_stops[dest_pos]
        if target_st is None and dest_stop_name:
            norm_target = _norm_name(dest_stop_name)
            for st in dest_stops:
                if _norm_name(st["name"]) == norm_target:
                    target_st = st
                    break
        if target_st is not None:
            dest_pos = target_st["pos"]
            dest_lat = target_st["lat"]
            dest_lon = target_st["lon"]
            dest_stop_name = target_st["name"]

        bus_norm = (bus_id or "").strip().upper()
        matched_bus: Optional[dict[str, Any]] = None
        matched_gb: Optional[str] = None
        for gb in (dest_go_back, "1" if dest_go_back == "0" else "0"):
            for b in self._buses_by_route_dir.get((route_key, gb), []):
                if (b.get("bus_id") or "").strip().upper() == bus_norm:
                    matched_bus = b
                    matched_gb = gb
                    break
            if matched_bus:
                break

        if not matched_bus or matched_gb is None:
            return {
                "found": False,
                "route_name": (route or {}).get("name", route_key),
                "bus_id": bus_id,
                "dest_stop_name": dest_stop_name,
            }

        dist_m = (
            round(haversine_m(matched_bus["lat"], matched_bus["lon"], dest_lat, dest_lon))
            if dest_lat is not None and dest_lon is not None
            else None
        )
        stops_remaining: Optional[int] = None
        cur_pos = matched_bus.get("nearest_pos")
        if dest_pos is not None and cur_pos is not None:
            if matched_gb == dest_go_back:
                stops_remaining = dest_pos - cur_pos
            else:
                # Still finishing previous direction before turnaround loop into dest_go_back
                prev_stops = dirs.get(matched_gb, [])
                if prev_stops:
                    stops_remaining = max(0, len(prev_stops) - 1 - cur_pos) + 1 + dest_pos

        return {
            "found": True,
            "route_name": (route or {}).get("name", route_key),
            "bus_id": matched_bus["bus_id"],
            "current_go_back": matched_gb,
            "current_stop_name": matched_bus.get("nearest_name") or "",
            "dest_stop_name": dest_stop_name,
            "stops_remaining": stops_remaining,
            "distance_m": dist_m,
            "lat": matched_bus["lat"],
            "lon": matched_bus["lon"],
            "data_age_s": _data_age_seconds(matched_bus.get("data_time")),
            "crowd": matched_bus.get("crowd"),
            "updated_at": round(self._dynamic_at),
        }

    def plan_bus_transfers(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        exclude_route_names: Optional[set[str]] = None,
        scheduled: bool = False,
    ) -> list[dict[str, Any]]:
        """Discover true Bus->Bus transfer stops (e.g. 風動石, 博嘉國小, 捷運木柵站) across the stop graph."""
        idx = self._ensure_ready()
        excl = exclude_route_names or set()
        origin_to_dest = haversine_m(from_lat, from_lon, to_lat, to_lon)
        if origin_to_dest < 1200.0:
            return []

        origin_poles = self._query_grid_poles(idx, from_lat, from_lon, 560.0)
        dest_poles = self._query_grid_poles(idx, to_lat, to_lon, 560.0)
        if not origin_poles or not dest_poles:
            return []

        # 1. Find every (route_key, go_back) reaching destination poles
        dest_best: dict[tuple[str, str], dict[str, Any]] = {}
        for dest_dist, dpole in dest_poles:
            for r in dpole["routes"]:
                key = (r["route_key"], r["go_back"])
                cand = {
                    "stop_key": r["stop_key"],
                    "seq": r["seq"],
                    "pos": r.get("pos", r["seq"]),
                    "cum_min": r.get("cum_min", 0.0),
                    "name": dpole["name"],
                    "lat": dpole["lat"],
                    "lon": dpole["lon"],
                    "dest_distance_m": round(dest_dist),
                }
                prev = dest_best.get(key)
                if prev is None or (cand["dest_distance_m"], cand["pos"]) < (prev["dest_distance_m"], prev["pos"]):
                    dest_best[key] = cand

        # 2. Index upstream boarding stops of all destination-bound routes by pole_id
        #    (including one-way turnaround loop stops on the opposite direction!)
        leg2_by_pole: dict[str, list[dict[str, Any]]] = {}
        for (rk, gb), d_info in dest_best.items():
            arr = idx.route_stops.get(rk, {}).get(gb, [])
            if not arr:
                continue
            rmeta = idx.routes.get(rk) or {}
            hw_min = rmeta.get("est_headway_min", 12)
            dest_cum_dyn = self.get_cum_min(rk, gb, d_info["pos"], d_info["cum_min"])

            def _add_leg2_stop(
                st: dict[str, Any],
                stops_cnt: int,
                ride_min_val: float,
                via_loop_flag: bool,
                eff_headsign: str,
                board_gb: str,
            ) -> None:
                pid = st.get("pole_id")
                if not pid:
                    return
                d_to_dest = haversine_m(st["lat"], st["lon"], to_lat, to_lon)
                if d_to_dest < 550.0 or d_to_dest >= origin_to_dest * 0.88:
                    return
                if haversine_m(from_lat, from_lon, st["lat"], st["lon"]) < 700.0:
                    return
                eta = format_eta(self._eta_by_stop.get(st["stop_key"]))
                if not scheduled and eta["status"] in ("not_operating", "last_passed", "no_stop"):
                    return
                leg2_by_pole.setdefault(pid, []).append(
                    {
                        "route_key": rk,
                        "route_name": st["route_name"],
                        "stop_key": st["stop_key"],
                        "go_back": board_gb,
                        "dest_go_back": gb,
                        "dest_stop_key": d_info["stop_key"],
                        "dest_seq": d_info["seq"],
                        "dest_pos": d_info["pos"],
                        "dest_lat": d_info["lat"],
                        "dest_lon": d_info["lon"],
                        "via_turnaround": via_loop_flag,
                        "headsign": eff_headsign,
                        "city": st["city"],
                        "next_stops": st["next_stops"],
                        "eta": eta,
                        "est_headway_min": hw_min,
                        "catch_status": "ok",
                        "stops_count": max(1, stops_cnt),
                        "est_ride_min": max(2, round(ride_min_val)),
                        "dest_stop_name": d_info["name"],
                        "dest_distance_m": d_info["dest_distance_m"],
                        "approaching_bus": (
                            self._find_approaching_bus(idx, rk, board_gb, st["seq"], st["pos"])
                            if eta["seconds"] is not None
                            else None
                        ),
                    }
                )

            for st in arr:
                if st["pos"] >= d_info["pos"]:
                    break
                st_cum_dyn = self.get_cum_min(rk, gb, st["pos"], st["cum_min"])
                _add_leg2_stop(st, d_info["pos"] - st["pos"], dest_cum_dyn - st_cum_dyn, False, st["headsign"], gb)

            other_gb = "1" if gb == "0" else "0"
            other_arr = idx.route_stops.get(rk, {}).get(other_gb, [])
            if other_arr:
                other_end_cum = self.get_cum_min(rk, other_gb, len(other_arr) - 1, other_arr[-1]["cum_min"])
                for lst in other_arr:
                    linfo = lst.get("loop_into")
                    if not linfo or linfo.get("next_gb") != gb:
                        continue
                    lst_cum = self.get_cum_min(rk, other_gb, lst["pos"], lst["cum_min"])
                    extra_dyn = max(0.5, other_end_cum - lst_cum) + float(linfo.get("bridge_min", 1.2))
                    _add_leg2_stop(
                        lst,
                        linfo["extra_stops"] + d_info["pos"],
                        extra_dyn + dest_cum_dyn,
                        True,
                        linfo.get("headsign") or lst["headsign"],
                        other_gb,
                    )

        if not leg2_by_pole:
            return []

        # Helper to collect all leg2 routes sharing the same side of a transfer stop
        # (merges adjacent TPE + NTPC poles within 35m of the same stop name & direction).
        _fam_re = re.compile(r"^[^\d]{0,3}\d+")

        def _route_fam(rname: str) -> str:
            m = _fam_re.match(rname or "")
            return m.group(0) if m else (rname or "")

        leg2_merged_cache: dict[str, list[dict[str, Any]]] = {}

        def _collect_leg2_at_pole(center_pid: str) -> list[dict[str, Any]]:
            cached = leg2_merged_cache.get(center_pid)
            if cached is not None:
                return cached
            cpole = idx.physical_by_id.get(center_pid)
            merged: list[dict[str, Any]] = list(leg2_by_pole.get(center_pid) or [])
            if cpole is not None:
                cx, cy = _grid_cell(cpole["lat"], cpole["lon"])
                b0 = cpole.get("bearing")
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for p_idx in idx.grid.get((cx + dx, cy + dy), ()):
                            other = idx.physical_stops[p_idx]
                            opid = other["pole_id"]
                            if opid == center_pid or opid not in leg2_by_pole:
                                continue
                            if other["norm_name"] != cpole["norm_name"]:
                                continue
                            if haversine_m(cpole["lat"], cpole["lon"], other["lat"], other["lon"]) > 35.0:
                                continue
                            b1 = other.get("bearing")
                            if b0 is not None and b1 is not None and angular_diff(b0, b1) > 115.0:
                                continue
                            merged.extend(leg2_by_pole[opid])
            leg2_merged_cache[center_pid] = merged
            return merged

        # Helper to find matching leg2 pole at (same pole_id -> 0m, or within 145m)
        def _match_leg2_pole(st_obj: dict[str, Any]) -> Optional[tuple[str, int]]:
            pid = st_obj.get("pole_id")
            if pid and pid in leg2_by_pole:
                return pid, 0
            cx, cy = _grid_cell(st_obj["lat"], st_obj["lon"])
            best_pid: Optional[str] = None
            best_d = 145.0
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for p_idx in idx.grid.get((cx + dx, cy + dy), ()):
                        cand_pole = idx.physical_stops[p_idx]
                        cpid = cand_pole["pole_id"]
                        if cpid not in leg2_by_pole:
                            continue
                        d = haversine_m(st_obj["lat"], st_obj["lon"], cand_pole["lat"], cand_pole["lon"])
                        if d < best_d:
                            best_d = d
                            best_pid = cpid
            return (best_pid, round(best_d)) if best_pid else None

        # 3. Trace downstream stops of origin routes (including turnaround loops like 綠1/棕21/棕7 at 市政府)
        # Group by transfer hub pole_id -> { origin_pole_id, leg1_routes_by_name, xfer_walk_m }
        hub_groups: dict[tuple[str, str], dict[str, Any]] = {}

        for origin_dist, opole in origin_poles[:8]:
            for r1 in opole["routes"]:
                if r1["route_name"] in excl:
                    continue
                eta1 = format_eta(self._eta_by_stop.get(r1["stop_key"]))
                if not scheduled and eta1["status"] in ("not_operating", "last_passed", "no_stop"):
                    continue
                rk1, gb1 = r1["route_key"], r1["go_back"]
                arr1 = idx.route_stops.get(rk1, {}).get(gb1, [])
                if not arr1:
                    continue
                r1_pos = r1.get("pos", 0)
                r1_cum = self.get_cum_min(rk1, gb1, r1_pos, r1.get("cum_min", 0.0))
                rmeta1 = idx.routes.get(rk1) or {}
                hw1 = rmeta1.get("est_headway_min", 12)

                # Build downstream sequence (same dir + optional turnaround loop continuation)
                downstream: list[tuple[dict[str, Any], int, float, bool, str]] = []
                for s_down in arr1[r1_pos + 1 :]:
                    sd_cum = self.get_cum_min(rk1, gb1, s_down["pos"], s_down["cum_min"])
                    downstream.append(
                        (s_down, s_down["pos"] - r1_pos, max(1.0, sd_cum - r1_cum), False, r1["headsign"])
                    )
                loop_info = r1.get("loop_into")
                if loop_info:
                    arr_next = idx.route_stops.get(rk1, {}).get(loop_info["next_gb"], [])
                    end1_cum = self.get_cum_min(rk1, gb1, len(arr1) - 1, arr1[-1]["cum_min"])
                    extra_dyn = max(0.5, end1_cum - r1_cum) + float(loop_info.get("bridge_min", 1.2))
                    for s_down in arr_next:
                        sd_cum = self.get_cum_min(rk1, loop_info["next_gb"], s_down["pos"], s_down["cum_min"])
                        downstream.append(
                            (
                                s_down,
                                loop_info["extra_stops"] + s_down["pos"],
                                extra_dyn + sd_cum,
                                True,
                                loop_info["headsign"] or r1["headsign"],
                            )
                        )

                # Pick the best transfer point along r1, plus optionally the best major multi-family hub
                # (e.g. 風動石 with 819/660/666/679/795) so trunk lines aren't locked into a small early stop.
                best_hit: Optional[tuple[float, str, int, dict[str, Any], int, float, bool, str]] = None
                best_major: Optional[tuple[float, str, int, dict[str, Any], int, float, bool, str]] = None
                for s_down, stps1, min1, is_loop, hsign1 in downstream:
                    matched = _match_leg2_pole(s_down)
                    if not matched:
                        continue
                    xpid, xwalk_m = matched
                    leg2_cands = _collect_leg2_at_pole(xpid)
                    # Avoid transferring onto the same route
                    if not leg2_cands or all(c["route_name"] == r1["route_name"] for c in leg2_cands):
                        continue
                    min_leg2_ride = min(c["est_ride_min"] for c in leg2_cands)
                    fam_count = len({_route_fam(c["route_name"]) for c in leg2_cands})
                    est_wait2 = max(2.0, 10.0 / max(1, fam_count))
                    score = min1 + (xwalk_m / 65.0) + est_wait2 + min_leg2_ride
                    entry = (score, xpid, xwalk_m, s_down, stps1, min1, is_loop, hsign1)
                    if best_hit is None or score < best_hit[0]:
                        best_hit = entry
                    if fam_count >= 4 and (best_major is None or score < best_major[0]):
                        best_major = entry

                picked_hits = []
                if best_hit is not None:
                    picked_hits.append(best_hit)
                if best_major is not None and (
                    best_hit is None
                    or idx.physical_by_id[best_major[1]]["norm_name"] != idx.physical_by_id[best_hit[1]]["norm_name"]
                ):
                    picked_hits.append(best_major)

                for _, xpid, xwalk_m, s_down, stps1, min1, is_loop, hsign1 in picked_hits:
                    gkey = (opole["pole_id"], xpid)
                    grp = hub_groups.setdefault(
                        gkey,
                        {
                            "origin_pole": opole,
                            "origin_dist": round(origin_dist),
                            "origin_walk_min": estimate_walk_minutes(origin_dist),
                            "xfer_pole": idx.physical_by_id[xpid],
                            "xfer_walk_m": xwalk_m,
                            "leg1_by_name": {},
                        },
                    )
                    grp["xfer_walk_m"] = min(grp["xfer_walk_m"], xwalk_m)
                    cand1 = {
                        "route_key": rk1,
                        "route_name": r1["route_name"],
                        "stop_key": r1["stop_key"],
                        "go_back": gb1,
                        "dest_go_back": s_down["go_back"],
                        "dest_stop_key": s_down["stop_key"],
                        "dest_seq": s_down["seq"],
                        "dest_pos": s_down["pos"],
                        "dest_lat": s_down["lat"],
                        "dest_lon": s_down["lon"],
                        "via_turnaround": is_loop,
                        "headsign": hsign1,
                        "city": r1["city"],
                        "next_stops": r1["next_stops"],
                        "eta": eta1,
                        "est_headway_min": hw1,
                        "catch_status": "ok",
                        "stops_count": max(1, stps1),
                        "est_ride_min": max(2, round(min1)),
                        "dest_stop_name": s_down["name"],
                        "dest_distance_m": xwalk_m,
                        "approaching_bus": (
                            self._find_approaching_bus(idx, rk1, gb1, r1["seq"], r1_pos)
                            if eta1["seconds"] is not None
                            else None
                        ),
                    }
                    prev1 = grp["leg1_by_name"].get(r1["route_name"])
                    if prev1 is None or cand1["eta"]["sort_key"] < prev1["eta"]["sort_key"]:
                        grp["leg1_by_name"][r1["route_name"]] = cand1

        if not hub_groups:
            return []

        # Deduplicate leg2 routes per xfer_pole by route_name (keep soonest ETA)
        out_transfers: list[dict[str, Any]] = []
        for (opid, xpid), grp in hub_groups.items():
            leg2_dedup: dict[str, dict[str, Any]] = {}
            for c2 in _collect_leg2_at_pole(xpid):
                p2 = leg2_dedup.get(c2["route_name"])
                if p2 is None or c2["eta"]["sort_key"] < p2["eta"]["sort_key"]:
                    leg2_dedup[c2["route_name"]] = c2
            leg1_list = sorted(grp["leg1_by_name"].values(), key=lambda x: (x["eta"]["sort_key"], x["est_ride_min"]))
            leg2_list = sorted(leg2_dedup.values(), key=lambda x: (x["eta"]["sort_key"], x["est_ride_min"]))
            if not leg1_list or not leg2_list:
                continue
            out_transfers.append(
                {
                    "origin_pole": grp["origin_pole"],
                    "origin_dist": grp["origin_dist"],
                    "origin_walk_min": grp["origin_walk_min"],
                    "xfer_pole": grp["xfer_pole"],
                    "xfer_walk_m": grp["xfer_walk_m"],
                    "leg1_routes": leg1_list,
                    "leg2_routes": leg2_list,
                }
            )

        return out_transfers

    def reachable_pole_rides(self, to_lat: float, to_lon: float, to_radius_m: float = 600.0) -> dict[str, float]:
        """{pole_id: minutes riding to the destination} for every pole upstream of a route
        that stops near the destination. Used to discover MRT stations worth transferring at
        (any station with such a pole nearby), instead of guessing hubs by distance."""
        idx = self._get_static()
        dest_best: dict[tuple[str, str], tuple[float, int, float]] = {}
        for dist, dpole in self._query_grid_poles(idx, to_lat, to_lon, to_radius_m):
            for r in dpole["routes"]:
                key = (r["route_key"], r["go_back"])
                cand = (dist, r.get("pos", r["seq"]), r.get("cum_min", 0.0))
                if key not in dest_best or cand[0] < dest_best[key][0]:
                    dest_best[key] = cand

        reach: dict[str, float] = {}
        for (rk, gb), (_dist, dest_pos, dest_cum_static) in dest_best.items():
            dest_cum = self.get_cum_min(rk, gb, dest_pos, dest_cum_static)
            for st in idx.route_stops.get(rk, {}).get(gb, []):
                if st.get("pos", st["seq"]) >= dest_pos:
                    break
                pid = st.get("pole_id")
                if not pid:
                    continue
                st_cum = self.get_cum_min(rk, gb, st.get("pos", st["seq"]), st.get("cum_min", 0.0))
                ride = max(2.0, dest_cum - st_cum)
                if ride < reach.get(pid, 1e9):
                    reach[pid] = ride
            # Also include opposite-direction one-way turnaround loop stops (e.g. 949 at 古亭/台電大樓)
            other_gb = "1" if gb == "0" else "0"
            other_arr = idx.route_stops.get(rk, {}).get(other_gb, [])
            if other_arr:
                other_end_cum = self.get_cum_min(rk, other_gb, len(other_arr) - 1, other_arr[-1].get("cum_min", 0.0))
                for lst in other_arr:
                    linfo = lst.get("loop_into")
                    if not linfo or linfo.get("next_gb") != gb:
                        continue
                    pid = lst.get("pole_id")
                    if not pid:
                        continue
                    lst_cum = self.get_cum_min(rk, other_gb, lst.get("pos", lst["seq"]), lst.get("cum_min", 0.0))
                    ride = max(2.0, max(0.5, other_end_cum - lst_cum) + float(linfo.get("bridge_min", 1.2)) + dest_cum)
                    if ride < reach.get(pid, 1e9):
                        reach[pid] = ride
        return reach

    def pole_ids_near(self, lat: float, lon: float, radius_m: float) -> list[tuple[float, str]]:
        idx = self._get_static()
        return [(dist, pole["pole_id"]) for dist, pole in self._query_grid_poles(idx, lat, lon, radius_m)]

    def get_stop_arrival(
        self, route_key: str, go_back: str, stop_key: str = "", stop_name: str = ""
    ) -> Optional[dict[str, Any]]:
        """Live ETA & approaching vehicle info for one specific route stop (for stop boarding alerts)."""
        idx = self._ensure_ready()
        gb = str(go_back or "0")
        stops = idx.route_stops.get(route_key, {}).get(gb, [])
        if not stops:
            return None
        target = None
        if stop_key:
            for st in stops:
                if st.get("stop_key") == stop_key:
                    target = st
                    break
        if target is None and stop_name:
            norm = stop_name.strip()
            for st in stops:
                if (st.get("name") or "").strip() == norm:
                    target = st
                    break
        if target is None:
            return None

        sk = target["stop_key"]
        raw_eta = self._eta_by_stop.get(sk)
        eta = format_eta(raw_eta)
        approaching = self._find_approaching_bus(idx, route_key, gb, target["seq"], target.get("pos"))
        route_meta = idx.routes.get(route_key) or {}
        return {
            "route_key": route_key,
            "route_name": route_meta.get("name") or route_key,
            "go_back": gb,
            "stop_key": sk,
            "stop_name": target.get("name") or stop_name,
            "stop_pos": target.get("pos", target.get("seq")),
            "lat": target.get("lat"),
            "lon": target.get("lon"),
            "eta": eta,
            "approaching_bus": approaching,
        }


bus_service = BusService()
