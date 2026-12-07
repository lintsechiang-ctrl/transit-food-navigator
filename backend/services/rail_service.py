"""Taiwan High Speed Rail (THSR) and Taiwan Railways (TRA) timetable, transfer, fare & liveboard service.

Architecture to minimize TDX quota usage (free key: 5 req/min):
- TRA timetables: fetched once per day from official TRA ODS open data (keyless, 0 TDX calls)
  and computed locally, including 1-transfer itineraries (e.g. 台北 → 瑞芳 → 平溪).
- THSR timetables: fetched once per day via TDX DailyTimetable/TrainDate/{date} (1 TDX call/day)
  and computed locally for both OD queries and station liveboards.
- Fares (THSR & TRA): cached on disk for 7 days; never block timetable results if rate-limited.
- TRA live delays: shared 90s cache with stale fallback.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests

from backend.config import DATA_DIR, cache_store
from backend.geo import estimate_walk_minutes, haversine_m
from backend.http_client import pooled_get
from backend.services.tdx_service import TdxRateLimitError, tdx_service

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8))

THSR_DAILY_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/DailyTimetable/TrainDate/{date}"
THSR_OD_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/DailyTimetable/OD/{origin}/to/{dest}/{date}"
THSR_STATION_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/DailyTimetable/Station/{station}/{date}"
THSR_ALL_FARES_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/ODFare"
THSR_OD_FARE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/ODFare/{origin}/to/{dest}"

# Major TRA transfer hubs preferred on equal/near-equal total travel time (e.g. 瑞芳 over 三貂嶺 for 平溪線)
TRA_TRANSFER_HUBS: set[str] = {
    "7360",  # 瑞芳（平溪／深澳線）
    "0920",  # 八堵（宜蘭線／基隆）
    "1210",  # 新竹（內灣／六家線）
    "3430",  # 二水（集集線）
    "4220",  # 臺南／沙崙線（中洲 4270）
    "4270",  # 中洲（沙崙線）
    "4340",  # 新左營
    "3360",  # 彰化
    "1250",  # 竹南
    "1000",  # 臺北
    "1020",  # 板橋
    "3300",  # 臺中
    "4400",  # 高雄
}

TRA_ODS_BASE = "https://ods.railway.gov.tw"
TRA_ODS_LIST_URL = "https://ods.railway.gov.tw/tra-ods-web/ods/download/dataResource/railway_schedule/JSON/list"
TRA_OD_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/DailyTrainTimetable/OD/{origin}/to/{dest}/{date}"
TRA_OD_FARE_URL = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/ODFare/{origin}/to/{dest}"
TRA_LIVEBOARD_URL = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/StationLiveBoard/Station/{station}"

LIVEBOARD_TTL_SEC = 90
LIVEBOARD_STALE_MAX_SEC = 600
DAILY_SCHEDULE_TTL_SEC = 24 * 3600
ODS_LIST_TTL_SEC = 6 * 3600
TIMETABLE_TTL_SEC = 1800
FARE_TTL_SEC = 7 * 86400

TRA_CAR_CLASS_MAP: dict[str, str] = {
    "1101": "太魯閣",
    "1102": "太魯閣",
    "1106": "觀光列車",
    "1107": "普悠瑪",
    "110G": "新自強(3000)",
    "110H": "新自強(3000)",
    "110K": "新自強(3000)",
    "110M": "新自強(3000)",
    "1130": "區間車",
    "1131": "區間車",
    "1132": "區間快",
}


def _car_class_to_label(code: str) -> str:
    c = str(code or "").strip().upper()
    if c in TRA_CAR_CLASS_MAP:
        return TRA_CAR_CLASS_MAP[c]
    if c.startswith("110"):
        return "自強號"
    if c.startswith("111"):
        return "莒光號"
    if c.startswith("112"):
        return "復興號"
    if c.startswith("113"):
        return "區間車"
    if c.startswith("114") or c.startswith("115"):
        return "普快／觀光"
    return "台鐵列車"


def _clean_tra_type(raw: str) -> str:
    """Shorten verbose TDX TRA train type names like '自強(3000)(EMU3000 型電車)'."""
    s = (raw or "").strip()
    if "3000" in s:
        return "新自強(3000)"
    if "普悠瑪" in s:
        return "普悠瑪"
    if "太魯閣" in s:
        return "太魯閣"
    if "自強" in s:
        return "自強號"
    if "莒光" in s:
        return "莒光號"
    if "區間快" in s:
        return "區間快"
    if "區間" in s:
        return "區間車"
    return re.sub(r"\([^)]*\)", "", s).strip() or "台鐵列車"


def _hhmm_to_min(hhmm: str) -> Optional[int]:
    m = re.match(r"^(\d{1,2}):(\d{2})", str(hhmm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _duration_min(dep: str, arr: str) -> Optional[int]:
    d = _hhmm_to_min(dep)
    a = _hhmm_to_min(arr)
    if d is None or a is None:
        return None
    diff = a - d
    if diff < 0:
        diff += 1440
    return diff


# Station rows that are not for ordinary passengers (round-island tour code, depots)
NON_PASSENGER_MARKERS = ("環島", "基地")


class RailService:
    """Provides THSR (12 stations) & TRA (245 stations) discovery, OD timetables, fares, and liveboards."""

    def __init__(self) -> None:
        path = DATA_DIR / "rail_stations.json"
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = {"THSR": [], "TRA": []}
        self._by_mode: dict[str, list[dict[str, Any]]] = {
            "THSR": raw.get("THSR") or [],
            "TRA": raw.get("TRA") or [],
        }
        self._index: dict[tuple[str, str], dict[str, Any]] = {}
        for mode, stations in self._by_mode.items():
            for st in stations:
                self._index[(mode, str(st["id"]))] = st
        self._mem_lock = threading.Lock()
        self._mem_cache: dict[str, tuple[float, float, Any]] = {}
        self._daily_locks: dict[str, threading.Lock] = {}

    def _get_daily_lock(self, key: str) -> threading.Lock:
        with self._mem_lock:
            return self._daily_locks.setdefault(key, threading.Lock())

    def _tdx_get(
        self,
        url: str,
        cache_key: str,
        ttl: int,
        use_disk_cache: bool = False,
        *,
        priority: int = 1,
        max_wait: float = 10.0,
    ) -> Any:
        now = time.time()
        with self._mem_lock:
            hit = self._mem_cache.get(cache_key)
            if hit and now < hit[1]:
                return hit[2]
        if use_disk_cache:
            disk = cache_store.get(cache_key)
            if disk is not None:
                with self._mem_lock:
                    self._mem_cache[cache_key] = (now, now + min(ttl, 3600), disk)
                return disk

        if not tdx_service.is_configured:
            raise RuntimeError("尚未設定 TDX 憑證，無法查詢高鐵／台鐵即時時刻表")

        data = tdx_service.request_json(url, timeout=15, priority=priority, max_wait=max_wait)
        with self._mem_lock:
            if len(self._mem_cache) > 250:
                self._mem_cache.clear()
            self._mem_cache[cache_key] = (now, now + ttl, data)
        if use_disk_cache:
            try:
                cache_store.set(cache_key, data, ttl)
            except Exception:
                pass
        return data

    def _get_tra_ods_date_urls(self) -> dict[str, str]:
        """Fetch and cache the TRA official ODS JSON schedule index (keyless, 0 TDX calls)."""
        ck = "tra_ods_index:v1"
        now = time.time()
        with self._mem_lock:
            hit = self._mem_cache.get(ck)
            if hit and now < hit[1]:
                return hit[2]
        disk = cache_store.get(ck)
        if isinstance(disk, dict) and disk:
            with self._mem_lock:
                self._mem_cache[ck] = (now, now + 1800, disk)
            return disk

        resp = pooled_get(requests, TRA_ODS_LIST_URL, timeout=12)
        resp.raise_for_status()
        mapping: dict[str, str] = {}
        for href, ymd in re.findall(r'href="(/tra-ods-web/ods/download/dataResource/[^"]+)"[^>]*>(\d{8})\.json<', resp.text):
            iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
            mapping[iso] = f"{TRA_ODS_BASE}{href}"
        if mapping:
            with self._mem_lock:
                self._mem_cache[ck] = (now, now + ODS_LIST_TTL_SEC, mapping)
            try:
                cache_store.set(ck, mapping, ODS_LIST_TTL_SEC)
            except Exception:
                pass
        return mapping

    def _get_tra_daily_schedule(self, target_date: str) -> Optional[list[dict[str, Any]]]:
        """Download & cache compact full-day TRA timetable from official ODS (keyless, 0 TDX calls)."""
        ck = f"tra_ods_daily:v1:{target_date}"
        now = time.time()
        with self._mem_lock:
            hit = self._mem_cache.get(ck)
            if hit and now < hit[1]:
                return hit[2]
        disk = cache_store.get(ck)
        if isinstance(disk, list) and disk:
            with self._mem_lock:
                self._mem_cache[ck] = (now, now + 3600, disk)
            return disk

        lock = self._get_daily_lock(ck)
        with lock:
            now = time.time()
            with self._mem_lock:
                hit = self._mem_cache.get(ck)
                if hit and now < hit[1]:
                    return hit[2]
            disk = cache_store.get(ck)
            if isinstance(disk, list) and disk:
                with self._mem_lock:
                    self._mem_cache[ck] = (now, now + 3600, disk)
                return disk

            try:
                url_map = self._get_tra_ods_date_urls()
                dl_url = url_map.get(target_date)
                if not dl_url:
                    return None
                resp = pooled_get(requests, dl_url, timeout=20)
                resp.raise_for_status()
                raw = resp.json()
                infos = raw.get("TrainInfos") or []
                compact: list[dict[str, Any]] = []
                for info in infos:
                    tno = str(info.get("Train") or "").strip()
                    ttype = _car_class_to_label(info.get("CarClass") or "")
                    tinfos = info.get("TimeInfos") or []
                    if not tno or len(tinfos) < 2:
                        continue
                    stops = []
                    for st in tinfos:
                        sid = str(st.get("Station") or "").strip()
                        arr = str(st.get("ARRTime") or "")[:5]
                        dep = str(st.get("DEPTime") or "")[:5]
                        if sid and (arr or dep):
                            stops.append([sid, arr or dep, dep or arr])
                    if len(stops) >= 2:
                        compact.append({"no": tno, "type": ttype, "stops": stops})
                if compact:
                    with self._mem_lock:
                        self._mem_cache[ck] = (now, now + DAILY_SCHEDULE_TTL_SEC, compact)
                    try:
                        cache_store.set(ck, compact, DAILY_SCHEDULE_TTL_SEC)
                    except Exception:
                        pass
                    return compact
            except Exception as exc:
                logger.warning("TRA ODS daily schedule fetch failed for %s: %s", target_date, exc)
            return None

    def _get_thsr_daily_schedule(self, target_date: str) -> Optional[list[dict[str, Any]]]:
        """Fetch full-day THSR timetable once per day via TDX (1 call/day) and compute all OD/station queries locally."""
        ck = f"thsr_daily:v1:{target_date}"
        now = time.time()
        with self._mem_lock:
            hit = self._mem_cache.get(ck)
            if hit and now < hit[1]:
                return hit[2]
        disk = cache_store.get(ck)
        if isinstance(disk, list) and disk:
            with self._mem_lock:
                self._mem_cache[ck] = (now, now + 3600, disk)
            return disk

        if not tdx_service.is_configured:
            return None

        lock = self._get_daily_lock(ck)
        with lock:
            now = time.time()
            with self._mem_lock:
                hit = self._mem_cache.get(ck)
                if hit and now < hit[1]:
                    return hit[2]
            disk = cache_store.get(ck)
            if isinstance(disk, list) and disk:
                with self._mem_lock:
                    self._mem_cache[ck] = (now, now + 3600, disk)
                return disk

            raw = tdx_service.request_json(
                THSR_DAILY_TIMETABLE_URL.format(date=target_date),
                timeout=15,
                priority=0,
                max_wait=12.0,
            )
            compact: list[dict[str, Any]] = []
            for row in raw or []:
                info = row.get("DailyTrainInfo") or {}
                tno = str(info.get("TrainNo") or "").strip()
                direction = int(info.get("Direction") or 0)
                end_name = (info.get("EndingStationName") or {}).get("Zh_tw", "").strip()
                st_list = row.get("StopTimes") or []
                stops = []
                for st in st_list:
                    sid = str(st.get("StationID") or "").strip()
                    arr = str(st.get("ArrivalTime") or "")[:5]
                    dep = str(st.get("DepartureTime") or "")[:5]
                    if sid and (arr or dep):
                        stops.append([sid, arr or dep, dep or arr])
                if tno and len(stops) >= 2:
                    compact.append({"no": tno, "dir": direction, "end": end_name, "stops": stops})
            if compact:
                with self._mem_lock:
                    self._mem_cache[ck] = (now, now + DAILY_SCHEDULE_TTL_SEC, compact)
                try:
                    cache_store.set(ck, compact, DAILY_SCHEDULE_TTL_SEC)
                except Exception:
                    pass
                return compact
            return None

    def _find_tra_transfers(
        self,
        daily_trains: list[dict[str, Any]],
        origin_id: str,
        dest_id: str,
        target_date: str,
        today: str,
        now_min: int,
        *,
        show_all: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        """Compute best 1-transfer TRA itineraries locally (e.g. 台北 → 瑞芳 → 平溪)."""
        leg1_by_mid: dict[str, list[tuple[dict[str, Any], str, str, int, int]]] = {}
        leg2_by_mid: dict[str, list[tuple[dict[str, Any], str, str, int, int]]] = {}

        for tr in daily_trains:
            stops = tr["stops"]
            o_idx = -1
            d_idx = -1
            for i, s in enumerate(stops):
                if s[0] == origin_id:
                    o_idx = i
                if s[0] == dest_id:
                    d_idx = i
            if o_idx >= 0 and o_idx < len(stops) - 1:
                dep1 = stops[o_idx][2]
                dep1_m = _hhmm_to_min(dep1)
                if dep1_m is not None:
                    for s in stops[o_idx + 1 :]:
                        mid = s[0]
                        if mid == origin_id or mid == dest_id:
                            continue
                        arr_m = _hhmm_to_min(s[1])
                        if arr_m is not None:
                            leg1_by_mid.setdefault(mid, []).append((tr, dep1, s[1], dep1_m, arr_m))
            if d_idx > 0:
                arr2 = stops[d_idx][1]
                arr2_m = _hhmm_to_min(arr2)
                if arr2_m is not None:
                    for s in stops[:d_idx]:
                        mid = s[0]
                        if mid == origin_id or mid == dest_id:
                            continue
                        dep_m = _hhmm_to_min(s[2])
                        if dep_m is not None:
                            leg2_by_mid.setdefault(mid, []).append((tr, s[2], arr2, dep_m, arr2_m))

        common_mids = set(leg1_by_mid.keys()) & set(leg2_by_mid.keys())
        if not common_mids:
            return [], 0

        # For each leg1 train, keep the fastest arrival combination across all transfer stations
        best_by_leg1: dict[tuple[str, str], dict[str, Any]] = {}
        for mid in common_mids:
            mid_st = self._index.get(("TRA", mid))
            mid_name = mid_st["name"] if mid_st else mid
            l2_list = sorted(leg2_by_mid[mid], key=lambda x: x[3])
            for tr1, dep1, arr_mid, dep1_m, arr_mid_m in leg1_by_mid[mid]:
                # Evaluate ALL feasible leg2 trains at this transfer station (5–75 min buffer, incl. midnight wrap)
                # and pick the one that reaches dest earliest (e.g. an express train after a local).
                chosen = None
                best_arr_key = None
                for tr2, dep_mid, arr2, dep_mid_m, arr2_m in l2_list:
                    if tr2["no"] == tr1["no"]:
                        continue
                    wait = dep_mid_m - arr_mid_m
                    if wait < 0 and arr_mid_m >= 1200:
                        wait += 1440
                    if 5 <= wait <= 75:
                        d2_cand = arr2_m - dep_mid_m
                        if d2_cand < 0:
                            d2_cand += 1440
                        arr_key = wait + d2_cand
                        if best_arr_key is None or arr_key < best_arr_key:
                            best_arr_key = arr_key
                            chosen = (tr2, dep_mid, arr2, dep_mid_m, arr2_m, wait)
                if not chosen:
                    continue
                tr2, dep_mid, arr2, dep_mid_m, arr2_m, wait = chosen
                d1 = arr_mid_m - dep1_m
                if d1 < 0:
                    d1 += 1440
                d2 = arr2_m - dep_mid_m
                if d2 < 0:
                    d2 += 1440
                total_min = d1 + wait + d2
                if total_min <= 0 or total_min > 720:
                    continue
                key = (tr1["no"], dep1)
                prev = best_by_leg1.get(key)
                cur_is_hub = mid in TRA_TRANSFER_HUBS
                prev_is_hub = (prev["transfer_station"]["id"] in TRA_TRANSFER_HUBS) if prev else False
                # Prefer strictly shorter time (>5m faster); within 5m prefer major hub (e.g. 瑞芳 over 三貂嶺),
                # and on hub tie prefer riding leg1 further.
                better = False
                if prev is None:
                    better = True
                elif total_min < prev["total_min"] - 5:
                    better = True
                elif abs(total_min - prev["total_min"]) <= 5:
                    if cur_is_hub and not prev_is_hub:
                        better = True
                    elif cur_is_hub == prev_is_hub and (
                        total_min < prev["total_min"]
                        or (total_min == prev["total_min"] and d1 > prev["leg1"]["duration_min"])
                    ):
                        better = True
                if better:
                    departed = target_date == today and dep1_m < now_min
                    best_by_leg1[key] = {
                        "dep_time": dep1,
                        "arr_time": arr2,
                        "total_min": total_min,
                        "wait_min": wait,
                        "departed": departed,
                        "transfer_station": {"id": mid, "name": mid_name},
                        "leg1": {
                            "train_no": tr1["no"],
                            "train_type": tr1["type"],
                            "dep_time": dep1,
                            "arr_time": arr_mid,
                            "duration_min": d1,
                        },
                        "leg2": {
                            "train_no": tr2["no"],
                            "train_type": tr2["type"],
                            "dep_time": dep_mid,
                            "arr_time": arr2,
                            "duration_min": d2,
                        },
                    }

        all_xfers = sorted(best_by_leg1.values(), key=lambda x: (_hhmm_to_min(x["dep_time"]) or 9999, x["total_min"]))
        # Prune dominated itineraries (departs earlier or same time yet arrives strictly later than another option)
        pruned: list[dict[str, Any]] = []
        for cand in all_xfers:
            cand_arr = (_hhmm_to_min(cand["dep_time"]) or 0) + cand["total_min"]
            dominated = False
            for other in all_xfers:
                if other is cand:
                    continue
                o_dep = _hhmm_to_min(other["dep_time"]) or 0
                c_dep = _hhmm_to_min(cand["dep_time"]) or 0
                o_arr = o_dep + other["total_min"]
                if o_dep >= c_dep and o_arr < cand_arr and (o_dep - c_dep) <= 20:
                    dominated = True
                    break
            if not dominated:
                pruned.append(cand)

        total_count = len(pruned)
        if target_date == today and not show_all:
            upcoming = [x for x in pruned if (_hhmm_to_min(x["dep_time"]) or 0) >= now_min - 10]
            return upcoming[:15], total_count
        return pruned, total_count

    def list_stations(
        self,
        mode: str = "THSR",
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        query: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        m = (mode or "THSR").upper().strip()
        if m not in self._by_mode:
            m = "THSR"
        q = (query or "").strip().lower().replace("臺", "台")
        items: list[dict[str, Any]] = []
        for st in self._by_mode[m]:
            if any(k in st["name"] for k in NON_PASSENGER_MARKERS) and q != st["id"]:
                continue  # 臺北-環島 tour code / 潮州基地 depot: ordinary riders can't board there
            name_norm = st["name"].lower().replace("臺", "台")
            addr_norm = (st.get("address") or "").lower().replace("臺", "台")
            if q and q not in name_norm and q not in addr_norm and q != st["id"]:
                continue
            dist_m = (
                round(haversine_m(lat, lon, st["lat"], st["lon"]))
                if lat is not None and lon is not None
                else None
            )
            items.append(
                {
                    **st,
                    "mode": m,
                    "distance_m": dist_m,
                    "walk_min": estimate_walk_minutes(dist_m) if dist_m is not None else None,
                }
            )
        if q:
            items.sort(
                key=lambda x: (
                    0 if x["name"].lower().replace("臺", "台") == q else 1,
                    0 if x["name"].lower().replace("臺", "台").startswith(q) else 1,
                    x["distance_m"] if x["distance_m"] is not None else 1e9,
                )
            )
        elif lat is not None and lon is not None:
            items.sort(key=lambda x: (x["distance_m"] if x["distance_m"] is not None else 1e9))
        return {
            "mode": m,
            "tdx_configured": tdx_service.is_configured,
            "stations": items[:limit],
            "all_count": len(self._by_mode[m]),
        }

    def get_station_liveboard(self, mode: str, station_id: str) -> Optional[dict[str, Any]]:
        m = (mode or "THSR").upper().strip()
        sid = str(station_id or "").strip()
        st = self._index.get((m, sid))
        if not st:
            return None

        now_dt = datetime.now(TAIPEI_TZ)
        today = now_dt.strftime("%Y-%m-%d")
        now_min = now_dt.hour * 60 + now_dt.minute
        trains: list[dict[str, Any]] = []
        error: Optional[str] = None

        if m == "TRA":
            ck = f"tra_lb:{sid}"
            raw = None
            try:
                raw = self._tdx_get(
                    TRA_LIVEBOARD_URL.format(station=sid),
                    cache_key=ck,
                    ttl=LIVEBOARD_TTL_SEC,
                    priority=0,
                    max_wait=6.0,
                )
            except Exception as exc:
                with self._mem_lock:
                    stale = self._mem_cache.get(ck)
                if stale and (time.time() - stale[0]) <= LIVEBOARD_STALE_MAX_SEC:
                    raw = stale[2]
                    mins_ago = max(1, round((time.time() - stale[0]) / 60))
                    error = f"查詢太頻繁，稍等一下（目前顯示約 {mins_ago} 分鐘前的資料）"
                else:
                    logger.warning("TRA liveboard failed for %s: %s", sid, exc)
                    error = str(exc) if isinstance(exc, TdxRateLimitError) else "台鐵即時看板暫時無法取得，請稍後再試"

            if raw is not None:
                rows = raw.get("StationLiveBoards", raw) if isinstance(raw, dict) else raw
                for row in rows or []:
                    dep = str(
                        row.get("ScheduleDepartureTime")
                        or row.get("ScheduledDepartureTime")
                        or row.get("ScheduleArrivalTime")
                        or row.get("ScheduledArrivalTime")
                        or ""
                    )[:5]
                    delay = int(row.get("DelayTime") or 0)
                    direction = int(row.get("Direction") or 0)
                    ttype = _clean_tra_type((row.get("TrainTypeName") or {}).get("Zh_tw", ""))
                    end_name = (row.get("EndingStationName") or {}).get("Zh_tw", "").strip()
                    trains.append(
                        {
                            "train_no": str(row.get("TrainNo") or ""),
                            "train_type": ttype,
                            "direction": direction,
                            "direction_label": "順行／南下" if direction == 0 else "逆行／北上",
                            "ending_station": end_name,
                            "departure_time": dep,
                            "delay_min": delay,
                            "status_label": f"誤點 {delay} 分" if delay > 0 else "準點",
                            "is_delayed": delay > 0,
                        }
                    )
                trains.sort(key=lambda x: (_hhmm_to_min(x["departure_time"]) or 9999))
        else:  # THSR — compute locally from the 1x/day full timetable (0 extra TDX calls!)
            try:
                daily = self._get_thsr_daily_schedule(today)
                if daily is not None:
                    for tr in daily:
                        for s in tr["stops"]:
                            if s[0] != sid:
                                continue
                            dep = s[2]
                            d_min = _hhmm_to_min(dep)
                            if d_min is None or d_min < now_min - 5:
                                continue
                            direction = int(tr.get("dir") or 0)
                            trains.append(
                                {
                                    "train_no": tr["no"],
                                    "train_type": "台灣高鐵",
                                    "direction": direction,
                                    "direction_label": "南下" if direction == 0 else "北上",
                                    "ending_station": tr.get("end") or "",
                                    "departure_time": dep,
                                    "delay_min": 0,
                                    "status_label": "表定發車",
                                    "is_delayed": False,
                                }
                            )
                            break
                    trains.sort(key=lambda x: (_hhmm_to_min(x["departure_time"]) or 9999))
                    trains = trains[:16]
                else:
                    error = "尚未設定 TDX 憑證，無法取得高鐵時刻表"
            except Exception as exc:
                logger.warning("THSR station timetable failed for %s: %s", sid, exc)
                error = str(exc) if isinstance(exc, TdxRateLimitError) else "高鐵站別時刻表暫時無法取得，請稍後再試"

        return {
            "mode": m,
            "station": st,
            "now_time": now_dt.strftime("%H:%M"),
            "trains": trains,
            "error": error,
        }

    def _get_thsr_fares(self, origin_id: str, dest_id: str) -> dict[str, int]:
        """Fetch all 132 THSR OD fares in 1 TDX call per 7 days (falls back to single OD if needed)."""
        try:
            all_key = "thsr_all_fares:v1"
            now = time.time()
            with self._mem_lock:
                hit = self._mem_cache.get(all_key)
                fare_table = hit[2] if (hit and now < hit[1]) else None
            if fare_table is None:
                disk = cache_store.get(all_key)
                if isinstance(disk, dict) and disk:
                    fare_table = disk
                    with self._mem_lock:
                        self._mem_cache[all_key] = (now, now + 3600, fare_table)
            if fare_table is None and tdx_service.is_configured and tdx_service.remaining_quota_in_window() > 1:
                raw_all = tdx_service.request_json(THSR_ALL_FARES_URL, timeout=15, priority=1, max_wait=2.5)
                if isinstance(raw_all, list) and len(raw_all) > 10:
                    parsed: dict[str, dict[str, int]] = {}
                    for row in raw_all:
                        o = str(row.get("OriginStationID") or "").strip()
                        d = str(row.get("DestinationStationID") or "").strip()
                        if not o or not d:
                            continue
                        fmap: dict[str, int] = {}
                        for f in row.get("Fares") or []:
                            if int(f.get("TicketType") or 0) == 1 and int(f.get("FareClass") or 0) == 1:
                                cabin = int(f.get("CabinClass") or 0)
                                price = int(f.get("Price") or 0)
                                if cabin == 1 and price > 0:
                                    fmap["standard"] = price
                                elif cabin == 2 and price > 0:
                                    fmap["business"] = price
                                elif cabin == 3 and price > 0:
                                    fmap["non_reserved"] = price
                        if fmap:
                            parsed[f"{o}:{d}"] = fmap
                    if parsed:
                        fare_table = parsed
                        with self._mem_lock:
                            self._mem_cache[all_key] = (now, now + FARE_TTL_SEC, fare_table)
                        try:
                            cache_store.set(all_key, fare_table, FARE_TTL_SEC)
                        except Exception:
                            pass
            if isinstance(fare_table, dict):
                return fare_table.get(f"{origin_id}:{dest_id}", {})

            # Single-OD fallback (also keeps unit tests mocking _tdx_get working cleanly)
            raw = self._tdx_get(
                THSR_OD_FARE_URL.format(origin=origin_id, dest=dest_id),
                cache_key=f"thsr_fare:{origin_id}:{dest_id}",
                ttl=FARE_TTL_SEC,
                use_disk_cache=True,
                priority=1,
                max_wait=2.0,
            )
            fares: dict[str, int] = {}
            rows = raw if isinstance(raw, list) else []
            if rows:
                for f in rows[0].get("Fares") or []:
                    if int(f.get("TicketType") or 0) == 1 and int(f.get("FareClass") or 0) == 1:
                        cabin = int(f.get("CabinClass") or 0)
                        price = int(f.get("Price") or 0)
                        if cabin == 1 and price > 0:
                            fares["standard"] = price
                        elif cabin == 2 and price > 0:
                            fares["business"] = price
                        elif cabin == 3 and price > 0:
                            fares["non_reserved"] = price
            return fares
        except Exception:
            return {}

    def _get_tra_fares(self, origin_id: str, dest_id: str) -> dict[str, int]:
        """Fetch TRA adult fares (自強 / 莒光 / 區間) cached for 7 days; skips live TDX call if quota is tight."""
        ck = f"tra_fare:{origin_id}:{dest_id}"
        try:
            # Always serve warm cache; only hit live TDX when >= 3 slots remain (preserve slots for live bus/MRT!)
            now = time.time()
            with self._mem_lock:
                hit = self._mem_cache.get(ck)
            in_cache = bool((hit and now < hit[1]) or cache_store.get(ck) is not None)
            if not in_cache and tdx_service.is_configured and tdx_service.remaining_quota_in_window() <= 2:
                return {}
            raw = self._tdx_get(
                TRA_OD_FARE_URL.format(origin=origin_id, dest=dest_id),
                cache_key=ck,
                ttl=FARE_TTL_SEC,
                use_disk_cache=True,
                priority=1,
                max_wait=2.0,
            )
            rows = raw.get("ODFares", raw) if isinstance(raw, dict) else raw
            fares: dict[str, int] = {}
            for row in rows or []:
                tt = int(row.get("TrainType") or 0)
                for f in row.get("Fares") or []:
                    if int(f.get("TicketType") or 1) == 1 and int(f.get("FareClass") or 1) == 1:
                        price = int(f.get("Price") or 0)
                        if price <= 0:
                            continue
                        # Always keep the lowest (shortest-path direct) adult fare per train class,
                        # avoiding reverse-loop round-island fares returned by TDX (e.g. Taipei->Keelung NT$2058).
                        if tt in (1, 2, 3):
                            fares["tze_chiang"] = min(fares["tze_chiang"], price) if "tze_chiang" in fares else price
                        elif tt == 4:
                            fares["chu_kuang"] = min(fares["chu_kuang"], price) if "chu_kuang" in fares else price
                        elif tt in (5, 6, 10):
                            fares["local"] = min(fares["local"], price) if "local" in fares else price
            return fares
        except Exception:
            return {}

    def daily_schedule(self, mode: str, target_date: str) -> Optional[list[dict[str, Any]]]:
        """Full-day timetable from the local daily cache (THSR: 1 TDX call/day, TRA: keyless ODS).

        Returns None when it can't be obtained right now (no TDX key, rate limit, download failure).
        """
        try:
            if (mode or "").upper() == "THSR":
                return self._get_thsr_daily_schedule(target_date)
            return self._get_tra_daily_schedule(target_date)
        except Exception as exc:  # TdxRateLimitError, network errors
            logger.info("Daily %s schedule unavailable for %s: %s", mode, target_date, exc)
            return None

    def next_departures(
        self, mode: str, station_id: str, target_date: str, after_min: int, within_min: int = 60, limit: int = 3
    ) -> Optional[list[dict[str, Any]]]:
        """Trains leaving ``station_id`` in [after_min, after_min + within_min] (minutes past midnight).

        Minutes may exceed 1440 (after midnight of ``target_date``); those are looked up in the
        early-morning part of the same day's timetable only, which has no such trains, so they
        simply don't match. Returns None if the timetable is unavailable.
        """
        daily = self.daily_schedule((mode or "").upper(), target_date)
        if daily is None:
            return None
        sid = str(station_id)
        out = []
        for tr in daily:
            stops = tr["stops"]
            for i, s in enumerate(stops[:-1]):  # the last stop is an arrival only
                if s[0] != sid:
                    continue
                dep_m = _hhmm_to_min(s[2])
                if dep_m is not None and after_min <= dep_m <= after_min + within_min:
                    out.append({"train_no": tr["no"], "train_type": tr.get("type") or "", "dep_time": s[2], "dep_min": dep_m})
                break
        out.sort(key=lambda t: t["dep_min"])
        return out[:limit]

    def find_trips(
        self,
        mode: str,
        origin_id: str,
        dest_id: str,
        target_date: str,
        *,
        earliest_dep_min: Optional[int] = None,
        latest_arr_min: Optional[int] = None,
        limit: int = 3,
    ) -> Optional[list[dict[str, Any]]]:
        """Real trains between two stations on one day, from the daily timetable (no per-query TDX call).

        ``earliest_dep_min``: only trains leaving at/after this minute of the day, best arrival first.
        ``latest_arr_min``: only trips arriving at/before this minute, latest departure first.
        Minutes past midnight may exceed 1440 for trains that arrive after midnight.
        TRA falls back to one-transfer itineraries when the day has no direct train.
        Returns None if the timetable is unavailable, [] if no train fits.
        """
        m = (mode or "").upper()
        daily = self.daily_schedule(m, target_date)
        if daily is None:
            return None
        oid, did = str(origin_id), str(dest_id)
        trips: list[dict[str, Any]] = []
        for tr in daily:
            o_stop = None
            for s in tr["stops"]:
                if s[0] == oid:
                    o_stop = s
                elif s[0] == did and o_stop is not None:
                    dep_m = _hhmm_to_min(o_stop[2])
                    arr_m = _hhmm_to_min(s[1])
                    if dep_m is None or arr_m is None:
                        break
                    if arr_m < dep_m:
                        arr_m += 1440
                    trips.append(
                        {
                            "train_no": tr["no"],
                            "train_type": "台灣高鐵" if m == "THSR" else tr.get("type") or "台鐵列車",
                            "dep_time": o_stop[2],
                            "arr_time": s[1],
                            "dep_min": dep_m,
                            "arr_min": arr_m,
                            "duration_min": arr_m - dep_m,
                            "transfer": None,
                        }
                    )
                    break
        if not trips and m == "TRA":
            xfers, _ = self._find_tra_transfers(daily, oid, did, target_date, "", 0, show_all=True)
            for x in xfers:
                dep_m = _hhmm_to_min(x["dep_time"])
                if dep_m is None:
                    continue
                arr_m = dep_m + int(x["total_min"])
                trips.append(
                    {
                        "train_no": x["leg1"]["train_no"],
                        "train_type": x["leg1"]["train_type"],
                        "dep_time": x["dep_time"],
                        "arr_time": x["arr_time"],
                        "dep_min": dep_m,
                        "arr_min": arr_m,
                        "duration_min": arr_m - dep_m,
                        "transfer": {
                            "station": x["transfer_station"],
                            "wait_min": x["wait_min"],
                            "leg1": x["leg1"],
                            "leg2": x["leg2"],
                        },
                    }
                )
        if latest_arr_min is not None:
            fit = [t for t in trips if t["arr_min"] <= latest_arr_min]
            fit.sort(key=lambda t: (-t["dep_min"], t["arr_min"]))
        else:
            start = earliest_dep_min or 0
            fit = [t for t in trips if t["dep_min"] >= start]
            fit.sort(key=lambda t: (t["arr_min"], -t["dep_min"]))
        return fit[: max(1, limit)]

    def search_timetable(
        self,
        mode: str,
        origin_id: str,
        dest_id: str,
        date_str: str = "",
        show_all: bool = False,
        express_only: bool = False,
    ) -> dict[str, Any]:
        m = (mode or "THSR").upper().strip()
        oid = str(origin_id or "").strip()
        did = str(dest_id or "").strip()
        orig = self._index.get((m, oid))
        dest = self._index.get((m, did))
        if not orig or not dest:
            raise ValueError("找不到指定的起點或終點車站")
        if oid == did:
            raise ValueError("起點與終點不可為同一站")

        now_dt = datetime.now(TAIPEI_TZ)
        today = now_dt.strftime("%Y-%m-%d")
        target_date = date_str.strip() if re.match(r"^\d{4}-\d{2}-\d{2}$", (date_str or "").strip()) else today
        now_min = now_dt.hour * 60 + now_dt.minute

        all_trains: list[dict[str, Any]] = []
        transfers: list[dict[str, Any]] = []
        total_transfers = 0
        fares: dict[str, int] = {}
        data_source = "tdx"

        if m == "THSR":
            daily = self._get_thsr_daily_schedule(target_date)
            if daily is not None:
                data_source = "thsr_daily_local"
                for tr in daily:
                    stops = tr["stops"]
                    o_stop = None
                    d_stop = None
                    for i, s in enumerate(stops):
                        if s[0] == oid:
                            o_stop = (i, s)
                        elif s[0] == did and o_stop is not None:
                            d_stop = (i, s)
                            break
                    if o_stop is None or d_stop is None:
                        continue
                    dep = o_stop[1][2]
                    arr = d_stop[1][1]
                    dur = _duration_min(dep, arr)
                    dep_m = _hhmm_to_min(dep)
                    departed = target_date == today and dep_m is not None and dep_m < now_min
                    all_trains.append(
                        {
                            "train_no": tr["no"],
                            "train_type": "台灣高鐵",
                            "dep_time": dep,
                            "arr_time": arr,
                            "duration_min": dur,
                            "delay_min": 0,
                            "departed": departed,
                            "status_label": "已開" if departed else "表定",
                        }
                    )
            else:
                rows = self._tdx_get(
                    THSR_OD_TIMETABLE_URL.format(origin=oid, dest=did, date=target_date),
                    cache_key=f"thsr_od:{oid}:{did}:{target_date}",
                    ttl=TIMETABLE_TTL_SEC,
                    priority=0,
                )
                for row in rows or []:
                    info = row.get("DailyTrainInfo") or {}
                    os_stop = row.get("OriginStopTime") or {}
                    ds_stop = row.get("DestinationStopTime") or {}
                    dep = str(os_stop.get("DepartureTime") or "")[:5]
                    arr = str(ds_stop.get("ArrivalTime") or "")[:5]
                    dur = _duration_min(dep, arr)
                    dep_m = _hhmm_to_min(dep)
                    departed = target_date == today and dep_m is not None and dep_m < now_min
                    all_trains.append(
                        {
                            "train_no": str(info.get("TrainNo") or ""),
                            "train_type": "台灣高鐵",
                            "dep_time": dep,
                            "arr_time": arr,
                            "duration_min": dur,
                            "delay_min": 0,
                            "departed": departed,
                            "status_label": "已開" if departed else "表定",
                        }
                    )
            fares = self._get_thsr_fares(oid, did)
        else:  # TRA — prefer official keyless ODS daily JSON (0 TDX calls + supports 1-transfer routing!)
            delay_by_no: dict[str, int] = {}
            if target_date == today:
                with self._mem_lock:
                    lb_hit = self._mem_cache.get(f"tra_lb:{oid}")
                if lb_hit and time.time() < lb_hit[1]:
                    lb_rows = lb_hit[2].get("StationLiveBoards", lb_hit[2]) if isinstance(lb_hit[2], dict) else lb_hit[2]
                    for r in lb_rows or []:
                        delay_by_no[str(r.get("TrainNo") or "")] = int(r.get("DelayTime") or 0)

            daily = self._get_tra_daily_schedule(target_date)
            if daily is not None:
                data_source = "tra_ods_local"
                for tr in daily:
                    stops = tr["stops"]
                    o_stop = None
                    d_stop = None
                    for i, s in enumerate(stops):
                        if s[0] == oid:
                            o_stop = (i, s)
                        elif s[0] == did and o_stop is not None:
                            d_stop = (i, s)
                            break
                    if o_stop is None or d_stop is None:
                        continue
                    dep = o_stop[1][2]
                    arr = d_stop[1][1]
                    tno = tr["no"]
                    delay = delay_by_no.get(tno, 0)
                    dep_m = _hhmm_to_min(dep)
                    departed = target_date == today and dep_m is not None and (dep_m + delay) < now_min
                    status = "已開" if departed else (f"誤點 {delay} 分" if delay > 0 else ("準點" if tno in delay_by_no else "表定"))
                    all_trains.append(
                        {
                            "train_no": tno,
                            "train_type": tr["type"],
                            "dep_time": dep,
                            "arr_time": arr,
                            "duration_min": _duration_min(dep, arr),
                            "delay_min": delay,
                            "departed": departed,
                            "status_label": status,
                        }
                    )
                if not all_trains:
                    transfers, total_transfers = self._find_tra_transfers(
                        daily, oid, did, target_date, today, now_min, show_all=show_all
                    )
            else:
                raw = self._tdx_get(
                    TRA_OD_TIMETABLE_URL.format(origin=oid, dest=did, date=target_date),
                    cache_key=f"tra_od:{oid}:{did}:{target_date}",
                    ttl=TIMETABLE_TTL_SEC,
                    priority=0,
                )
                rows = raw.get("TrainTimetables", raw) if isinstance(raw, dict) else raw
                for row in rows or []:
                    info = row.get("TrainInfo") or {}
                    stops = row.get("StopTimes") or []
                    if len(stops) < 2:
                        continue
                    dep = str(stops[0].get("DepartureTime") or "")[:5]
                    arr = str(stops[-1].get("ArrivalTime") or "")[:5]
                    tno = str(info.get("TrainNo") or "")
                    delay = delay_by_no.get(tno, 0)
                    dep_m = _hhmm_to_min(dep)
                    departed = target_date == today and dep_m is not None and (dep_m + delay) < now_min
                    status = "已開" if departed else (f"誤點 {delay} 分" if delay > 0 else ("準點" if tno in delay_by_no else "表定"))
                    all_trains.append(
                        {
                            "train_no": tno,
                            "train_type": _clean_tra_type((info.get("TrainTypeName") or {}).get("Zh_tw", "")),
                            "dep_time": dep,
                            "arr_time": arr,
                            "duration_min": _duration_min(dep, arr),
                            "delay_min": delay,
                            "departed": departed,
                            "status_label": status,
                        }
                    )

            if all_trains or transfers:
                fares = self._get_tra_fares(oid, did)

        all_trains.sort(key=lambda x: (_hhmm_to_min(x["dep_time"]) or 9999))
        # Apply express_only filter BEFORE slicing to 20 upcoming trains!
        filtered = [t for t in all_trains if "區間" not in t["train_type"]] if (m == "TRA" and express_only) else all_trains
        if target_date == today and not show_all:
            upcoming = [t for t in filtered if (_hhmm_to_min(t["dep_time"]) or 0) >= now_min - 10]
            shown = upcoming[:20]
        else:
            # show_all returns EVERY train of the day (no 40-train truncation)
            shown = filtered

        return {
            "mode": m,
            "date": target_date,
            "is_today": target_date == today,
            "now_time": now_dt.strftime("%H:%M"),
            "origin": orig,
            "dest": dest,
            "fares": fares,
            "express_only": bool(express_only),
            "data_source": data_source,
            "total_trains": len(all_trains),
            "filtered_total": len(filtered),
            "trains": shown,
            "transfers": transfers,
            "total_transfers": total_transfers,
        }


rail_service = RailService()
