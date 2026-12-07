"""Google's own count of Places API requests (today / this month), refreshed periodically.

These are the same numbers as GCP Console -> APIs & Services -> Places API (New) -> Metrics,
and they include EVERY caller of the project's key (home PC + Cloud Run together).

* On Cloud Run: read the Cloud Monitoring metric
  serviceruntime.googleapis.com/api/request_count for service places.googleapis.com,
  using the service account (needs roles/monitoring.viewer).
* On the home PC (no Google credentials): ask the cloud's /api/health, which reports it.

Numbers lag a few minutes behind real usage; the per-host local counters cover that gap.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests

import backend.config as config

logger = logging.getLogger(__name__)

TAIPEI_TZ = timezone(timedelta(hours=8))
REFRESH_SECONDS = 30 * 60
RETRY_AFTER_ERROR_SECONDS = 10 * 60
MONITORING_URL = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
PLACES_SERVICE = "places.googleapis.com"

_lock = threading.Lock()
_cached: Optional[dict[str, Any]] = None
_next_refresh = 0.0
_last_error = ""


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _period_starts(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(TAIPEI_TZ)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    return day, month


def _sum_request_count(session: Any, project: str, start: datetime, end: datetime) -> int:
    return sum(_request_counts_by_method(session, project, start, end).values())


def _method_name(series: dict[str, Any]) -> str:
    """'google.maps.places.v1.Places.SearchNearby' -> 'SearchNearby'."""
    full = str((((series.get("resource") or {}).get("labels") or {}).get("method")) or "")
    return full.rsplit(".", 1)[-1] or "other"


def _request_counts_by_method(session: Any, project: str, start: datetime, end: datetime) -> dict[str, int]:
    """Places request counts per API method across all pages. Series are not reduced, so method survives."""
    seconds = max(60, int((end - start).total_seconds()))
    counts: dict[str, int] = {}
    page_token: Optional[str] = None
    for _ in range(20):
        params: dict[str, Any] = {
            "filter": (
                'metric.type="serviceruntime.googleapis.com/api/request_count" '
                'AND resource.type="consumed_api" '
                f'AND resource.labels.service="{PLACES_SERVICE}"'
            ),
            "interval.startTime": _rfc3339(start),
            "interval.endTime": _rfc3339(end),
            "aggregation.alignmentPeriod": f"{seconds}s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
        }
        if page_token:
            params["pageToken"] = page_token
        resp = session.get(MONITORING_URL.format(project=project), params=params, timeout=8)
        resp.raise_for_status()
        payload = resp.json() or {}
        for series in payload.get("timeSeries") or []:
            method = _method_name(series)
            for point in series.get("points") or []:
                counts[method] = counts.get(method, 0) + int((point.get("value") or {}).get("int64Value") or 0)
        page_token = payload.get("nextPageToken")
        if not page_token:
            break
    return counts


def _fetch_from_monitoring() -> dict[str, Any]:
    import google.auth  # type: ignore  # installed with google-cloud-firestore on Cloud Run
    from google.auth.transport.requests import AuthorizedSession  # type: ignore

    creds, project = google.auth.default(scopes=["https://www.googleapis.com/auth/monitoring.read"])
    project = os.getenv("GOOGLE_CLOUD_PROJECT") or project
    if not project:
        raise RuntimeError("找不到 Google Cloud 專案 ID")
    session = AuthorizedSession(creds)
    now = datetime.now(timezone.utc)
    day_start, month_start = _period_starts(now)
    today = _request_counts_by_method(session, project, day_start, now)
    month = _request_counts_by_method(session, project, month_start, now)
    return {
        "today": sum(today.values()),
        "month": sum(month.values()),
        # Places SKUs can't be told apart here, only methods (SearchNearby / SearchText / GetPlace)
        "by_method": {m: {"today": today.get(m, 0), "month": month.get(m, 0)} for m in set(today) | set(month)},
        "as_of": int(now.timestamp()),
        "source": "cloud_monitoring",
    }


def _fetch_from_cloud() -> dict[str, Any]:
    base = os.getenv("PLACES_USAGE_SOURCE_URL", config.CLOUD_RUN_URL).rstrip("/")
    if not base:
        raise RuntimeError("沒有設定雲端網址（CLOUD_RUN_URL）")
    hdr = {"X-App-Pin": config.APP_ACCESS_PIN} if config.APP_ACCESS_PIN else {}
    resp = requests.get(f"{base}/api/health", headers=hdr, timeout=8)
    resp.raise_for_status()
    google = (((resp.json() or {}).get("usage") or {}).get("places") or {}).get("google")
    if not isinstance(google, dict) or google.get("today") is None:
        raise RuntimeError("雲端尚未提供官方用量")
    return {**google, "source": "via_cloud"}


def get_google_places_usage() -> Optional[dict[str, Any]]:
    """{today, month, as_of, source} from Google, refreshed every 30 minutes; None if unavailable."""
    global _cached, _next_refresh, _last_error
    if os.getenv("TESTING") == "1" and os.getenv("GOOGLE_USAGE_SYNC") != "1":
        return None
    if os.getenv("GOOGLE_USAGE_SYNC", "1") == "0" or not config.GOOGLE_PLACES_API_KEY:
        return None
    now = time.time()
    if now < _next_refresh:
        return _rolled_over(_cached)
    if not _lock.acquire(blocking=False):
        return _rolled_over(_cached)  # another request is refreshing; don't block on it
    try:
        try:
            data = _fetch_from_monitoring() if config.IS_CLOUD else _fetch_from_cloud()
            _cached = data
            _last_error = ""
            _next_refresh = now + REFRESH_SECONDS
        except Exception as exc:
            _last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            logger.warning("Could not read official Places usage from Google: %s", _last_error)
            _next_refresh = now + RETRY_AFTER_ERROR_SECONDS
            if _cached and _cached.get("as_of", 0) < now - 6 * 3600:
                _cached = None  # too old to trust
        return _rolled_over(_cached)
    finally:
        _lock.release()


def _rolled_over(data: Optional[dict[str, Any]], now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """A value fetched before midnight (or before the 1st) must not count against today/this month."""
    if not data:
        return data
    now_local = (now or datetime.now(timezone.utc)).astimezone(TAIPEI_TZ)
    fetched = datetime.fromtimestamp(data.get("as_of", 0), TAIPEI_TZ)
    out = dict(data)
    new_day = fetched.date() != now_local.date()
    new_month = (fetched.year, fetched.month) != (now_local.year, now_local.month)
    if new_day:
        out["today"] = 0
    if new_month:
        out["month"] = 0
    if isinstance(out.get("by_method"), dict) and (new_day or new_month):
        out["by_method"] = {
            m: {"today": 0 if new_day else v.get("today", 0), "month": 0 if new_month else v.get("month", 0)}
            for m, v in out["by_method"].items()
        }
    return out


def last_error() -> str:
    return _last_error
