"""TDX (Transport Data eXchange) OAuth2 and Metro LiveBoard service."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from backend.config import TDX_CLIENT_ID, TDX_CLIENT_SECRET, cache_store

logger = logging.getLogger(__name__)

TDX_TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TDX_METRO_LIVEBOARD_URL = "https://tdx.transportdata.tw/api/basic/v2/Rail/Metro/LiveBoard/{operator}"
TOKEN_CACHE_KEY = "tdx_access_token_v1"
LIVEBOARD_TTL_SECONDS = 20
STALE_FALLBACK_MAX_SECONDS = 180
RETRY_BACKOFF_SECONDS = 15


class TdxService:
    """Fetches TDX Metro LiveBoard data with 23h token caching, single-flight lock, and 429 fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._op_locks: dict[str, threading.Lock] = {}
        self._board_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._retry_after: dict[str, float] = {}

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

            resp = requests.post(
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
                token = self._get_access_token()
                url = TDX_METRO_LIVEBOARD_URL.format(operator=op)
                resp = requests.get(
                    url,
                    params={"$format": "JSON"},
                    headers={
                        "authorization": f"Bearer {token}",
                        "accept-encoding": "gzip",
                    },
                    timeout=12,
                )
                if resp.status_code == 401:
                    # Refresh token once on 401
                    cache_store.set(TOKEN_CACHE_KEY, "", 1)
                    token = self._get_access_token()
                    resp = requests.get(
                        url,
                        params={"$format": "JSON"},
                        headers={"authorization": f"Bearer {token}"},
                        timeout=12,
                    )
                resp.raise_for_status()
                data = resp.json()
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
