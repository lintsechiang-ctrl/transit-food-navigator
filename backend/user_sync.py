"""Google sign-in and syncing personal data (favourites, eaten history, notes…) across devices.

Login: the page gets a Google ID token ("Sign in with Google"), the backend checks it once and
hands out its own signed session (``AUTH_SESSION_SECRET``, same on both hosts), so the page
never has to ask Google again for months.

Data: one Firestore document per Google account (collection ``user_data``, id = Google ``sub``),
holding ``{storage key: {item id: {"t": ms, "v": value or None}}}`` as a JSON string. Each item
carries the time it last changed; ``v: None`` marks a deletion (kept for a while so a deleted
favourite doesn't come back from another device). Merging keeps the newer side of each item, so
two devices can change different items at the same time without losing anything.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional

import backend.config as config
from backend.shared_budget import shared_counter

logger = logging.getLogger(__name__)

COLLECTION = "user_data"
SESSION_DAYS = 180
# localStorage keys the app may sync (theme / map layer stay per device)
SYNC_KEYS = frozenset(
    {
        "twtf_commutes",
        "twtf_my_places",
        "twtf_fav_routes",
        "twtf_fav_stops",
        "twtf_food_favorites",
        "twtf_food_eaten",
        "twtf_food_notes",
        "twtf_food_hide_extra",
    }
)
MAX_ITEMS_PER_KEY = 400
MAX_ID_CHARS = 300
MAX_DOC_BYTES = 600_000  # Firestore allows ~1 MiB per document
TOMBSTONE_DAYS = 120
FUTURE_SLACK_MS = 5 * 60 * 1000
CLOCK_SKEW_SECONDS = 60


class SyncError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ---- Sessions ----
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(payload: str) -> str:
    return _b64(hmac.new(config.AUTH_SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).digest())


def make_session(user: dict[str, Any], now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    body = {"sub": user["sub"], "email": user.get("email", ""), "exp": int(now + SESSION_DAYS * 86400)}
    payload = _b64(json.dumps(body, separators=(",", ":")).encode())
    return f"{payload}.{_mac(payload)}"


def read_session(token: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The session's user ({sub, email, exp}) if the signature is ours and it hasn't expired."""
    if not config.AUTH_SESSION_SECRET or not token or token.count(".") != 1 or len(token) > 1000:
        return None
    payload, sig = token.split(".")
    if not hmac.compare_digest(sig.encode(), _mac(payload).encode()):
        return None
    try:
        body = json.loads(_unb64(payload))
    except (ValueError, json.JSONDecodeError):
        return None
    now = time.time() if now is None else now
    if not isinstance(body, dict) or not body.get("sub") or int(body.get("exp") or 0) < now:
        return None
    if config.ALLOWED_LOGIN_EMAILS and str(body.get("email", "")).lower() not in config.ALLOWED_LOGIN_EMAILS:
        return None  # allowlist tightened after this session was issued
    return body


def verify_google_credential(credential: str) -> dict[str, Any]:
    """Check a Google ID token from "Sign in with Google"; return {sub, email, name, picture}."""
    if not (config.GOOGLE_OAUTH_CLIENT_ID and config.AUTH_SESSION_SECRET):
        raise SyncError("這台主機還沒設定 Google 登入", 503)
    if not credential or len(credential) > 4096:
        raise SyncError("登入資料不正確")
    from google.auth.transport.requests import Request  # type: ignore
    from google.oauth2 import id_token  # type: ignore

    try:
        # Allow a minute of clock difference: the home PC's clock may be a few seconds behind
        # Google's, and a token is otherwise refused as "used too early" right after sign-in.
        info = id_token.verify_oauth2_token(
            credential, Request(), config.GOOGLE_OAUTH_CLIENT_ID, clock_skew_in_seconds=CLOCK_SKEW_SECONDS
        )
    except Exception as exc:  # expired, wrong audience, bad signature, network…
        logger.info("Google sign-in rejected: %s", str(exc)[:160])
        raise SyncError("Google 登入驗證失敗，請再試一次", 401) from exc
    email = str(info.get("email") or "").lower()
    if not info.get("sub") or not info.get("email_verified"):
        raise SyncError("這個 Google 帳號的 email 尚未驗證", 401)
    if config.ALLOWED_LOGIN_EMAILS and email not in config.ALLOWED_LOGIN_EMAILS:
        raise SyncError("這個 Google 帳號沒有使用權限", 403)
    return {
        "sub": str(info["sub"]),
        "email": email,
        "name": str(info.get("name") or ""),
        "picture": str(info.get("picture") or ""),
    }


