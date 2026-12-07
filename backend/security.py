"""Security helpers: constant-time PIN check, place_id validation, and rate limiting."""

from __future__ import annotations

import hmac
import re
import threading
import time
from collections import deque
from typing import Any

import backend.config as config

PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,200}$")


def is_valid_place_id(place_id: Any) -> bool:
    """Allow only safe Google Place ID characters."""
    if not isinstance(place_id, str):
        return False
    return bool(PLACE_ID_RE.match(place_id.strip()))


def verify_pin_constant_time(provided: str, expected: str) -> bool:
    """Compare access PINs using constant-time hmac.compare_digest."""
    if not expected:
        return True
    if not isinstance(provided, str):
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def get_client_ip(req: Any, trusted_proxy_hops: int | None = None) -> str:
    """Extract trusted client IP from the right side of X-Forwarded-For or remote_addr."""
    hops = config.TRUSTED_PROXY_HOPS if trusted_proxy_hops is None else max(0, int(trusted_proxy_hops))
    if hops > 0:
        xff = (req.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                idx = max(0, len(parts) - hops)
                return parts[idx]
    return (req.remote_addr or "unknown").strip()


MAX_LIMITER_BUCKETS = 4096


_PROTECTED_LIMITER_BUCKETS = frozenset({"pin_fail", "pin_fail_global"})


class RateLimiter:
    """Thread-safe sliding-window in-memory rate limiter & failure blocker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], deque[float]] = {}
        self._op_count = 0

    def _maybe_prune_locked(self, now: float) -> None:
        self._op_count += 1
        if len(self._events) <= MAX_LIMITER_BUCKETS and self._op_count % 256 != 0:
            return
        empty_keys = [
            k for k, q in self._events.items()
            if k[0] not in _PROTECTED_LIMITER_BUCKETS and (not q or (now - q[-1]) > 86400)
        ]
        for k in empty_keys:
            self._events.pop(k, None)
        if len(self._events) > MAX_LIMITER_BUCKETS:
            evictable = [
                (k, q) for k, q in self._events.items() if k[0] not in _PROTECTED_LIMITER_BUCKETS
            ]
            oldest = sorted(evictable, key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            to_drop = min(len(oldest), len(self._events) - MAX_LIMITER_BUCKETS // 2)
            for k, _ in oldest[:to_drop]:
                self._events.pop(k, None)

    def allow(self, bucket: str, key: str, limit: int, window_sec: int) -> bool:
        """Record an event if under limit; return False when limit is exceeded."""
        now = time.monotonic()
        cutoff = now - window_sec
        k = (bucket, key)
        with self._lock:
            self._maybe_prune_locked(now)
            q = self._events.setdefault(k, deque())
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def is_blocked(self, bucket: str, key: str, limit: int, window_sec: int) -> bool:
        """Check whether failure count in the window has reached limit."""
        now = time.monotonic()
        cutoff = now - window_sec
        k = (bucket, key)
        with self._lock:
            q = self._events.get(k)
            if not q:
                return False
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                self._events.pop(k, None)
                return False
            return len(q) >= limit

    def record_failure(self, bucket: str, key: str, window_sec: int) -> None:
        now = time.monotonic()
        cutoff = now - window_sec
        k = (bucket, key)
        with self._lock:
            self._maybe_prune_locked(now)
            q = self._events.setdefault(k, deque())
            while q and q[0] < cutoff:
                q.popleft()
            q.append(now)

    def clear(self, bucket: str, key: str) -> None:
        with self._lock:
            self._events.pop((bucket, key), None)


rate_limiter = RateLimiter()
