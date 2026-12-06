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
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Optional

import backend.config as config

logger = logging.getLogger(__name__)

COLLECTION = "shared_budgets"
CALL_TIMEOUT_SECONDS = 4.0
RETRY_AFTER_ERROR_SECONDS = 60.0
READ_CACHE_SECONDS = 30.0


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
        "month": month,
        "day": day,
        "month_count": month_count + used,
        "day_count": day_count + used,
        "hosts": hosts,
        "updated_at": int(time.time()),
    }
    return allowed, new_doc, bool(used or flush_month or flush_day or created)


class SharedCounter:
    def __init__(self) -> None:
        self._client: Any = None
        self._tried = False
        self._init_lock = threading.Lock()
        self._offline_until = 0.0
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
            return fut.result(timeout=CALL_TIMEOUT_SECONDS)
        except FutureTimeout as exc:
            raise TimeoutError("Firestore did not answer in time") from exc

    def _note_error(self, exc: Exception) -> None:
        self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        self._offline_until = time.time() + RETRY_AFTER_ERROR_SECONDS
        logger.warning("Shared Places counter offline for %ds: %s", RETRY_AFTER_ERROR_SECONDS, self._last_error)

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

    def read(self, key: str) -> Optional[dict[str, Any]]:
        """The shared counter document (cached for a short while), or None if unavailable."""
        hit = self._read_cache.get(key)
        if hit and time.time() - hit[0] < READ_CACHE_SECONDS:
            return hit[1]
        if not self.online():
            return hit[1] if hit else None
        client = self._client
        try:
            snap = self._run(lambda: client.collection(COLLECTION).document(key).get())
            doc = snap.to_dict() if snap.exists else None
        except Exception as exc:
            self._note_error(exc)
            return hit[1] if hit else None
        self._read_cache[key] = (time.time(), doc)
        return doc


shared_counter = SharedCounter()
