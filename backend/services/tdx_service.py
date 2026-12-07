"""TDX (Transport Data eXchange) OAuth2 and Metro LiveBoard service."""

from __future__ import annotations

from collections import deque
import logging
import threading
import time
from typing import Any, Optional

import requests

from backend.config import TDX_CLIENT_ID, TDX_CLIENT_SECRET, cache_store
from backend.http_client import pooled_get, pooled_post

logger = logging.getLogger(__name__)

TDX_TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TDX_METRO_LIVEBOARD_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/Metro/LiveBoard/{operator}"
TOKEN_CACHE_KEY = "tdx_access_token_v1"
LIVEBOARD_TTL_SECONDS = 25
STALE_FALLBACK_MAX_SECONDS = 300
RETRY_BACKOFF_SECONDS = 15
MIN_REQUEST_SPACING_SECONDS = 0.8
RATE_LIMIT_WINDOW_SECONDS = 61.0
RATE_LIMIT_MAX_PER_MIN = 5


class TdxRateLimitError(RuntimeError):
    """Raised when TDX rate limit (5 req/min) is exceeded or returns HTTP 429."""


class TdxService:
    """Fetches TDX data with 23h token caching, shared 5/min sliding-window throttle, single-flight lock, and 429 fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._throttle_cond = threading.Condition()
        self._req_timestamps: deque[float] = deque()
        self._last_req_at: float = 0.0
        self._global_backoff_until: float = 0.0
        self._high_priority_waiters: int = 0
        self._op_locks: dict[str, threading.Lock] = {}
        self._board_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._retry_after: dict[str, float] = {}

    def remaining_quota_in_window(self) -> int:
        """Return how many TDX request slots remain in the current 60s sliding window."""
        now = time.monotonic()
        with self._throttle_cond:
            while self._req_timestamps and (now - self._req_timestamps[0]) >= RATE_LIMIT_WINDOW_SECONDS:
                self._req_timestamps.popleft()
            if now < self._global_backoff_until:
                return 0
            return max(0, RATE_LIMIT_MAX_PER_MIN - len(self._req_timestamps))

    def _acquire_slot(self, *, priority: int = 1, max_wait: float = 14.0) -> None:
        """Reserve a request slot within the shared 5 req/min sliding window.

        priority=0 (live bus ETA / MRT liveboard) goes ahead of priority=1 (static/fare lookups).
        Raises TdxRateLimitError if waiting would exceed max_wait.
        """
        deadline = time.monotonic() + max(0.0, float(max_wait))
        is_high = priority <= 0
        with self._throttle_cond:
            if is_high:
                self._high_priority_waiters += 1
            try:
                while True:
                    now = time.monotonic()
                    while self._req_timestamps and (now - self._req_timestamps[0]) >= RATE_LIMIT_WINDOW_SECONDS:
                        self._req_timestamps.popleft()

                    wait_for = 0.0
                    if now < self._global_backoff_until:
                        wait_for = max(wait_for, self._global_backoff_until - now)
                    if len(self._req_timestamps) >= RATE_LIMIT_MAX_PER_MIN:
                        wait_for = max(wait_for, (self._req_timestamps[0] + RATE_LIMIT_WINDOW_SECONDS) - now)
                    spacing = MIN_REQUEST_SPACING_SECONDS - (now - self._last_req_at)
                    if spacing > 0:
                        wait_for = max(wait_for, spacing)
                    # Yield to high-priority live ETA / MRT callers when slots are scarce
                    if not is_high and self._high_priority_waiters > 0 and len(self._req_timestamps) >= RATE_LIMIT_MAX_PER_MIN - 1:
                        wait_for = max(wait_for, 0.5)

                    if wait_for <= 0.0:
                        self._req_timestamps.append(now)
                        self._last_req_at = now
                        return

                    remaining = deadline - now
                    if wait_for > remaining:
                        raise TdxRateLimitError("查詢太頻繁，稍等一下（TDX 每分鐘上限 5 次）")
                    self._throttle_cond.wait(timeout=min(wait_for, 1.0))
            finally:
                if is_high:
                    self._high_priority_waiters -= 1
                self._throttle_cond.notify_all()

    def request_json(
        self,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        timeout: int = 15,
        priority: int = 1,
        max_wait: float = 14.0,
    ) -> Any:
        """Shared throttled TDX GET with priority queueing, 401 refresh, and 429 backoff."""
        if not self.is_configured:
            raise RuntimeError("尚未設定 TDX 憑證")
        token = self._get_access_token()
        req_params = {"$format": "JSON", **(params or {})}

        for attempt in range(2):
            self._acquire_slot(priority=priority, max_wait=max_wait if attempt == 0 else min(max_wait, 3.0))
            hdr = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
            }
            resp = pooled_get(requests, url, params=req_params, headers=hdr, timeout=timeout)
            if resp.status_code == 401 and attempt == 0:
                cache_store.set(TOKEN_CACHE_KEY, "", 1)
                token = self._get_access_token()
                continue
            if resp.status_code == 429:
                retry_hdr = resp.headers.get("Retry-After")
                try:
                    backoff = max(3.0, min(20.0, float(retry_hdr))) if retry_hdr else 12.0
                except (TypeError, ValueError):
                    backoff = 12.0
                with self._throttle_cond:
                    self._global_backoff_until = max(self._global_backoff_until, time.monotonic() + backoff)
                raise TdxRateLimitError("查詢太頻繁，稍等一下（TDX 每分鐘上限 5 次）")
            resp.raise_for_status()
            return resp.json()
        raise TdxRateLimitError("查詢太頻繁，稍等一下（TDX 每分鐘上限 5 次）")

    @property
    def is_configured(self) -> bool:
        return bool(TDX_CLIENT_ID and TDX_CLIENT_SECRET)

    def _get_access_token(self) -> str:
        cached = cache_store.get(TOKEN_CACHE_KEY)
        if isinstance(cached, str) and cached:
            return cached

        with self._lock:
            cached = cache_store.get(TOKEN_CACHE_KEY)
            if isinstance(cached, str) and cached:
                return cached

            resp = pooled_post(
                requests,
                TDX_TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": TDX_CLIENT_ID,
                    "client_secret": TDX_CLIENT_SECRET,
                },
                headers={"content-type": "application/x-www-form-urlencoded"},
                timeout=12,
            )
            resp.raise_for_status()
            payload = resp.json()
            token = payload.get("access_token", "")
            expires_in = int(payload.get("expires_in", 86400))
            if not token:
                raise RuntimeError("TDX returned empty access_token")
            ttl = max(300, min(expires_in - 600, 23 * 3600))
            cache_store.set(TOKEN_CACHE_KEY, token, ttl)
            return token

    def get_metro_liveboard(self, operator: str) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []

        op = operator.upper().strip()
        now = time.time()
        with self._lock:
            hit = self._board_cache.get(op)
            retry_until = self._retry_after.get(op, 0.0)
            if hit is not None and (
                (now - hit[0]) < LIVEBOARD_TTL_SECONDS
                or (now < retry_until and (now - hit[0]) < STALE_FALLBACK_MAX_SECONDS)
            ):
                return hit[1]
            op_lock = self._op_locks.setdefault(op, threading.Lock())

        with op_lock:
            now = time.time()
            with self._lock:
                hit = self._board_cache.get(op)
                retry_until = self._retry_after.get(op, 0.0)
                if hit is not None and (
                    (now - hit[0]) < LIVEBOARD_TTL_SECONDS
                    or (now < retry_until and (now - hit[0]) < STALE_FALLBACK_MAX_SECONDS)
                ):
                    return hit[1]

            try:
                url = TDX_METRO_LIVEBOARD_URL.format(operator=op)
                data = self.request_json(url, timeout=12, priority=0, max_wait=6.0)
                if not isinstance(data, list):
                    data = []
            except Exception:
                with self._lock:
                    stale = self._board_cache.get(op)
                    if stale is not None and (time.time() - stale[0]) < STALE_FALLBACK_MAX_SECONDS:
                        self._retry_after[op] = time.time() + RETRY_BACKOFF_SECONDS
                        logger.warning("TDX LiveBoard %s failed; serving stale cache for %ss", op, RETRY_BACKOFF_SECONDS)
                        return stale[1]
                raise

            with self._lock:
                self._board_cache[op] = (time.time(), data)
                self._retry_after.pop(op, None)
            return data


tdx_service = TdxService()
