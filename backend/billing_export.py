"""Google's own per-SKU Places usage, read from the Cloud Billing export in BigQuery.

Cloud Monitoring (google_usage.py) only splits Places calls by API method; the billing
export is the one official source that says which SKU each call was billed as, and what
it cost. It lags a few hours to a day, so it is used to double-check the counters, not to
gate calls. Only Cloud Run queries BigQuery (it has a service account); the home PC reads
the result from the cloud's /api/health, like the official usage.

Needs: billing export ("Standard usage cost") into dataset BILLING_EXPORT_DATASET of the
project, roles/bigquery.dataViewer + roles/bigquery.jobUser for the service account.
Each query scans well under 1 MB; BigQuery's free tier is 1 TB of queries a month.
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
REFRESH_SECONDS = 6 * 3600
RETRY_AFTER_ERROR_SECONDS = 30 * 60
QUERY_URL = "https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"

_lock = threading.Lock()
_cached: Optional[dict[str, Any]] = None
_next_refresh = 0.0


def sku_key(description: str) -> str:
    """'Places API Nearby Search Enterprise' -> 'nearby_enterprise' (our places_budget keys)."""
    d = description.lower()
    if "nearby" in d:
        kind = "nearby"
    elif "text search" in d:
        kind = "text"
    elif "detail" in d:
        kind = "details"
    else:
        return "other:" + description
    if "atmosphere" in d:
        tier = "atmosphere"
    elif "enterprise" in d:
        tier = "enterprise"
    elif "pro" in d.split():
        tier = "pro"
    elif "essentials" in d:
        tier = "essentials"
    else:
        tier = "other"
    return f"{kind}_{tier}"


def build_query(project: str, dataset: str, month_start: datetime) -> str:
    start = month_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    part_start = (month_start - timedelta(days=2)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return f"""
SELECT
  sku.description AS sku,
  FORMAT_DATE('%Y-%m-%d', DATE(usage_start_time, 'Asia/Taipei')) AS day,
  SUM(usage.amount) AS amount,
  SUM(cost) AS cost,
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0)) AS credits,
  ANY_VALUE(currency) AS currency,
  MAX(export_time) AS exported
FROM `{project}.{dataset}.gcp_billing_export_v1_*`
WHERE _PARTITIONTIME >= TIMESTAMP('{part_start}')
  AND LOWER(service.description) LIKE '%places%'
  AND usage_start_time >= TIMESTAMP('{start}')