# ---- Merging (pure) ----
def clean_changes(changes: Any, now_ms: int) -> dict[str, dict[str, dict[str, Any]]]:
    """Validate what a device sent: known keys only, sane ids, no timestamps from the future."""
    if changes is None:
        return {}
    if not isinstance(changes, dict):
        raise SyncError("同步資料格式不正確")
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for key, items in changes.items():
        if key not in SYNC_KEYS:
            continue
        if not isinstance(items, dict) or len(items) > MAX_ITEMS_PER_KEY:
            raise SyncError("同步資料格式不正確")
        cleaned: dict[str, dict[str, Any]] = {}
        for item_id, entry in items.items():
            if not isinstance(item_id, str) or not item_id or len(item_id) > MAX_ID_CHARS or not isinstance(entry, dict):
                raise SyncError("同步資料格式不正確")
            try:
                t = int(entry.get("t") or 0)
            except (TypeError, ValueError):
                raise SyncError("同步資料格式不正確") from None
            cleaned[item_id] = {"t": max(0, min(t, now_ms + FUTURE_SLACK_MS)), "v": entry.get("v")}
        if cleaned:
            out[key] = cleaned
    return out


def merge_items(
    stored: dict[str, dict[str, dict[str, Any]]],
    changes: dict[str, dict[str, dict[str, Any]]],
    now_ms: int,
) -> tuple[dict[str, dict[str, dict[str, Any]]], bool]:
    """Newer side wins per item. Returns (merged, changed). Old deletion marks are dropped."""
    merged = {k: dict(v) for k, v in (stored or {}).items() if k in SYNC_KEYS and isinstance(v, dict)}
    changed = False
    for key, items in changes.items():
        bucket = merged.setdefault(key, {})
        for item_id, entry in items.items():
            old = bucket.get(item_id)
            if old is None or entry["t"] > int(old.get("t") or 0):
                if old is None and entry["v"] is None:
                    continue  # deleting something the server never had
                bucket[item_id] = entry
                changed = True
    cutoff = now_ms - TOMBSTONE_DAYS * 86400 * 1000
    for key, bucket in merged.items():
        for item_id in [i for i, e in bucket.items() if e.get("v") is None and int(e.get("t") or 0) < cutoff]:
            del bucket[item_id]
            changed = True
        if len(bucket) > MAX_ITEMS_PER_KEY:
            for item_id in sorted(bucket, key=lambda i: int(bucket[i].get("t") or 0))[: len(bucket) - MAX_ITEMS_PER_KEY]:
                del bucket[item_id]
            changed = True
    merged = {k: v for k, v in merged.items() if v}
    return merged, changed


# ---- Storage ----
class UserStore:
    """Firestore-backed store (shares the shared-counter client and its offline back-off)."""

    def sync(self, sub: str, changes: dict[str, dict[str, dict[str, Any]]], now_ms: int) -> dict[str, Any]:
        got = shared_counter.client_and_runner()
        if got is None:
            raise SyncError("雲端資料庫暫時連不上，資料先存在這支手機，稍後會自動同步", 503)
        client, run = got
        from google.cloud import firestore  # type: ignore

        ref = client.collection(COLLECTION).document(sub)

        @firestore.transactional
        def _txn(transaction: Any) -> dict[str, Any]:
            snap = ref.get(transaction=transaction)
            doc = snap.to_dict() if snap.exists else {}
            try:
                stored = json.loads(doc.get("data") or "{}")
            except json.JSONDecodeError:
                stored = {}
            merged, changed = merge_items(stored, changes, now_ms)
            if changed:
                data = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
                if len(data.encode()) > MAX_DOC_BYTES:
                    raise SyncError("同步資料太大，請先刪掉一些舊的吃過紀錄或筆記", 413)
                transaction.set(ref, {"data": data, "updated_at": int(now_ms / 1000)})
            return merged

        try:
            return run(lambda: _txn(client.transaction()))
        except SyncError:
            raise
        except Exception as exc:
            shared_counter.note_error(exc)
            raise SyncError("雲端資料庫暫時連不上，資料先存在這支手機，稍後會自動同步", 503) from exc


store = UserStore()
