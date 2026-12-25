"""Real-time Bus Boarding & Exact-Plate Alighting Alerts with W3C Web Push (RFC 8291/8292)."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import requests

from backend.config import cache_store
from backend.http_client import pooled_post
from backend.services.bus_service import bus_service

TAIPEI_TZ = timezone(timedelta(hours=8))

logger = logging.getLogger(__name__)

VAPID_CACHE_KEY = "vapid_keys:v1"
VAPID_TTL_SECONDS = 10 * 365 * 86400
ALERTS_STATE_KEY = "alerts_state:v1"
ALERTS_STATE_TTL = 4 * 3600
MAX_ALERTS_TOTAL = 80
MONITOR_INTERVAL_SECONDS = 8.0
MONITOR_IDLE_SECONDS = 20.0
# An urgent notification is pushed again until the user acknowledges it (one buzz is easy to miss)
REPEAT_SECONDS = 20.0
REPEAT_TIMES = 2
PUSH_RETRY_SECONDS = 5.0
# Tell the user when the bus (or the whole feed) has been missing this long, instead of staying silent
SIGNAL_LOST_SECONDS = 90.0
FEED_STALE_SECONDS = 120.0
BOARD_URGENT_SECONDS = 180
# Bus GPS records are ~20 s old when we read them (p90 ~85 s, measured 2026-12-24): assume the bus
# kept moving at city speed since then, capped so a stale record cannot fire the alarm far too early.
BUS_SPEED_MPS = 5.0
MAX_AGE_COMPENSATION_S = 60.0

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    HAS_CRYPTO = True
except Exception:  # pragma: no cover
    HAS_CRYPTO = False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


_ALLOWED_PUSH_SUFFIXES = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    ".push.apple.com",
    "push.apple.com",
    ".notify.windows.com",
    "notify.windows.com",
)


def _is_safe_push_endpoint(endpoint: str) -> bool:
    """Restrict Web Push delivery to standard HTTPS push services and block SSRF/private IPs."""
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except Exception:
        return False
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        return False
    host = parsed.hostname.lower().rstrip(".")
    # Reject raw IP addresses
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if not any(host == s.lstrip(".") or (s.startswith(".") and host.endswith(s)) for s in _ALLOWED_PUSH_SUFFIXES):
        return False
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0].split("%")[0]
            ip = ipaddress.ip_address(addr)
            if not ip.is_global:
                return False
    except OSError:
        return False
    return True


class WebPushSender:
    """Self-contained RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256) Web Push sender."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._priv_key: Any = None
        self._pub_b64: str = ""

    def ensure_keys(self) -> str:
        if not HAS_CRYPTO:
            return ""
        if self._pub_b64 and self._priv_key is not None:
            return self._pub_b64

        with self._lock:
            if self._pub_b64 and self._priv_key is not None:
                return self._pub_b64

            saved = cache_store.get(VAPID_CACHE_KEY)
            if isinstance(saved, dict) and saved.get("priv_pem") and saved.get("pub_b64"):
                try:
                    self._priv_key = serialization.load_pem_private_key(
                        saved["priv_pem"].encode("ascii"), password=None
                    )
                    self._pub_b64 = str(saved["pub_b64"])
                    return self._pub_b64
                except Exception:
                    logger.warning("Regenerating invalid cached VAPID keypair")

            priv = ec.generate_private_key(ec.SECP256R1())
            pub_bytes = priv.public_key().public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            priv_pem = priv.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode("ascii")
            pub_b64 = _b64url_encode(pub_bytes)
            cache_store.set(VAPID_CACHE_KEY, {"priv_pem": priv_pem, "pub_b64": pub_b64}, VAPID_TTL_SECONDS)
            self._priv_key = priv
            self._pub_b64 = pub_b64
            return self._pub_b64

    def _build_vapid_auth(self, endpoint: str) -> str:
        parsed = urlparse(endpoint)
        aud = f"{parsed.scheme}://{parsed.netloc}"
        header_b64 = _b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        claims = {
            "aud": aud,
            "exp": int(time.time()) + 12 * 3600,
            "sub": "mailto:alerts@tw-transit-food.local",
        }
        claims_b64 = _b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
        signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
        der_sig = self._priv_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der_sig)
        raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        jwt_token = f"{header_b64}.{claims_b64}.{_b64url_encode(raw_sig)}"
        return f"vapid t={jwt_token}, k={self._pub_b64}"

    @staticmethod
    def encrypt_aes128gcm(plaintext: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
        ua_pub_bytes = _b64url_decode(p256dh_b64)
        auth_secret = _b64url_decode(auth_b64)
        ua_pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)

        as_priv = ec.generate_private_key(ec.SECP256R1())
        as_pub_bytes = as_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        shared_secret = as_priv.exchange(ec.ECDH(), ua_pub_key)
        salt = os.urandom(16)

        ikm_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
        ikm = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=auth_secret,
            info=ikm_info,
        ).derive(shared_secret)

        cek = HKDF(
            algorithm=hashes.SHA256(),
            length=16,
            salt=salt,
            info=b"Content-Encoding: aes128gcm\x00",
        ).derive(ikm)
        nonce = HKDF(
            algorithm=hashes.SHA256(),
            length=12,
            salt=salt,
            info=b"Content-Encoding: nonce\x00",
        ).derive(ikm)

        padded = plaintext + b"\x02"
        ciphertext = AESGCM(cek).encrypt(nonce, padded, None)
        header = salt + struct.pack(">I", 4096) + bytes([len(as_pub_bytes)]) + as_pub_bytes
        return header + ciphertext

    def send(self, subscription: Optional[dict[str, Any]], payload: dict[str, Any]) -> bool:
        return self.deliver(subscription, payload) == "ok"

    def deliver(self, subscription: Optional[dict[str, Any]], payload: dict[str, Any]) -> str:
        """Push once. "ok" / "failed" (worth retrying) / "gone" (subscription dead) / "none" (cannot push)."""
        result = self.deliver_detail(subscription, payload)
        return "failed" if result == "rejected" else result

    def deliver_detail(self, subscription: Optional[dict[str, Any]], payload: dict[str, Any]) -> str:
        """Like deliver(), plus "rejected": the subscription was made with another server key."""
        if not HAS_CRYPTO or not subscription or not isinstance(subscription, dict):
            return "none"
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys") or {}
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        if not (endpoint.startswith("https://") and p256dh and auth) or not _is_safe_push_endpoint(endpoint):
            return "failed"
        pub = self.ensure_keys()
        if not pub:
            return "none"
        try:
            raw_json = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            body = self.encrypt_aes128gcm(raw_json, p256dh, auth)
            headers = {
                "Content-Type": "application/octet-stream",
                "Content-Encoding": "aes128gcm",
                "TTL": "180",
                "Urgency": "high",
                "Authorization": self._build_vapid_auth(endpoint),
            }
            resp = pooled_post(requests, endpoint, data=body, headers=headers, timeout=10, allow_redirects=False)
            if 200 <= resp.status_code < 300:
                return "ok"
            logger.warning("Web Push rejected: HTTP %s from %s", resp.status_code, urlparse(endpoint).hostname)
            if resp.status_code in (401, 403):
                return "rejected"
            return "gone" if resp.status_code in (404, 410) else "failed"
        except Exception:
            logger.warning("Web Push delivery failed", exc_info=True)
            return "failed"