GROUP BY sku, day
ORDER BY day
""".strip()


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """BigQuery rows -> {month: {sku_key: {amount, cost, credits, label}}, days, net_cost, ...}."""
    month: dict[str, dict[str, Any]] = {}
    days: dict[str, dict[str, float]] = {}
    net = 0.0
    currency = ""
    latest = ""
    for r in rows:
        key = sku_key(str(r.get("sku") or ""))
        amount = float(r.get("amount") or 0)
        cost = float(r.get("cost") or 0)
        credits = float(r.get("credits") or 0)  # negative numbers
        m = month.setdefault(key, {"label": r.get("sku"), "amount": 0.0, "cost": 0.0, "credits": 0.0})
        m["amount"] += amount
        m["cost"] += cost
        m["credits"] += credits
        day = str(r.get("day") or "")
        days.setdefault(day, {})
        days[day][key] = days[day].get(key, 0.0) + amount
        net += cost + credits
        currency = currency or str(r.get("currency") or "")
        latest = max(latest, str(r.get("exported") or ""))
    return {
        "month": {k: {**v, "amount": round(v["amount"])} for k, v in month.items()},
        "days": [{"day": d, **{k: round(v) for k, v in vals.items()}} for d, vals in sorted(days.items())],
        "net_cost": round(net, 2),
        "currency": currency,
        "exported_until": latest,
    }


def _rows(resp_json: dict[str, Any]) -> list[dict[str, Any]]:
    fields = [f["name"] for f in ((resp_json.get("schema") or {}).get("fields") or [])]
    out = []
    for row in resp_json.get("rows") or []:
        values = [c.get("v") for c in row.get("f") or []]
        out.append(dict(zip(fields, values)))
    return out


def _fetch_from_bigquery() -> dict[str, Any]:
    import google.auth  # type: ignore
    from google.auth.transport.requests import AuthorizedSession  # type: ignore

    creds, project = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
    project = os.getenv("GOOGLE_CLOUD_PROJECT") or config.GCP_PROJECT_ID or project
    now = datetime.now(TAIPEI_TZ)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    session = AuthorizedSession(creds)
    resp = session.post(
        QUERY_URL.format(project=project),
        json={
            "query": build_query(project, config.BILLING_EXPORT_DATASET, month_start),
            "useLegacySql": False,
            "maximumBytesBilled": "104857600",
            "timeoutMs": 20000,
        },
        timeout=30,
    )
    if resp.status_code in (400, 404):
        try:
            message = str(((resp.json() or {}).get("error") or {}).get("message") or "")
        except ValueError:
            message = resp.text[:200]
        low = message.lower()
        if "does not match any table" in low:
            # Dataset exists, but Google hasn't written the first export table yet (hours to a day)
            return {"status": "waiting", "as_of": int(time.time()), "source": "bigquery"}
        if "not found" in low:
            return {"status": "not_enabled", "as_of": int(time.time()), "source": "bigquery"}
        raise RuntimeError(f"BigQuery {resp.status_code}: {message[:200]}")
    resp.raise_for_status()
    data = resp.json()
    if not data.get("jobComplete", True):
        raise RuntimeError("BigQuery query did not finish in time")
    return {"status": "ok", **summarize(_rows(data)), "as_of": int(time.time()), "source": "bigquery"}


def _fetch_from_cloud() -> dict[str, Any]:
    base = os.getenv("PLACES_USAGE_SOURCE_URL", config.CLOUD_RUN_URL).rstrip("/")
    if not base:
        raise RuntimeError("沒有設定雲端網址（CLOUD_RUN_URL）")
    hdr = {"X-App-Pin": config.APP_ACCESS_PIN} if config.APP_ACCESS_PIN else {}
    resp = requests.get(f"{base}/api/health", headers=hdr, timeout=8)
    resp.raise_for_status()
    billing = ((resp.json() or {}).get("usage") or {}).get("billing")
    if not isinstance(billing, dict):
        raise RuntimeError("雲端尚未提供帳單資料")
    return {**billing, "source": "via_cloud"}


def get_billing_usage() -> Optional[dict[str, Any]]:
    """Per-SKU Places usage from the billing export (refreshed every 6 hours), or None."""
    global _cached, _next_refresh
    if os.getenv("TESTING") == "1" and os.getenv("BILLING_EXPORT") != "1":
        return None
    if os.getenv("BILLING_EXPORT", "1") == "0":
        return None
    if time.time() >= _next_refresh and _lock.acquire(blocking=False):
        # The query can take many seconds: refresh in the background, answer with what we have
        threading.Thread(target=_refresh, name="billing-export", daemon=True).start()
    return _cached


def _parse_exported_until(raw: Any) -> Optional[float]:
    """Parse BigQuery MAX(export_time) value (epoch float string or ISO string) into Unix seconds."""
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    try:
        s = str(raw).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def calibrate_shared_counters(
    billing: Optional[dict[str, Any]], *, now: Optional[datetime] = None
) -> dict[str, dict[str, int]]:
    """Auto-calibrate Firestore shared Places counters from BigQuery official billing export.

    - Days strictly before today are settled once ``exported_until`` has passed today 00:00 Taipei time;
      in that case, ``month_count = billed_prior + max(today_counter, billed_today)``.
    - Before yesterday is fully exported, only adjusts upward (``max(counter, billed_total)``) so
      recent unexported calls are never lost.
    """
    if not billing or billing.get("status") != "ok":
        return {}
    from backend.places_budget import PLACES_SKUS
    from backend.shared_budget import shared_counter

    if not shared_counter.online():
        return {}

    dt = (now or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    today_str = dt.strftime("%Y-%m-%d")
    month_str = dt.strftime("%Y-%m")
    today_start_ts = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    exported_ts = _parse_exported_until(billing.get("exported_until"))
    allow_down = exported_ts is not None and exported_ts >= today_start_ts

    days = billing.get("days") or []
    month_totals = billing.get("month") or {}
    adjusted: dict[str, dict[str, int]] = {}

    for sku in PLACES_SKUS:
        billed_prior = 0
        billed_today = 0
        for row in days:
            d = str(row.get("day") or "")
            if not d.startswith(month_str):
                continue
            amt = int(row.get(sku) or 0)
            if d < today_str:
                billed_prior += amt
            elif d == today_str:
                billed_today += amt
        billed_total = int((month_totals.get(sku) or {}).get("amount") or (billed_prior + billed_today))
        res = shared_counter.calibrate(
            f"places_{sku}",
            day=today_str,
            month=month_str,
            billed_prior=billed_prior,
            billed_today=billed_today,
            billed_total=billed_total,
            allow_down=allow_down,
        )
        if res is not None:
            new_doc, changed = res
            if changed:
                adjusted[sku] = {
                    "month_count": int(new_doc.get("month_count") or 0),
                    "day_count": int(new_doc.get("day_count") or 0),
                    "billed_total": billed_total,
                }
    if adjusted:
        logger.info("Auto-calibrated shared Places counters from BigQuery (allow_down=%s): %s", allow_down, adjusted)
    return adjusted


def _refresh() -> None:
    global _cached, _next_refresh
    now = time.time()
    try:
        _cached = _fetch_from_bigquery() if config.IS_CLOUD else _fetch_from_cloud()
        if config.IS_CLOUD and _cached and _cached.get("status") == "ok":
            try:
                calibrate_shared_counters(_cached)
            except Exception:
                logger.warning("Could not auto-calibrate shared counters from billing export", exc_info=True)
        _next_refresh = now + REFRESH_SECONDS
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning("Could not read the billing export: %s", err)
        _next_refresh = now + RETRY_AFTER_ERROR_SECONDS
        if not _cached or _cached.get("status") != "ok":
            _cached = {"status": "error", "error": err, "as_of": int(now)}
    finally:
        _lock.release()


def reconcile(places_status: dict[str, Any], billing: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Compare the counters with Google's billed counts, per SKU.

    The bill lags hours behind, so the counter is normally a bit ahead. The bill being
    clearly AHEAD means some call is counted as the wrong SKU (or bypassed the counter).
    Only the shared counter covers both hosts, so a fair comparison needs it online.
    """
    if not billing or billing.get("status") != "ok":
        return None
    billed = billing.get("month") or {}
    skus = places_status.get("skus") or {}
    rows = []
    for key, s in skus.items():
        b = billed.get(key) or {}
        amount = int(b.get("amount") or 0)
        if not amount and not s.get("in_use", True):
            continue
        counter = int(s.get("used_month") or 0)
        both_hosts = s.get("mode") == "shared"
        rows.append(
            {
                "sku": key,
                "label": s.get("label"),
                "counter": counter,
                "billed": amount,
                "both_hosts": both_hosts,
                "billed_higher": both_hosts and amount > counter + max(5, counter * 0.05),
            }
        )
    unexpected = [
        {"sku": k, "label": v.get("label"), "billed": int(v.get("amount") or 0)}
        for k, v in billed.items()
        if k not in skus and int(v.get("amount") or 0) > 0
    ]
    return {
        "rows": rows,
        "unexpected": unexpected,
        "net_cost": billing.get("net_cost", 0),
        "currency": billing.get("currency", ""),
        "charged": float(billing.get("net_cost") or 0) > 0.005,
        "exported_until": billing.get("exported_until"),
        "as_of": billing.get("as_of"),
    }
