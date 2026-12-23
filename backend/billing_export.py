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
CHARGE_THRESHOLD = 0.005
# Guards before LOWERING a shared counter from the bill (raising it is always allowed)
DOWN_MAX_EXPORT_AGE_HOURS = 36  # the bill must be this fresh
DOWN_COVERAGE_HOUR = 3  # bill must hold usage up to today 03:00 -> yesterday is settled
DOWN_SKIP_MONTH_DAYS = 2  # not on the first days of a month (free-tier month boundary)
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
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c WHERE c.type != 'PROMOTION'), 0)) AS credits_kept,
  ANY_VALUE(currency) AS currency,
  MAX(export_time) AS exported,
  MAX(usage_end_time) AS usage_until
FROM `{project}.{dataset}.gcp_billing_export_v1_*`
WHERE _PARTITIONTIME >= TIMESTAMP('{part_start}')
  AND LOWER(service.description) LIKE '%places%'
  AND usage_start_time >= TIMESTAMP('{start}')
GROUP BY sku, day
ORDER BY day
""".strip()


def build_services_query(project: str, dataset: str, month_start: datetime) -> str:
    """Every service this month: list cost, free-tier credits, free-trial credits."""
    start = month_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    part_start = (month_start - timedelta(days=2)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return f"""
SELECT
  service.description AS service,
  SUM(cost) AS cost,
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c WHERE c.type = 'PROMOTION'), 0)) AS trial,
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c WHERE c.type != 'PROMOTION'), 0)) AS free_tier,
  ANY_VALUE(currency) AS currency
FROM `{project}.{dataset}.gcp_billing_export_v1_*`
WHERE _PARTITIONTIME >= TIMESTAMP('{part_start}')
  AND usage_start_time >= TIMESTAMP('{start}')