class AlertService:
    """Manages active boarding & exact-bus-plate alighting alerts with background polling."""

    def __init__(self, *, load_persisted: Optional[bool] = None) -> None:
        self._lock = threading.Lock()
        self._eval_lock = threading.Lock()
        self._alerts: dict[str, dict[str, Any]] = {}
        self._last_eval_at: float = 0.0
        self._worker_started = False
        self._force_persist = bool(load_persisted)
        self.webpush = WebPushSender()
        should_load = load_persisted if load_persisted is not None else (os.getenv("TESTING") != "1")
        if should_load:
            self._load_persisted()

    def _should_persist(self) -> bool:
        return self._force_persist or os.getenv("TESTING") != "1"

    @staticmethod
    def _serialize_alert(a: dict[str, Any]) -> dict[str, Any]:
        out = dict(a)
        if isinstance(out.get("notified_tokens"), set):
            out["notified_tokens"] = list(out["notified_tokens"])
        return out

    @staticmethod
    def _deserialize_alert(raw: dict[str, Any]) -> dict[str, Any]:
        out = dict(raw)
        if out.get("kind") in ("board", "board_stop"):
            out["notified_tokens"] = set(out.get("notified_tokens") or [])
        return out

    def _save_persisted_locked(self) -> None:
        if not self._should_persist():
            return
        now = time.time()
        payload = [
            self._serialize_alert(a)
            for a in self._alerts.values()
            if not a.get("completed") and a.get("expires_at", 0) > now
        ]
        try:
            cache_store.set(ALERTS_STATE_KEY, payload, ALERTS_STATE_TTL)
        except Exception:
            logger.debug("Could not persist active alerts", exc_info=True)

    def _load_persisted(self) -> None:
        try:
            saved = cache_store.get(ALERTS_STATE_KEY)
        except Exception:
            return
        if not isinstance(saved, list):
            return
        now = time.time()
        loaded = 0
        with self._lock:
            for item in saved:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if item.get("completed") or float(item.get("expires_at", 0)) <= now:
                    continue
                self._alerts[item["id"]] = self._deserialize_alert(item)
                loaded += 1
        if loaded:
            self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker_started:
            return
        with self._lock:
            if self._worker_started:
                return
            self._worker_started = True
            threading.Thread(target=self._loop, daemon=True, name="alert-monitor").start()

    def _loop(self) -> None:
        while True:
            active = self.has_active_alerts()
            bus_service.set_fast_polling(active)
            time.sleep(MONITOR_INTERVAL_SECONDS if active else MONITOR_IDLE_SECONDS)
            try:
                if self.has_active_alerts():
                    bus_service.set_fast_polling(True)
                    self.evaluate_all()
                else:
                    bus_service.set_fast_polling(False)
            except Exception:
                logger.warning("Alert background monitor tick error", exc_info=True)

    def has_active_alerts(self) -> bool:
        now = time.time()
        with self._lock:
            return any(
                a.get("repeat") or (not a["completed"] and a["expires_at"] > now) for a in self._alerts.values()
            )

    def _prune_locked(self, now: float) -> None:
        stale_ids = [
            aid
            for aid, a in self._alerts.items()
            if now > a["expires_at"] + 600 or (a["completed"] and now - a.get("completed_at", now) > 300)
        ]
        for aid in stale_ids:
            self._alerts.pop(aid, None)
        if len(self._alerts) > MAX_ALERTS_TOTAL:
            oldest = sorted(self._alerts.items(), key=lambda kv: kv[1]["created_at"])[
                : len(self._alerts) - MAX_ALERTS_TOTAL
            ]
            for aid, _ in oldest:
                self._alerts.pop(aid, None)

    def _eval_and_save_new_alert(self, alert: dict[str, Any]) -> None:
        self._ensure_worker()
        with self._eval_lock:
            self._eval_one(alert)
        with self._lock:
            self._save_persisted_locked()
        if alert.get("subscription"):
            # Proves to the user (and to the open page, via the service worker) that pushes arrive with sound
            threading.Thread(
                target=self._push,
                args=(
                    alert,
                    {
                        "title": "🔔 提醒已開啟",
                        "body": "有聽到這個通知的聲音，縮小或鎖定手機後才提醒得到你。",
                        "tag": f"alert-on-{alert['id']}",
                        "kind": "confirm",
                        "urgent": False,
                    },
                ),
                daemon=True,
            ).start()

    def create_alight_alert(
        self,
        client_id: str,
        route_key: str,
        route_name: str,
        bus_id: str,
        dest_go_back: str,
        dest_stop_name: str,
        dest_pos: Optional[int] = None,
        dest_lat: Optional[float] = None,
        dest_lon: Optional[float] = None,
        lead_stops: int = 3,
        subscription: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        client_id = (client_id or "").strip()[:64] or "default"
        bus_id = (bus_id or "").strip().upper()
        dest_stop_name = (dest_stop_name or "").strip()
        if not route_key or not bus_id or not dest_stop_name:
            raise ValueError("請提供路線、車牌號碼與下車站名")

        now = time.time()
        alert_id = uuid.uuid4().hex[:10]
        alert = {
            "id": alert_id,
            "kind": "alight",
            "client_id": client_id,
            "route_key": route_key,
            "route_name": (route_name or route_key).strip(),
            "bus_id": bus_id,
            "dest_go_back": str(dest_go_back or "0"),
            "dest_stop_name": dest_stop_name,
            "dest_pos": dest_pos,
            "dest_lat": dest_lat,
            "dest_lon": dest_lon,
            "lead_stops": max(1, min(int(lead_stops or 3), 5)),
            "subscription": subscription,
            "created_at": now,
            "expires_at": now + 2.5 * 3600,
            "completed": False,
            "completed_at": 0.0,
            "pre_notified": False,
            "arrived_notified": False,
            "near_notified": False,
            "status_text": f"正在鎖定 {route_name} 車號 {bus_id} 往「{dest_stop_name}」...",
            "stops_remaining": None,
            "distance_m": None,
            "events": [],
            **self._delivery_fields(subscription),
        }
        with self._lock:
            # Replace any existing alight alert from the same client
            for aid, existing in list(self._alerts.items()):
                if existing["client_id"] == client_id and existing["kind"] == "alight":
                    self._alerts.pop(aid, None)
            self._prune_locked(now)
            self._alerts[alert_id] = alert
            self._save_persisted_locked()

        self._eval_and_save_new_alert(alert)
        return self._public_alert(alert)

    def create_board_alert(
        self,
        client_id: str,
        from_lat: float,
        from_lon: float,
        from_name: str,
        to_lat: float,
        to_lon: float,
        to_name: str,
        pole_id: Optional[str] = None,
        lead_minutes: int = 6,
        duration_minutes: int = 45,
        subscription: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        client_id = (client_id or "").strip()[:64] or "default"
        to_name = (to_name or "目的地").strip()[:40]
        from_name = (from_name or "目前位置").strip()[:40]
        lead_minutes = max(2, min(int(lead_minutes or 6), 15))
        duration_minutes = max(10, min(int(duration_minutes or 45), 120))

        now = time.time()
        alert_id = uuid.uuid4().hex[:10]
        alert = {
            "id": alert_id,
            "kind": "board",
            "client_id": client_id,
            "from_lat": float(from_lat),
            "from_lon": float(from_lon),
            "from_name": from_name,
            "to_lat": float(to_lat),
            "to_lon": float(to_lon),
            "to_name": to_name,
            "pole_id": (pole_id or "").strip() or None,
            "lead_minutes": lead_minutes,
            "duration_minutes": duration_minutes,
            "subscription": subscription,
            "created_at": now,
            "expires_at": now + duration_minutes * 60,
            "completed": False,
            "completed_at": 0.0,
            "notified_tokens": set(),
            "status_text": f"持續監控往「{to_name}」的可搭公車（到站前 {lead_minutes} 分內通知）...",
            "candidates": [],
            "events": [],
            **self._delivery_fields(subscription),
        }
        with self._lock:
            for aid, existing in list(self._alerts.items()):
                if existing["client_id"] == client_id and existing["kind"] == "board":
                    self._alerts.pop(aid, None)
            self._prune_locked(now)
            self._alerts[alert_id] = alert
            self._save_persisted_locked()

        bus_service.set_fast_polling(True)
        self._eval_and_save_new_alert(alert)
        return self._public_alert(alert)

    def create_stop_board_alert(
        self,
        client_id: str,
        route_key: str,
        route_name: str,
        go_back: str,
        stop_key: str,
        stop_name: str,
        lead_minutes: int = 5,
        duration_minutes: int = 45,
        subscription: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Monitor a specific route + stop and alert before the bus arrives for boarding."""
        client_id = (client_id or "").strip()[:64] or "default"
        route_key = (route_key or "").strip()
        stop_key = (stop_key or "").strip()
        stop_name = (stop_name or "").strip()
        if not route_key or not (stop_key or stop_name):
            raise ValueError("請提供路線與上車站牌")

        lead_minutes = max(2, min(int(lead_minutes or 5), 15))
        duration_minutes = max(10, min(int(duration_minutes or 45), 120))
        now = time.time()
        alert_id = uuid.uuid4().hex[:10]
        rname = (route_name or route_key).strip()
        alert = {
            "id": alert_id,
            "kind": "board_stop",
            "client_id": client_id,
            "route_key": route_key,
            "route_name": rname,
            "go_back": str(go_back or "0"),
            "stop_key": stop_key,
            "stop_name": stop_name or "指定站牌",
            "lead_minutes": lead_minutes,
            "duration_minutes": duration_minutes,
            "subscription": subscription,
            "created_at": now,
            "expires_at": now + duration_minutes * 60,
            "completed": False,
            "completed_at": 0.0,
            "notified_tokens": set(),
            "status_text": f"監控 {rname} 進站「{stop_name}」（提前 {lead_minutes} 分通知）...",
            "candidates": [],
            "events": [],
            **self._delivery_fields(subscription),
        }
        with self._lock:
            for aid, existing in list(self._alerts.items()):
                if existing["client_id"] == client_id and existing["kind"] in ("board", "board_stop"):
                    self._alerts.pop(aid, None)
            self._prune_locked(now)
            self._alerts[alert_id] = alert
            self._save_persisted_locked()

        bus_service.set_fast_polling(True)
        self._eval_and_save_new_alert(alert)
        return self._public_alert(alert)

    @staticmethod
    def _delivery_fields(subscription: Optional[dict[str, Any]]) -> dict[str, Any]:
        return {
            "ack_token": uuid.uuid4().hex,
            "push_state": "pending" if subscription else "none",
            "repeat": None,
            "lost_since": 0.0,
            "lost_notified": False,
        }

    def acknowledge(self, alert_id: str, token: str) -> bool:
        """User saw the notification: stop repeating it (monitoring goes on)."""
        with self._lock:
            a = self._alerts.get(alert_id)
            if not a or not token or a.get("ack_token") != token:
                return False
            a["repeat"] = None
        return True

    def cancel_alert(self, alert_id: str, client_id: str = "") -> bool:
        cid = (client_id or "").strip()[:64]
        if not cid:
            return False
        with self._lock:
            a = self._alerts.get(alert_id)
            if not a or a["client_id"] != cid:
                return False
            self._alerts.pop(alert_id, None)
            self._save_persisted_locked()
        if not self.has_active_alerts():
            bus_service.set_fast_polling(False)
        return True

    def list_for_client(self, client_id: str) -> list[dict[str, Any]]:
        cid = (client_id or "").strip()[:64]
        if not cid:
            return []
        now = time.time()
        if now - self._last_eval_at >= 4.0 and self.has_active_alerts():
            self.evaluate_all()
        with self._lock:
            self._prune_locked(now)
            items = [self._public_alert(a) for a in self._alerts.values() if a["client_id"] == cid]
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return items

    def evaluate_all(self) -> None:
        if not self._eval_lock.acquire(blocking=False):
            return
        try:
            now = time.time()
            self._last_eval_at = now
            with self._lock:
                self._prune_locked(now)
                # Just-expired ones too, so _eval_one can say that monitoring has ended
                active = [a for a in self._alerts.values() if not a["completed"]]
                repeating = [a for a in self._alerts.values() if a.get("repeat")]
            for a in repeating:
                self._repeat_push(a, now)
            changed = False
            for a in active:
                snap = (
                    a.get("completed"),
                    a.get("pre_notified"),
                    a.get("arrived_notified"),
                    a.get("stops_remaining"),
                    a.get("status_text"),
                    len(a.get("events") or []),
                    a.get("lost_since"),
                )
                try:
                    self._eval_one(a)
                except Exception:
                    logger.warning("Failed evaluating alert %s", a.get("id"), exc_info=True)
                    self._note_signal(a, False, now)
                after = (
                    a.get("completed"),
                    a.get("pre_notified"),
                    a.get("arrived_notified"),
                    a.get("stops_remaining"),
                    a.get("status_text"),
                    len(a.get("events") or []),
                    a.get("lost_since"),
                )
                if after != snap:
                    changed = True
            if active and changed:
                with self._lock:
                    self._save_persisted_locked()
        finally:
            self._eval_lock.release()

    def _emit_event(self, alert: dict[str, Any], title: str, body: str, tag: str, urgent: bool = False) -> None:
        evt = {
            "id": uuid.uuid4().hex[:8],
            "at": int(time.time()),
            "title": title,
            "body": body,
            "tag": tag,
            "urgent": urgent,
        }
        alert["events"].append(evt)
        alert["events"] = alert["events"][-8:]
        payload = {"title": title, "body": body, "tag": tag, "urgent": urgent}
        # A newer message replaces the repeat of an older one
        alert["repeat"] = (
            {"payload": payload, "left": REPEAT_TIMES, "next_at": time.time() + REPEAT_SECONDS}
            if urgent and alert.get("subscription")
            else None
        )
        self._push(alert, payload)

    def send_test_push(self, subscription: dict[str, Any], test_id: str, delay_seconds: int = 0) -> str:
        """One notification for the "通知檢查" window; with a delay the user can switch apps first."""
        payload = {
            "title": "🔔 測試通知",
            "body": "切到別的畫面也收得到，公車提醒就能正常通知你。" if delay_seconds else "這支裝置收得到台灣通的通知。",
            "tag": "push-check",
            "urgent": False,
            "alert_id": test_id,
        }
        if delay_seconds <= 0:
            return self.webpush.deliver_detail(subscription, payload)
        timer = threading.Timer(delay_seconds, self.webpush.deliver_detail, args=(subscription, payload))
        timer.daemon = True
        timer.start()
        return "scheduled"

    def _push(self, alert: dict[str, Any], payload: dict[str, Any]) -> None:
        if not alert.get("subscription"):
            return
        result = self.webpush.deliver(
            alert["subscription"],
            {**payload, "alert_id": alert.get("id"), "ack_token": alert.get("ack_token")},
        )
        alert["push_state"] = result
        if result == "gone":
            alert["subscription"] = None
            alert["repeat"] = None
        elif result == "failed":
            pending = alert.get("repeat")
            if pending and pending["payload"] is payload:
                pending["next_at"] = time.time() + PUSH_RETRY_SECONDS
            elif not pending and payload.get("kind") != "retry":
                retry = {**payload, "kind": payload.get("kind") or "retry"}
                alert["repeat"] = {"payload": retry, "left": 1, "next_at": time.time() + PUSH_RETRY_SECONDS}

    def _repeat_push(self, alert: dict[str, Any], now: float) -> None:
        pending = alert.get("repeat")
        if not pending or now < pending["next_at"]:
            return
        pending["left"] -= 1
        pending["next_at"] = now + REPEAT_SECONDS
        payload = pending["payload"]
        if pending["left"] <= 0:
            alert["repeat"] = None
            payload = {**payload, "kind": payload.get("kind") or "retry"}  # last try: do not queue again
            if self.webpush and alert.get("subscription"):
                alert["push_state"] = self.webpush.deliver(
                    alert["subscription"],
                    {**payload, "alert_id": alert.get("id"), "ack_token": alert.get("ack_token")},
                )
            return
        self._push(alert, payload)

    def _note_signal(self, alert: dict[str, Any], ok: bool, now: float) -> None:
        """Say so when the bus / feed goes missing for a while, and when it is back."""
        if ok:
            if alert.get("lost_notified"):
                self._emit_event(
                    alert,
                    "✅ 已恢復追蹤",
                    f"{alert.get('route_name') or '公車'} 即時資料恢復了，會繼續提醒你。",
                    tag=f"lost-{alert['id']}",
                )
            alert["lost_since"] = 0.0
            alert["lost_notified"] = False
            return
        if not alert.get("lost_since"):
            alert["lost_since"] = now
        elif not alert.get("lost_notified") and now - alert["lost_since"] >= SIGNAL_LOST_SECONDS:
            alert["lost_notified"] = True
            if alert["kind"] == "alight":
                title = f"⚠️ 追蹤不到 {alert['route_name']}（{alert['bus_id']}）"
                body = f"請自己留意「{alert['dest_stop_name']}」，不要只等提醒。訊號恢復會再通知。"
            else:
                title = "⚠️ 公車即時資料暫時中斷"
                body = "現在無法提醒公車進站，請自己留意。恢復後會再通知。"
            self._emit_event(alert, title, body, tag=f"lost-{alert['id']}", urgent=True)

    def _eval_one(self, alert: dict[str, Any]) -> None:
        now = time.time()
        if now >= alert["expires_at"]:
            alert["completed"] = True
            alert["completed_at"] = now
            alert["status_text"] = "監控時段已結束"
            if now < alert["expires_at"] + 600:
                self._emit_event(
                    alert, "⏹️ 公車提醒已結束", "監控時間到了，還需要的話請重新開啟。", tag=f"end-{alert['id']}"
                )
            return

        feed_ok = now - bus_service.dynamic_updated_at() <= FEED_STALE_SECONDS

        if alert["kind"] == "alight":
            tr = bus_service.track_bus_for_alighting(
                route_key=alert["route_key"],
                bus_id=alert["bus_id"],
                dest_go_back=alert["dest_go_back"],
                dest_stop_name=alert["dest_stop_name"],
                dest_pos=alert["dest_pos"],
                dest_lat=alert["dest_lat"],
                dest_lon=alert["dest_lon"],
            )
            self._note_signal(alert, bool(tr.get("found")) and feed_ok, now)
            if not tr.get("found"):
                alert["status_text"] = f"暫未收到車號 {alert['bus_id']} 訊號（每 20 秒自動重試）"
                return

            stops_rem = tr.get("stops_remaining")
            dist_m = tr.get("distance_m")
            cur_stop = tr.get("current_stop_name") or "行駛中"
            alert["stops_remaining"] = stops_rem
            alert["distance_m"] = dist_m

            rem_txt = f"剩 {stops_rem} 站" if stops_rem is not None and stops_rem >= 0 else ""
            dist_txt = f"約 {dist_m}m" if dist_m is not None else ""
            eta_txt = ""
            if stops_rem is not None and stops_rem > 0:
                est_by_stops = stops_rem * 1.4
                est_by_dist = (dist_m / 280.0) if dist_m is not None and dist_m > 0 else est_by_stops
                est_min = max(1, round(0.5 * est_by_stops + 0.5 * est_by_dist))
                arr_hhmm = (datetime.now(TAIPEI_TZ) + timedelta(minutes=est_min)).strftime("%H:%M")
                eta_txt = f"約 {est_min} 分（{arr_hhmm}）"
            parts = [p for p in (rem_txt, dist_txt, eta_txt) if p]
            alert["status_text"] = (
                f"{alert['route_name']} [{alert['bus_id']}] 近「{cur_stop}」➔ 下車「{alert['dest_stop_name']}」（{'・'.join(parts)}）"
            )

            # Three-stage alighting alerts (each fires once; a later stage swallows the earlier ones):
            # 1) <= lead_stops, or <= 800m on the same direction
            # 2) 1 stop left, or <= 600m
            # 3) <= 0 stops or <= 360m, ONLY when already on dest_go_back with reasonable stops_rem -> completed
            # Distances subtract how far the bus has probably moved since its GPS record was made.
            same_dir = tr.get("current_go_back") == alert["dest_go_back"]
            near_m: Optional[float] = None
            if dist_m is not None and same_dir:
                age = min(MAX_AGE_COMPENSATION_S, max(0.0, float(tr.get("data_age_s") or 0.0)))
                near_m = max(0.0, dist_m - age * BUS_SPEED_MPS)
            pre_stops = max(1, int(alert.get("lead_stops") or 3))

            def within(metres: float, max_stops: int) -> bool:
                return near_m is not None and near_m <= metres and (stops_rem is None or stops_rem <= max_stops)

            is_arriving = (stops_rem is not None and stops_rem <= 0 and same_dir) or within(360, 2)
            is_near = (stops_rem is not None and 0 < stops_rem <= 1) or within(600, 2)
            is_pre = (stops_rem is not None and 0 < stops_rem <= pre_stops) or within(800, pre_stops + 1)
            plate = f"{alert['route_name']}（{alert['bus_id']}）"

            if is_arriving and not alert["arrived_notified"]:
                alert["arrived_notified"] = alert["near_notified"] = alert["pre_notified"] = True
                alert["completed"] = True
                alert["completed_at"] = now
                if stops_rem is not None and stops_rem < 0:
                    title = f"🚨 可能已經過站！{plate}"
                    body = f"車號 {alert['bus_id']} 看起來已開過「{alert['dest_stop_name']}」，請馬上確認並在下一站下車！"
                else:
                    title = f"🚨 請準備下車！{plate}"
                    body = f"車號 {alert['bus_id']} 即將進站「{alert['dest_stop_name']}」（{rem_txt or dist_txt}），請馬上按下車鈴！"
                alert["status_text"] = f"✅ 已抵達「{alert['dest_stop_name']}」周邊"
                self._emit_event(alert, title, body, tag=f"alight-{alert['id']}", urgent=True)
            elif is_near and not alert.get("near_notified"):
                alert["near_notified"] = alert["pre_notified"] = True
                title = f"🚨 下一站準備下車！{plate}"
                body = f"車號 {alert['bus_id']} 快到「{alert['dest_stop_name']}」了（{rem_txt or dist_txt}），請準備按下車鈴！"
                self._emit_event(alert, title, body, tag=f"alight-{alert['id']}", urgent=True)
            elif is_pre and not alert["pre_notified"]:
                alert["pre_notified"] = True
                title = f"🔔 快到下車站囉！{plate}"
                body = f"車號 {alert['bus_id']} 距離「{alert['dest_stop_name']}」{rem_txt or dist_txt}，請準備收拾物品！"
                self._emit_event(alert, title, body, tag=f"alight-{alert['id']}", urgent=True)
            return

        if alert["kind"] == "board_stop":
            info = bus_service.get_stop_arrival(
                route_key=alert["route_key"],
                go_back=alert["go_back"],
                stop_key=alert.get("stop_key") or "",
                stop_name=alert.get("stop_name") or "",
            )
            rem_min = max(1, round((alert["expires_at"] - now) / 60))
            self._note_signal(alert, bool(info) and feed_ok, now)
            if not info:
                alert["status_text"] = f"暫未查到 {alert['route_name']}「{alert['stop_name']}」即時資訊（餘 {rem_min} 分）"
                return
            eta = info.get("eta") or {}
            eta_sec = eta.get("seconds")
            eta_label = eta.get("label") or "尚無預估"
            app_bus = info.get("approaching_bus") or {}
            bid = app_bus.get("bus_id") or ""
            lead_sec = alert["lead_minutes"] * 60
            plate_txt = f"（車號 {bid}）" if bid else ""

            if eta_sec is not None and eta_sec <= lead_sec:
                base_tok = f"{alert['route_key']}:{bid}" if bid else f"{alert['route_key']}:{alert['stop_key']}:{int(now // 480)}"
                urg_tok = f"urg:{base_tok}"
                if base_tok not in alert["notified_tokens"]:
                    alert["notified_tokens"].add(base_tok)
                    if eta_sec <= BOARD_URGENT_SECONDS:
                        alert["notified_tokens"].add(urg_tok)
                        title = f"🚨 {alert['route_name']} 即將進站「{alert['stop_name']}」！"
                        body = f"{alert['route_name']}{plate_txt} 剩 {eta_label}進站，請馬上準備招手上車！"
                    else:
                        title = f"🚌 {alert['route_name']} {eta_label}進站「{alert['stop_name']}」"
                        body = f"{alert['route_name']}{plate_txt} 約 {eta_label}抵達「{alert['stop_name']}」，請準備前往站牌上車！"
                    self._emit_event(alert, title, body, tag=f"bstop-{base_tok}", urgent=True)
                elif eta_sec <= BOARD_URGENT_SECONDS and urg_tok not in alert["notified_tokens"]:
                    # Stage 2 follow-up when a previously announced bus enters the final arrival window
                    alert["notified_tokens"].add(urg_tok)
                    title = f"🚨 {alert['route_name']} 即將進站！準備招手"
                    body = f"{alert['route_name']}{plate_txt} 剩 {eta_label}抵達「{alert['stop_name']}」，請馬上準備上車！"
                    self._emit_event(alert, title, body, tag=f"bstop-u-{base_tok}", urgent=True)
                alert["status_text"] = f"🟢 {alert['route_name']}{plate_txt} {eta_label}進「{alert['stop_name']}」（餘 {rem_min} 分）"
            else:
                alert["status_text"] = f"監控 {alert['route_name']}「{alert['stop_name']}」：目前 {eta_label}（提前 {alert['lead_minutes']} 分通知・餘 {rem_min} 分）"
            return

        # kind == "board": monitor all direct routes toward destination
        direct = bus_service.plan_direct_buses(
            from_lat=alert["from_lat"],
            from_lon=alert["from_lon"],
            to_lat=alert["to_lat"],
            to_lon=alert["to_lon"],
            from_radius_m=520.0,
            to_radius_m=580.0,
        )
        self._note_signal(alert, feed_ok, now)
        poles = direct.get("poles") or []
        if alert["pole_id"]:
            poles = [p for p in poles if p["pole_id"] == alert["pole_id"]] or poles[:2]
        else:
            poles = poles[:3]

        lead_sec = alert["lead_minutes"] * 60
        candidates: list[dict[str, Any]] = []
        soonest_summary = ""

        for pole in poles:
            walk_sec = pole["walk_min"] * 60
            for r in pole.get("routes") or []:
                eta_sec = (r.get("eta") or {}).get("seconds")
                if eta_sec is None:
                    continue
                if not soonest_summary:
                    soonest_summary = f"最快 {r['route_name']}（{r['eta']['label']}・{pole['name']}）"
                if eta_sec > lead_sec or eta_sec < max(15, walk_sec - 45):
                    continue
                app_bus = r.get("approaching_bus") or {}
                bid = app_bus.get("bus_id") or ""
                cand = {
                    "pole_id": pole["pole_id"],
                    "pole_name": pole["name"],
                    "compass": (pole.get("compass") or {}).get("short") or "",
                    "route_key": r["route_key"],
                    "route_name": r["route_name"],
                    "bus_id": bid,
                    "eta_seconds": eta_sec,
                    "eta_label": r["eta"]["label"],
                    "stops_count": r["stops_count"],
                    "dest_go_back": r.get("dest_go_back") or r["go_back"],
                    "dest_stop_name": r["dest_stop_name"],
                    "dest_pos": r.get("dest_pos"),
                    "dest_lat": r.get("dest_lat"),
                    "dest_lon": r.get("dest_lon"),
                }
                candidates.append(cand)

                # Deduplicate per approaching vehicle (or 8-min bucket if bus_id unknown)
                token = f"{r['route_key']}:{bid}" if bid else f"{r['route_key']}:{pole['pole_id']}:{int(now // 480)}"
                urg_tok = f"urg:{token}"
                if token not in alert["notified_tokens"]:
                    alert["notified_tokens"].add(token)
                    if eta_sec <= BOARD_URGENT_SECONDS:
                        alert["notified_tokens"].add(urg_tok)
                    plate_txt = f"（車號 {bid}）" if bid else ""
                    title = f"🚌 {r['route_name']} {r['eta']['label']}進站！可回「{alert['to_name']}」"
                    body = (
                        f"{r['route_name']}{plate_txt} 即將抵達「{pole['name']}（{cand['compass']}）」，"
                        f"搭 {r['stops_count']} 站直達「{r['dest_stop_name']}」！"
                    )
                    self._emit_event(alert, title, body, tag=f"board-{token}", urgent=True)
                elif eta_sec <= BOARD_URGENT_SECONDS and urg_tok not in alert["notified_tokens"]:
                    alert["notified_tokens"].add(urg_tok)
                    plate_txt = f"（車號 {bid}）" if bid else ""
                    title = f"🚨 {r['route_name']} 剩 {r['eta']['label']}進站！準備上車"
                    body = f"{r['route_name']}{plate_txt} 即將進站「{pole['name']}（{cand['compass']}）」，請馬上準備招手！"
                    self._emit_event(alert, title, body, tag=f"board-u-{token}", urgent=True)

        candidates.sort(key=lambda c: c["eta_seconds"])
        alert["candidates"] = candidates[:6]
        rem_min = max(1, round((alert["expires_at"] - now) / 60))
        if candidates:
            top = candidates[0]
            plate = f" [{top['bus_id']}]" if top["bus_id"] else ""
            alert["status_text"] = (
                f"🟢 有車快到！{top['route_name']}{plate} {top['eta_label']}進「{top['pole_name']}」（餘 {rem_min} 分）"
            )
        elif soonest_summary:
            alert["status_text"] = f"監控往「{alert['to_name']}」：{soonest_summary}（餘 {rem_min} 分）"
        else:
            alert["status_text"] = f"持續監控往「{alert['to_name']}」班次中（尚無預估進站，餘 {rem_min} 分）"

    @staticmethod
    def _public_alert(a: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": a["id"],
            "kind": a["kind"],
            "route_key": a.get("route_key"),
            "route_name": a.get("route_name"),
            "bus_id": a.get("bus_id"),
            "dest_stop_name": a.get("dest_stop_name"),
            "dest_lat": a.get("dest_lat"),
            "dest_lon": a.get("dest_lon"),
            "stop_key": a.get("stop_key"),
            "stop_name": a.get("stop_name"),
            "to_name": a.get("to_name"),
            "from_name": a.get("from_name"),
            "lead_stops": a.get("lead_stops"),
            "lead_minutes": a.get("lead_minutes"),
            "created_at": int(a["created_at"]),
            "expires_at": int(a["expires_at"]),
            "completed": a["completed"],
            "status_text": a["status_text"],
            "stops_remaining": a.get("stops_remaining"),
            "distance_m": a.get("distance_m"),
            "ack_token": a.get("ack_token"),
            "push_state": a.get("push_state", "none"),
            "candidates": a.get("candidates", []),
            "events": a.get("events", []),
        }


alert_service = AlertService()
