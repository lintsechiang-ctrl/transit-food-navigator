"""One Places counter shared by BOTH hosts, kept in Firestore, so they never need fixed shares.

Every Places call is reserved with a Firestore transaction on the SKU's document, so the
home PC and Cloud Run see exactly the same number at all times. When Firestore can't be
reached (no credentials on this machine, network down), ``consume`` returns None and the
caller falls back to this host's fixed share (places_budget.py), counted from the last
shared value it saw; those calls are added to the shared document once it is back.

Enabled automatically when google-cloud-firestore is installed and Google credentials are
found (Cloud Run: its service account; home PC: ``gcloud auth application-default login``).
Set SHARED_BUDGET=0 to turn it off.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Optional

import backend.config as config

logger = logging.getLogger(__name__)

COLLECTION = "shared_budgets"
CALL_TIMEOUT_SECONDS = 5.5
RETRY_AFTER_ERROR_SECONDS = 60.0
RETRY_AFTER_FIRST_ERROR_SECONDS = 8.0  # a single slow answer (cloud container just woke up)
READ_CACHE_SECONDS = 180.0
# Lowering a counter from the bill: only when it is clearly too high, keeping a safety margin
DOWN_MIN_DIFF = 5
DOWN_MIN_RATIO = 0.05
DOWN_MARGIN_MIN = 3
DOWN_MARGIN_RATIO = 0.02


def next_counter(
    doc: Optional[dict[str, Any]],
    calls: int,
    *,
    day: str,
    month: str,
    daily_limit: int,
    monthly_limit: int,
    flush_month: int = 0,
    flush_day: int = 0,
    seed_month: int = 0,
    seed_day: int = 0,
    host: str = "home",
) -> tuple[bool, dict[str, Any], bool]:
    """Pure update rule of a shared counter document: (allowed, new document, needs write)."""
    created = not doc or doc.get("month") != month
    if created:
        doc = {"month": month, "month_count": seed_month, "day": day, "day_count": seed_day, "hosts": {}}
    elif doc.get("day") != day:
        doc = {**doc, "day": day, "day_count": 0}
    month_count = max(0, int(doc.get("month_count") or 0) + flush_month)
    day_count = max(0, int(doc.get("day_count") or 0) + flush_day)
    allowed = day_count + calls <= daily_limit and month_count + calls <= monthly_limit
    used = calls if allowed else 0
    hosts = dict(doc.get("hosts") or {})
    mine = dict(hosts.get(host) or {})
    mine["month_count"] = max(0, int(mine.get("month_count") or 0) + flush_month + used)
    mine["updated_at"] = int(time.time())
    hosts[host] = mine
    new_doc = {
        # Keep the billing-calibration notes (e.g. the once-a-day downward limit) across calls
        **{k: v for k, v in doc.items() if k.startswith("calibrated")},
        "month": month,
        "day": day,
        "month_count": month_count + used,
        "day_count": day_count + used,
        "hosts": hosts,
        "updated_at": int(time.time()),
    }
    return allowed, new_doc, bool(used or flush_month or flush_day or created)


def calibrate_counter(
    doc: Optional[dict[str, Any]],
    *,
    day: str,
    month: str,
    billed_prior: int,
    billed_today: int,
    billed_total: int,
    allow_down: bool,
) -> tuple[dict[str, Any], bool]:
    """Pure rule for calibrating a shared counter from BigQuery official billing export.

    - ``billed_prior``: official billed calls for settled days strictly before ``day`` in ``month``.
    - ``billed_today``: official billed calls already exported for ``day``.
    - ``allow_down``: True only when the caller's billing-level guards all pass (see
      billing_export.calibrate_shared_counters). Even then the counter is lowered only when it is
      clearly too high (more than max(5, 5%)), at most once a day, and keeps a safety margin of
      max(3, 2%) above the bill. Otherwise only adjusts upward, so it never undercounts.
    Returns ``(new_doc, changed)``.
    """
    created = not doc or doc.get("month") != month
    if created:
        base: dict[str, Any] = {"month": month, "day": day, "month_count": 0, "day_count": 0, "hosts": {}}
    elif doc.get("day") != day:
        base = {**doc, "day": day, "day_count": 0}
    else:
        base = dict(doc)

    cur_month = max(0, int(base.get("month_count") or 0))
    cur_day = max(0, int(base.get("day_count") or 0))
    new_day = max(cur_day, max(0, int(billed_today)))
    # Billed days before today + today's live count is a lower bound of the truth: always safe
    settled = max(0, int(billed_prior)) + new_day
    new_month = max(cur_month, max(0, int(billed_total)), settled)
    lowered = False
    if allow_down and base.get("calibrated_down_day") != day:
        target = settled + max(DOWN_MARGIN_MIN, math.ceil(settled * DOWN_MARGIN_RATIO))
        if cur_month - target > max(DOWN_MIN_DIFF, cur_month * DOWN_MIN_RATIO):
            new_month = max(target, new_day)
            lowered = True

    changed = created or new_month != cur_month or new_day != cur_day
    if not changed:
        return base, False

    now_ts = int(time.time())
    new_doc = {
        **base,
        "month": month,
        "day": day,
        "month_count": new_month,
        "day_count": new_day,
        "updated_at": now_ts,
        "calibrated_at": now_ts,
        "calibrated_billed": max(0, int(billed_total)),
    }
    if lowered:
        new_doc["calibrated_down_day"] = day
        new_doc["calibrated_down_from"] = cur_month
    return new_doc, True


class SharedCounter:
    def __init__(self) -> None:
        self._client: Any = None
        self._tried = False
        self._init_lock = threading.Lock()
        self._offline_until = 0.0
        self._errors_in_a_row = 0
        self._last_error = ""
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="shared-budget")
        self._read_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}

    # ---- Setup ----
    def _wanted(self) -> bool:
        flag = os.getenv("SHARED_BUDGET", "auto").strip().lower()
        if flag in ("0", "false", "off", "no"):
            return False
        if os.getenv("TESTING") == "1" and flag != "1":
            return False
        return True

    def _get_client(self) -> Any:
        if self._client is not None or self._tried:
            return self._client
        with self._init_lock:
            if self._tried:
                return self._client
            self._tried = True
            if not self._wanted():
                return None
            try:
                import google.auth  # type: ignore
                from google.cloud import firestore  # type: ignore

                creds, project = google.auth.default(scopes=["https://www.googleapis.com/auth/datastore"])
                project = os.getenv("GOOGLE_CLOUD_PROJECT") or config.GCP_PROJECT_ID or project
                self._client = firestore.Client(project=project, credentials=creds)
                logger.info("Shared Places counter: Firestore project %s", project)
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                logger.info("Shared Places counter unavailable (%s); using this host's fixed share", self._last_error)
                self._client = None
        return self._client

    def configured(self) -> bool:
        """Credentials and library are present (it may still be temporarily offline)."""
        return self._get_client() is not None

    def online(self) -> bool:
        return self.configured() and time.time() >= self._offline_until

    def last_error(self) -> str:
        return self._last_error

    def client_and_runner(self) -> Optional[tuple[Any, Any]]:
        """(Firestore client, deadline runner) for other features (user sync), or None if offline.

        The runner raises on error/timeout; call ``note_error`` so everyone backs off together.
        """
        if not self.online():
            return None
        return self._client, self._run

    def note_error(self, exc: Exception) -> None:
        self._note_error(exc)

    def _run(self, fn: Any) -> Any:
        """Run a Firestore call with a hard deadline; raise on timeout or error."""
        fut = self._pool.submit(fn)
        try:
            result = fut.result(timeout=CALL_TIMEOUT_SECONDS)
            self._errors_in_a_row = 0
            return result
        except FutureTimeout as exc:
            raise TimeoutError("Firestore did not answer in time") from exc

    def _note_error(self, exc: Exception) -> None:
        self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        self._errors_in_a_row += 1
        wait = RETRY_AFTER_FIRST_ERROR_SECONDS if self._errors_in_a_row == 1 else RETRY_AFTER_ERROR_SECONDS
        self._offline_until = time.time() + wait
        logger.warning("Shared Places counter offline for %ds: %s", wait, self._last_error)

    # ---- Counting ----
    def consume(
        self,
        key: str,
        calls: int,
        *,
        day: str,
        month: str,
        daily_limit: int,
        monthly_limit: int,
        flush_month: int = 0,
        flush_day: int = 0,
        seed_month: int = 0,
        seed_day: int = 0,
    ) -> Optional[tuple[bool, dict[str, Any]]]:
        """Reserve ``calls`` on the shared counter: (allowed, counter after) or None if offline.

        ``flush_*`` are calls this host already made while offline; they are always added.
        ``seed_*`` start a counter that doesn't exist yet this month (usage before it existed).
        """
        if not self.online():
            return None
        client = self._client
        from google.cloud import firestore  # type: ignore

        ref = client.collection(COLLECTION).document(key)
        host = config.HOST_ROLE

        @firestore.transactional
        def _txn(transaction: Any) -> tuple[bool, dict[str, Any]]:
            snap = ref.get(transaction=transaction)
            allowed, new_doc, write = next_counter(
                snap.to_dict() if snap.exists else None,
                calls,
                day=day,
                month=month,
                daily_limit=daily_limit,
                monthly_limit=monthly_limit,
                flush_month=flush_month,
                flush_day=flush_day,
                seed_month=seed_month,
                seed_day=seed_day,
                host=host,
            )
            if write:
                transaction.set(ref, new_doc)
            return allowed, new_doc

        try:
            allowed, doc = self._run(lambda: _txn(client.transaction()))
        except Exception as exc:
            self._note_error(exc)
            return None
        self._read_cache[key] = (time.time(), doc)
        return allowed, doc

    def read_many(self, keys: list[str]) -> dict[str, Optional[dict[str, Any]]]:
        """Batch-fetch missing/stale shared counter docs via Firestore get_all()."""
        now = time.time()
        out: dict[str, Optional[dict[str, Any]]] = {}
        missing: list[str] = []
        for k in keys:
            hit = self._read_cache.get(k)
            if hit and now - hit[0] < READ_CACHE_SECONDS:
                out[k] = hit[1]
            else:
                missing.append(k)
        if not missing:
            return out
        if not self.online():
            for k in missing:
                hit = self._read_cache.get(k)
                out[k] = hit[1] if hit else None
            return out
        client = self._client
        refs = [client.collection(COLLECTION).document(k) for k in missing]
        try:
            snaps = self._run(lambda: list(client.get_all(refs, timeout=5.0)))
            by_id = {s.id: (s.to_dict() if s.exists else None) for s in snaps}
            ts = time.time()
            for k in missing:
                doc = by_id.get(k)
                self._read_cache[k] = (ts, doc)
                out[k] = doc
        except Exception as exc:
            self._note_error(exc)
            for k in missing:
                hit = self._read_cache.get(k)
                out[k] = hit[1] if hit else None
        return out

    def read(self, key: str) -> Optional[dict[str, Any]]:
        """The shared counter document (cached for a short while), or None if unavailable."""
        hit = self._read_cache.get(key)
        if hit and time.time() - hit[0] < READ_CACHE_SECONDS:
            return hit[1]
        if not self.online():
            return hit[1] if hit else None
        client = self._client
        try:
            snap = self._run(lambda: client.collection(COLLECTION).document(key).get(timeout=5.0))
            doc = snap.to_dict() if snap.exists else None
        except Exception as exc:
            self._note_error(exc)
            return hit[1] if hit else None
        self._read_cache[key] = (time.time(), doc)
        return doc

    def calibrate(
        self,
        key: str,
        *,
        day: str,
        month: str,
        billed_prior: int,
        billed_today: int,
        billed_total: int,
        allow_down: bool,
    ) -> Optional[tuple[dict[str, Any], bool]]:
        """Transactionally calibrate a shared counter from BigQuery billing export."""
        if not self.online():
            return None
        client = self._client
        from google.cloud import firestore  # type: ignore

        ref = client.collection(COLLECTION).document(key)

        @firestore.transactional
        def _txn(transaction: Any) -> tuple[dict[str, Any], bool]:
            snap = ref.get(transaction=transaction)
            new_doc, changed = calibrate_counter(
                snap.to_dict() if snap.exists else None,
                day=day,
                month=month,
                billed_prior=billed_prior,
                billed_today=billed_today,
                billed_total=billed_total,
                allow_down=allow_down,
            )
            if changed:
                transaction.set(ref, new_doc)
            return new_doc, changed

        try:
            doc, changed = self._run(lambda: _txn(client.transaction()))
        except Exception as exc:
            self._note_error(exc)
            return None
        self._read_cache[key] = (time.time(), doc)
        return doc, changed


shared_counter = SharedCounter()