GROUP BY service
ORDER BY cost DESC
""".strip()


def summarize_services(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per service: what the free tier covered, what went past it (paid by trial credit or owed).

    beyond_free = cost the free tier did NOT cover. During the free trial that is paid from the
    trial credit; on a paid account it would be a real charge. owed = what is left after all
    credits (should stay 0 while the account is a free trial).
    """
    out = []
    beyond = trial = owed = 0.0
    currency = ""
    for r in rows:
        cost = float(r.get("cost") or 0)
        t = float(r.get("trial") or 0)  # negative
        f = float(r.get("free_tier") or 0)  # negative
        b = max(0.0, cost + f)
        o = max(0.0, cost + f + t)
        currency = currency or str(r.get("currency") or "")
        beyond += b
        trial += -t
        owed += o
        if cost or t or f:
            out.append(
                {
                    "service": str(r.get("service") or ""),
                    "cost": round(cost, 4),
                    "free_tier": round(-f, 4),
                    "trial": round(-t, 4),
                    "beyond_free": round(b, 4),
                    "owed": round(o, 4),
                }
            )
    out.sort(key=lambda x: (-x["beyond_free"], -x["cost"]))
    return {
        "rows": out,
        "beyond_free": round(beyond, 4),
        "trial_used": round(trial, 4),
        "owed": round(owed, 4),
        "currency": currency,
        "beyond_alert": beyond > CHARGE_THRESHOLD,
        "owed_alert": owed > CHARGE_THRESHOLD,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """BigQuery rows -> {month: {sku_key: {amount, cost, credits, label}}, days, net_cost, ...}."""
    month: dict[str, dict[str, Any]] = {}
    days: dict[str, dict[str, float]] = {}
    net = 0.0
    charge = 0.0
    currency = ""
    latest = ""
    usage_until: Optional[float] = None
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
        # Free-trial credits (PROMOTION) still mean we went past the free tier: count as a charge
        kept = r.get("credits_kept")
        charge += cost + (float(kept) if kept not in (None, "") else credits)
        currency = currency or str(r.get("currency") or "")
        latest = max(latest, str(r.get("exported") or ""))
        u = _parse_exported_until(r.get("usage_until"))
        if u is not None:
            usage_until = u if usage_until is None else max(usage_until, u)
    return {
        "month": {k: {**v, "amount": round(v["amount"])} for k, v in month.items()},
        "days": [{"day": d, **{k: round(v) for k, v in vals.items()}} for d, vals in sorted(days.items())],
        "net_cost": round(net, 2),
        "charge": round(charge, 2),
        "currency": currency,
        "exported_until": latest,
        "usage_until": usage_until,
    }


def places_charged(billing: Optional[dict[str, Any]]) -> bool:
    """True when this month's bill shows Places costing anything (incl. free-trial credit use)."""
    if not billing or billing.get("status") != "ok":
        return False
    value = billing.get("charge")
    if value is None:  # bill summarized by an older version
        value = billing.get("net_cost")
    try:
        return float(value or 0) > CHARGE_THRESHOLD
    except (TypeError, ValueError):
        return False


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
    out = {"status": "ok", **summarize(_rows(data)), "as_of": int(time.time()), "source": "bigquery"}
    try:  # all services: a failure here must not hide the Places check
        sresp = session.post(
            QUERY_URL.format(project=project),
            json={
                "query": build_services_query(project, config.BILLING_EXPORT_DATASET, month_start),
                "useLegacySql": False,
                "maximumBytesBilled": "104857600",
                "timeoutMs": 20000,
            },
            timeout=30,
        )
        sresp.raise_for_status()
        sdata = sresp.json()
        if sdata.get("jobComplete", True):
            out["services"] = summarize_services(_rows(sdata))
    except Exception as exc:
        logger.warning("Could not read per-service billing: %s", f"{type(exc).__name__}: {str(exc)[:200]}")
    return out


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
    if _cached is not None and config.FREE_TRIAL_ENDS:
        return {**_cached, "trial_ends": config.FREE_TRIAL_ENDS}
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

    Raising a counter to the bill is always done. Lowering it (the counter is ahead of the
    bill, e.g. a too-cautious seed) needs every guard in ``down_guards`` to pass; the
    per-document limits (clear gap, once a day, safety margin) are in
    shared_budget.calibrate_counter. Days before today count as settled then:
    ``month_count = billed_prior + max(today_counter, billed_today)`` plus the margin.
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
    blocked = down_guards(billing, dt)
    allow_down = not blocked

    days = billing.get("days") or []
    month_totals = billing.get("month") or {}
    adjusted: dict[str, dict[str, int]] = {}
    plans: dict[str, tuple[int, int, int]] = {}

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
        plans[sku] = (billed_prior, billed_today, billed_total)

    if allow_down:
        blocked += _monitoring_blocks(plans, shared_counter, today_str, month_str)
    allow_methods = {m for _l, m, _f in PLACES_SKUS.values()} - {b.split(":", 1)[1] for b in blocked if b.startswith("monitoring:")}
    if blocked:
        logger.info("Billing calibration: only raising counters (%s)", ", ".join(blocked))

    for sku, (billed_prior, billed_today, billed_total) in plans.items():
        res = shared_counter.calibrate(
            f"places_{sku}",
            day=today_str,
            month=month_str,
            billed_prior=billed_prior,
            billed_today=billed_today,
            billed_total=billed_total,
            allow_down=allow_down and PLACES_SKUS[sku][1] in allow_methods,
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
        logger.info("Auto-calibrated shared Places counters from BigQuery (blocked=%s): %s", blocked, adjusted)
    return adjusted


def down_guards(billing: dict[str, Any], dt: datetime) -> list[str]:
    """Reasons NOT to lower counters from this bill (empty list = lowering allowed)."""
    from backend.places_budget import PLACES_SKUS

    reasons = []
    if dt.day <= DOWN_SKIP_MONTH_DAYS:
        reasons.append("month_start")
    exported_ts = _parse_exported_until(billing.get("exported_until"))
    if exported_ts is None or dt.timestamp() - exported_ts > DOWN_MAX_EXPORT_AGE_HOURS * 3600:
        reasons.append("stale")
    covered = _parse_exported_until(billing.get("usage_until"))
    cutoff = dt.replace(hour=DOWN_COVERAGE_HOUR, minute=0, second=0, microsecond=0).timestamp()
    if covered is None or covered < cutoff or dt.timestamp() < cutoff:
        reasons.append("yesterday_not_settled")
    if any(k not in PLACES_SKUS and int((v or {}).get("amount") or 0) > 0 for k, v in (billing.get("month") or {}).items()):
        reasons.append("unknown_sku")
    if places_charged(billing):
        reasons.append("charged")
    return reasons


def _monitoring_blocks(plans: dict[str, tuple[int, int, int]], counter: Any, day: str, month: str) -> list[str]:
    """Per API method: lowering must not end below Google's own (Cloud Monitoring) count."""
    from backend.places_budget import PLACES_SKUS, places_budget

    out = []
    for method in {m for _l, m, _f in PLACES_SKUS.values()}:
        usage = places_budget.method_usage(method)
        if not usage:
            out.append(f"monitoring:{method}")
            continue
        est = 0
        for sku, (prior, today, _total) in plans.items():
            if PLACES_SKUS[sku][1] != method:
                continue
            doc = counter.read(f"places_{sku}") or {}
            cur_day = int(doc.get("day_count") or 0) if doc.get("day") == day and doc.get("month") == month else 0
            est += prior + max(cur_day, today)
        official = int(usage.get("month") or 0)
        if est < official - max(5, official * 0.05):
            out.append(f"monitoring:{method}")
    return out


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
        "charged": places_charged(billing),
        "exported_until": billing.get("exported_until"),
        "as_of": billing.get("as_of"),
    }
