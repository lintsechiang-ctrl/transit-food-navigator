"""Service disruption notices for metro, THSR and TRA (TDX, free), cached for 10 minutes."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from backend.services.tdx_service import tdx_service

logger = logging.getLogger(__name__)

TDX_BASE = "https://tdx.transportdata.tw/api/basic"
ALERT_PATHS = {"THSR": "/v2/Rail/THSR/AlertInfo", "TRA": "/v3/Rail/TRA/Alert"}
# Each system's notices are published under its operator
METRO_OPERATOR = {"TRTC": "TRTC", "KRTC": "KRTC", "KLRT": "KLRT", "TYMC": "TYMC", "TMRT": "TMRT",
                  "NTDLRT": "NTMC", "NTALRT": "NTMC", "NTMC": "NTMC"}
SYSTEM_NAMES = {"THSR": "高鐵", "TRA": "台鐵", "TRTC": "台北捷運", "KRTC": "高雄捷運", "KLRT": "高雄輕軌",
                "TYMC": "桃園機捷", "TMRT": "台中捷運", "NTMC": "新北捷運"}
TTL_SEC = 600.0
RETRY_SEC = 180.0
STALE_SEC = 3600.0
MAX_TEXT = 300


def feed_of(system: str) -> str:
    sys_id = (system or "").upper().strip()
    return sys_id if sys_id in ALERT_PATHS else METRO_OPERATOR.get(sys_id, "")


def parse_alerts(feed: str, raw: Any) -> list[dict[str, str]]:
    """Only real disruptions: the feeds also say "全線營運正常" when nothing is wrong."""
    rows = raw.get("Alerts") if isinstance(raw, dict) else raw
    out: list[dict[str, str]] = []
    for row in rows or []:
        title = str(row.get("Title") or "").strip()
        text = str(row.get("Description") or "").strip()
        normal = ("正常" in title and "異常" not in title and "恢復" not in title) or str(row.get("Status")) == "1"
        if not (title or text) or normal:
            continue
        out.append({
            "system": feed,
            "system_name": SYSTEM_NAMES.get(feed, feed),
            "title": (title or text)[:80],
            "text": text[:MAX_TEXT] if text != title else "",
            "updated_at": str(row.get("UpdateTime") or row.get("PublishTime") or "")[:16].replace("T", " "),
        })
    return out


class TransitAlertService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._feed_locks: dict[str, threading.Lock] = {}
        self._cache: dict[str, tuple[float, float, list[dict[str, str]]]] = {}  # feed -> (fetched, next try, alerts)

    def get(self, systems: list[str]) -> dict[str, Any]:
        """{"alerts": [...], "unavailable": [names whose notices could not be read]}"""
        alerts: list[dict[str, str]] = []
        unavailable: list[str] = []
        for feed in dict.fromkeys(f for f in map(feed_of, systems) if f):
            rows = self._feed(feed)
            if rows is None:
                unavailable.append(SYSTEM_NAMES.get(feed, feed))
            else:
                alerts.extend(rows)
        return {"alerts": alerts, "unavailable": unavailable}

    def _feed(self, feed: str) -> list[dict[str, str]] | None:
        with self._lock:
            feed_lock = self._feed_locks.setdefault(feed, threading.Lock())
        with feed_lock:  # one request at a time per feed
            now = time.time()
            fetched, next_try, rows = self._cache.get(feed, (0.0, 0.0, []))
            if now >= next_try and tdx_service.is_configured:
                try:
                    path = ALERT_PATHS.get(feed) or f"/v2/Rail/Metro/Alert/{feed}"
                    raw = tdx_service.request_json(TDX_BASE + path, params={"$top": 50}, timeout=8, priority=1, max_wait=6.0)
                    fetched, rows = now, parse_alerts(feed, raw)
                    self._cache[feed] = (now, now + TTL_SEC, rows)
                except Exception as exc:
                    logger.warning("Service notices for %s unavailable: %s", feed, type(exc).__name__)
                    self._cache[feed] = (fetched, now + RETRY_SEC, rows)
            return rows if fetched and now - fetched < STALE_SEC else None


transit_alert_service = TransitAlertService()
