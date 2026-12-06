"""Taiwan High Speed Rail (THSR) and Taiwan Railways (TRA) timetable, fare & liveboard service via TDX."""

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
from backend.services.tdx_service import tdx_service

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8))

THSR_OD_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/DailyTimetable/OD/{origin}/to/{dest}/{date}"
THSR_STATION_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/DailyTimetable/Station/{station}/{date}"
THSR_OD_FARE_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/THSR/ODFare/{origin}/to/{dest}"

TRA_OD_TIMETABLE_URL = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/DailyTrainTimetable/OD/{origin}/to/{dest}/{date}"
TRA_LIVEBOARD_URL = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA/StationLiveBoard/Station/{station}"

LIVEBOARD_TTL_SEC = 25
TIMETABLE_TTL_SEC = 1800
STATION_TT_TTL_SEC = 600
FARE_TTL_SEC = 7 * 86400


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
        self._mem_cache: dict[str, tuple[float, Any]] = {}

    def _tdx_get(self, url: str, cache_key: str, ttl: int, use_disk_cache: bool = False) -> Any:
        now = time.time()
        with self._mem_lock:
            hit = self._mem_cache.get(cache_key)
            if hit and now < hit[0]:
                return hit[1]
        if use_disk_cache:
            disk = cache_store.get(cache_key)
            if disk is not None:
                with self._mem_lock:
                    self._mem_cache[cache_key] = (now + min(ttl, 600), disk)
                return disk

        if not tdx_service.is_configured:
            raise RuntimeError("尚未設定 TDX 憑證，無法查詢高鐵／台鐵即時時刻表")

        token = tdx_service._get_access_token()
        for attempt in range(2):
            resp = requests.get(
                url,
                params={"$format": "JSON"},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                timeout=15,
            )
            if resp.status_code == 429 and attempt == 0:
                time.sleep(1.2)
                continue
            resp.raise_for_status()
            break
        data = resp.json()
        with self._mem_lock:
            if len(self._mem_cache) > 250:
                self._mem_cache.clear()
            self._mem_cache[cache_key] = (now + ttl, data)
        if use_disk_cache:
            try:
                cache_store.set(cache_key, data, ttl)
            except Exception:
                pass
        return data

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
            try:
                raw = self._tdx_get(
                    TRA_LIVEBOARD_URL.format(station=sid),
                    cache_key=f"tra_lb:{sid}",
                    ttl=LIVEBOARD_TTL_SEC,
                )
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
            except Exception as exc:
                logger.warning("TRA liveboard failed for %s: %s", sid, exc)
                error = "台鐵即時看板暫時無法取得，請稍後再試"
        else:  # THSR
            try:
                rows = self._tdx_get(
                    THSR_STATION_TIMETABLE_URL.format(station=sid, date=today),
                    cache_key=f"thsr_st:{sid}:{today}",
                    ttl=STATION_TT_TTL_SEC,
                )
                for row in rows or []:
                    dep = str(row.get("DepartureTime") or "")[:5]
                    d_min = _hhmm_to_min(dep)
                    if d_min is None or d_min < now_min - 5:
                        continue
                    direction = int(row.get("Direction") or 0)
                    end_name = (row.get("EndingStationName") or {}).get("Zh_tw", "").strip()
                    trains.append(
                        {
                            "train_no": str(row.get("TrainNo") or ""),
                            "train_type": "台灣高鐵",
                            "direction": direction,
                            "direction_label": "南下" if direction == 0 else "北上",
                            "ending_station": end_name,
                            "departure_time": dep,
                            "delay_min": 0,
                            "status_label": "表定發車",
                            "is_delayed": False,
                        }
                    )
                trains.sort(key=lambda x: (_hhmm_to_min(x["departure_time"]) or 9999))
                trains = trains[:16]
            except Exception as exc:
                logger.warning("THSR station timetable failed for %s: %s", sid, exc)
                error = "高鐵站別時刻表暫時無法取得，請稍後再試"

        return {
            "mode": m,
            "station": st,
            "now_time": now_dt.strftime("%H:%M"),
            "trains": trains,
            "error": error,
        }

    def _get_thsr_fares(self, origin_id: str, dest_id: str) -> dict[str, int]:
        try:
            raw = self._tdx_get(
                THSR_OD_FARE_URL.format(origin=origin_id, dest=dest_id),
                cache_key=f"thsr_fare:{origin_id}:{dest_id}",
                ttl=FARE_TTL_SEC,
                use_disk_cache=True,
            )
            fares: dict[str, int] = {}
            rows = raw if isinstance(raw, list) else []
            if rows:
                for f in rows[0].get("Fares") or []:
                    # TicketType 1=單程票, FareClass 1=成人; CabinClass 1=標準, 2=商務, 3=自由座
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

    def search_timetable(
        self,
        mode: str,
        origin_id: str,
        dest_id: str,
        date_str: str = "",
        show_all: bool = False,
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
        fares: dict[str, int] = {}

        if m == "THSR":
            rows = self._tdx_get(
                THSR_OD_TIMETABLE_URL.format(origin=oid, dest=did, date=target_date),
                cache_key=f"thsr_od:{oid}:{did}:{target_date}",
                ttl=TIMETABLE_TTL_SEC,
            )
            fares = self._get_thsr_fares(oid, did)
            for row in rows or []:
                info = row.get("DailyTrainInfo") or {}
                os_stop = row.get("OriginStopTime") or {}
                ds_stop = row.get("DestinationStopTime") or {}
                dep = str(os_stop.get("DepartureTime") or "")[:5]
                arr = str(ds_stop.get("ArrivalTime") or "")[:5]
                dur = _duration_min(dep, arr)
                all_trains.append(
                    {
                        "train_no": str(info.get("TrainNo") or ""),
                        "train_type": "台灣高鐵",
                        "dep_time": dep,
                        "arr_time": arr,
                        "duration_min": dur,
                        "delay_min": 0,
                        "status_label": "表定",
                    }
                )
        else:  # TRA
            raw = self._tdx_get(
                TRA_OD_TIMETABLE_URL.format(origin=oid, dest=did, date=target_date),
                cache_key=f"tra_od:{oid}:{did}:{target_date}",
                ttl=TIMETABLE_TTL_SEC,
            )
            rows = raw.get("TrainTimetables", raw) if isinstance(raw, dict) else raw
            # Overlay live delay when querying today
            delay_by_no: dict[str, int] = {}
            if target_date == today:
                lb = self.get_station_liveboard("TRA", oid)
                if lb:
                    for t in lb.get("trains") or []:
                        delay_by_no[t["train_no"]] = int(t.get("delay_min") or 0)

            for row in rows or []:
                info = row.get("TrainInfo") or {}
                stops = row.get("StopTimes") or []
                if len(stops) < 2:
                    continue
                dep = str(stops[0].get("DepartureTime") or "")[:5]
                arr = str(stops[-1].get("ArrivalTime") or "")[:5]
                tno = str(info.get("TrainNo") or "")
                delay = delay_by_no.get(tno, 0)
                all_trains.append(
                    {
                        "train_no": tno,
                        "train_type": _clean_tra_type((info.get("TrainTypeName") or {}).get("Zh_tw", "")),
                        "dep_time": dep,
                        "arr_time": arr,
                        "duration_min": _duration_min(dep, arr),
                        "delay_min": delay,
                        "status_label": f"誤點 {delay} 分" if delay > 0 else ("準點" if tno in delay_by_no else "表定"),
                    }
                )

        all_trains.sort(key=lambda x: (_hhmm_to_min(x["dep_time"]) or 9999))
        if target_date == today and not show_all:
            upcoming = [t for t in all_trains if (_hhmm_to_min(t["dep_time"]) or 0) >= now_min - 10]
            shown = upcoming[:20]
        else:
            shown = all_trains[:40]

        return {
            "mode": m,
            "date": target_date,
            "is_today": target_date == today,
            "now_time": now_dt.strftime("%H:%M"),
            "origin": orig,
            "dest": dest,
            "fares": fares,
            "total_trains": len(all_trains),
            "trains": shown,
        }


rail_service = RailService()
