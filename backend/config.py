"""Configuration, environment loading, and dual Firestore/local TTL cache."""

from __future__ import annotations

from collections import OrderedDict
import gzip
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"
DATA_DIR = BACKEND_DIR / "data"
LEGACY_CACHE_DIR = BACKEND_DIR / ".cache"

if os.getenv("TESTING") != "1":
    load_dotenv(BASE_DIR / ".env")
    load_dotenv(BACKEND_DIR / ".env")


def _default_cache_dir() -> Path:
    """Local cache (incl. free-quota counters) lives OUTSIDE the project folder, so
    re-cloning or moving the project folder doesn't reset this month's usage."""
    if os.getenv("TWTF_DATA_DIR"):
        return Path(os.getenv("TWTF_DATA_DIR", "")).expanduser() / "cache"
    if os.getenv("TESTING") == "1":
        return LEGACY_CACHE_DIR  # never touch the real user data dir from tests
    base = os.getenv("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "tw-transit-food" / "cache"


LOCAL_CACHE_DIR = _default_cache_dir()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


TDX_CLIENT_ID: str = os.getenv("TDX_CLIENT_ID", "").strip()
TDX_CLIENT_SECRET: str = os.getenv("TDX_CLIENT_SECRET", "").strip()
GOOGLE_PLACES_API_KEY: str = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
# gemini-2.5-* was shut down for new users on 2026-12-01 (HTTP 404). On the free tier, Gemini 3+
# models cannot use Google Search grounding (HTTP 429), so by default the AI only summarises the
# Google Places details/reviews we pass in. GEMINI_USE_SEARCH=true re-enables web search for a key
# whose project still has grounding quota.
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL: str = (
    os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"
)
GEMINI_USE_SEARCH: bool = _env_bool("GEMINI_USE_SEARCH", False)
# Free web-search APIs that feed blog/food-review snippets to the AI (no card on file: when the
# free credit runs out they just refuse).
EXA_API_KEY: str = os.getenv("EXA_API_KEY", "").strip()
TAVILY_API_KEY: str = os.getenv("TAVILY_API_KEY", "").strip()
USE_FIRESTORE: bool = _env_bool("USE_FIRESTORE", False)
FIRESTORE_COLLECTION: str = os.getenv("FIRESTORE_COLLECTION", "tw_transit_cache").strip() or "tw_transit_cache"
PORT: int = int(os.getenv("PORT", "8080"))

# Which machine is this? Cloud Run sets K_SERVICE; the home PC doesn't.
IS_CLOUD: bool = bool(os.getenv("K_SERVICE")) or USE_FIRESTORE
HOST_ROLE: str = "cloud" if IS_CLOUD else "home"

APP_ACCESS_PIN: str = os.getenv("APP_ACCESS_PIN", "").strip()
GUEST_ACCESS_PINS: tuple[str, ...] = tuple(
    p.strip() for p in os.getenv("GUEST_ACCESS_PINS", "").split(",") if p.strip()
)
REQUIRE_PIN_FOR_PAID_API: bool = _env_bool("REQUIRE_PIN_FOR_PAID_API", False)
TRUSTED_PROXY_HOPS: int = max(0, int(os.getenv("TRUSTED_PROXY_HOPS", "1" if IS_CLOUD else "0")))
PLACES_PRO_ONLY_NEARBY: bool = _env_bool("PLACES_PRO_ONLY_NEARBY", False)
SKIP_WARMUP: bool = _env_bool("SKIP_WARMUP", False)

# The Cloud Run backup's URL (home PC: peer for quota fallback, source of Google usage / billing).
# Empty = no cloud backup. Set in .env so the project isn't tied to one owner's deployment.
CLOUD_RUN_URL: str = os.getenv("CLOUD_RUN_URL", "").strip().rstrip("/")
# GCP project of the Cloud Run backup; the home PC uses it for the shared Firestore counter.
# Empty = the project of the Google credentials in use (on Cloud Run: its own project).
GCP_PROJECT_ID: str = os.getenv("GCP_PROJECT_ID", "").strip()
# BigQuery dataset receiving the Cloud Billing export (used to double-check the counters)
BILLING_EXPORT_DATASET: str = os.getenv("BILLING_EXPORT_DATASET", "billing_export").strip()
# The other host, tried by the app when THIS host's free-quota share is spent. The home PC's peer
# is Cloud Run; Cloud Run has none unless PEER_API_URL is set (the home PC sits behind Tailscale).
# The cloud learns the home PC's public address from HOME_PUBLIC_URL (synced by deploy_cloud.ps1),
# so a page opened on the cloud can move to the home PC when the cloud stops answering.
HOME_PUBLIC_URL: str = os.getenv("HOME_PUBLIC_URL", "").strip().rstrip("/")
PEER_API_URL: str = os.getenv(
    "PEER_API_URL", HOME_PUBLIC_URL if (os.getenv("K_SERVICE") or _env_bool("USE_FIRESTORE")) else CLOUD_RUN_URL
).strip().rstrip("/")
# Free-trial end date shown in settings (YYYY-MM-DD, from the Console billing overview); optional
FREE_TRIAL_ENDS: str = os.getenv("FREE_TRIAL_ENDS", "").strip()

_DEFAULT_CORS_ORIGINS = ",".join(
    o
    for o in (
        CLOUD_RUN_URL,
        f"https://{GCP_PROJECT_ID}.web.app" if GCP_PROJECT_ID else "",
        f"https://{GCP_PROJECT_ID}.firebaseapp.com" if GCP_PROJECT_ID else "",
        "http://127.0.0.1:8080",
        "http://localhost:8080",
    )
    if o
)
CORS_ALLOWED_ORIGINS: frozenset[str] = frozenset(
    o.strip().rstrip("/")
    for o in (os.getenv("CORS_ALLOWED_ORIGINS", "").strip() or _DEFAULT_CORS_ORIGINS).split(",")
    if o.strip()
)
ALLOW_TAILSCALE_CORS: bool = _env_bool("ALLOW_TAILSCALE_CORS", not IS_CLOUD)
TAILSCALE_CORS_SUFFIX: str = os.getenv("TAILSCALE_CORS_SUFFIX", "").strip().lower()


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default

# Hard caps on Google Places / Gemini calls so the app never leaves the free tier.
# Places API (New) bills every SKU separately and each SKU has its OWN monthly free cap
# (Pro 5,000; Enterprise 1,000; Enterprise + Atmosphere 1,000 — Google pricing page,
# checked 2026-12-04). places_budget.py keeps one counter per SKU. Each SKU's safe total
# is 80% of its free cap, split between the hosts sharing the key: home (main) 70%,
# cloud (backup) 30%. The daily cap is a quarter of the monthly one; the monthly cap is
# the real guard.
PLACES_SAFE_SHARE = 0.8
_PLACES_HOST_SHARE = {"home": 0.7, "cloud": 0.3}


def places_sku_total(free_monthly: int) -> tuple[int, int]:
    """(daily, monthly) safe cap for BOTH hosts together on a SKU with this free cap."""
    monthly = int(free_monthly * PLACES_SAFE_SHARE)
    return monthly // 4, monthly


def places_sku_host_limits(free_monthly: int, role: str = "") -> tuple[int, int]:
    """(daily, monthly) share of one host; home + cloud never exceed places_sku_total()."""
    monthly_total = places_sku_total(free_monthly)[1]
    monthly = int(monthly_total * _PLACES_HOST_SHARE[role or HOST_ROLE])
    return monthly // 4, monthly


def _env_opt_int(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


_GEMINI_DEFAULTS = {"home": (30, 300), "cloud": (15, 100)}
# Optional extra ceilings applied to EVERY Places SKU (can only lower the defaults above)
PLACES_DAILY_LIMIT: Optional[int] = _env_opt_int("PLACES_DAILY_LIMIT")
PLACES_MONTHLY_LIMIT: Optional[int] = _env_opt_int("PLACES_MONTHLY_LIMIT")
# Free search credits are per account and shared by both hosts: Exa ~US$10/month (~1,400
# searches with highlights), Tavily 1,000 credits/month. Home + cloud stay below that.
_EXA_DEFAULTS = {"home": (40, 800), "cloud": (15, 300)}
_TAVILY_DEFAULTS = {"home": (40, 700), "cloud": (15, 250)}
EXA_DAILY_LIMIT: int = _env_int("EXA_DAILY_LIMIT", _EXA_DEFAULTS[HOST_ROLE][0])
EXA_MONTHLY_LIMIT: int = _env_int("EXA_MONTHLY_LIMIT", _EXA_DEFAULTS[HOST_ROLE][1])
TAVILY_DAILY_LIMIT: int = _env_int("TAVILY_DAILY_LIMIT", _TAVILY_DEFAULTS[HOST_ROLE][0])
TAVILY_MONTHLY_LIMIT: int = _env_int("TAVILY_MONTHLY_LIMIT", _TAVILY_DEFAULTS[HOST_ROLE][1])
# Gemini should use an AI Studio key from a project WITHOUT billing (then it can only
# error, never charge). These caps are a second safety net in case it doesn't.
GEMINI_DAILY_LIMIT: int = _env_int("GEMINI_DAILY_LIMIT", _GEMINI_DEFAULTS[HOST_ROLE][0])
GEMINI_MONTHLY_LIMIT: int = _env_int("GEMINI_MONTHLY_LIMIT", _GEMINI_DEFAULTS[HOST_ROLE][1])
# An external program (e.g. an Apps Script) may share the same Gemini key. It asks
# POST /api/usage/gemini-external before every call, so its usage is counted here too. It has
# its OWN allowance (both hosts together, on the shared Firestore counter), so it never eats
# into the food-analysis budget above. The per-host split is only used when Firestore is down.
GEMINI_MAIL_DAILY_LIMIT: int = _env_int("GEMINI_MAIL_DAILY_LIMIT", 15)
GEMINI_MAIL_MONTHLY_LIMIT: int = _env_int("GEMINI_MAIL_MONTHLY_LIMIT", 450)
_GEMINI_MAIL_HOST_SHARE = {"home": 2 / 3, "cloud": 1 / 3}
# Secret the Apps Script sends in X-Usage-Token; empty = endpoint disabled
EXTERNAL_USAGE_TOKEN: str = os.getenv("EXTERNAL_USAGE_TOKEN", "").strip()
# Lets the owner's own Muse app (through its Cloudflare Worker) use /api/food/* without the PIN,
# so both apps share one cache and one set of Google limits. Shorter than 32 characters = disabled.
FOOD_APP_TOKEN: str = os.getenv("FOOD_APP_TOKEN", "").strip()

# Google sign-in + syncing favourites across devices (backend/user_sync.py). The OAuth client ID
# is public (the page needs it); the session secret signs our own login sessions and must be the
# same on both hosts. Either one empty = sign-in turned off.
GOOGLE_OAUTH_CLIENT_ID: str = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
AUTH_SESSION_SECRET: str = os.getenv("AUTH_SESSION_SECRET", "").strip()
# Optional extra allowlist (comma-separated Gmail addresses); empty = any account Google lets in
ALLOWED_LOGIN_EMAILS: frozenset[str] = frozenset(
    e.strip().lower() for e in os.getenv("ALLOWED_LOGIN_EMAILS", "").split(",") if e.strip()
)


def gemini_mail_host_limits(role: str = "") -> tuple[int, int]:
    """(daily, monthly) fallback share of one host; home + cloud never exceed the totals."""
    share = _GEMINI_MAIL_HOST_SHARE[role or HOST_ROLE]
    return int(GEMINI_MAIL_DAILY_LIMIT * share), int(GEMINI_MAIL_MONTHLY_LIMIT * share)


MEM_CACHE_MAX_ITEMS = 2500
NEGATIVE_CACHE_SECONDS = 60.0
_PERSISTENT_KEY_PREFIXES = (
    "places_budget:",
    "gemini_budget:",
    "gemini_mail_budget:",
    "exa_budget:",
    "tavily_budget:",
    "vapid_keys:",
    "alerts_state:",
    "new_shops:",
    "closure_flags:",
    "dish_notes:",
    "closed_places:",
    "review_history:",
)


class CacheStore:
    """Thread-safe TTL key-value cache backed by Firestore (optional) or local JSON."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mem: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._neg_until: dict[str, float] = {}
        self._firestore_client = None
        self._backend_name = "local"
        self._store_path = LOCAL_CACHE_DIR / "store.json"

        if USE_FIRESTORE:
            try:
                from google.cloud import firestore  # type: ignore

                self._firestore_client = firestore.Client()
                self._backend_name = "firestore"
            except Exception as exc:
                self._firestore_client = None
                self._backend_name = "local"
                logging.getLogger(__name__).error("Firestore client failed to start; using local cache: %s", exc)

        if self._backend_name == "local":
            self._load_local_file()

    @property
    def backend_name(self) -> str:
        return self._backend_name

    def _load_local_file(self) -> None:
        # One-time move from the old in-project cache, so this month's usage carries over
        legacy = LEGACY_CACHE_DIR / "store.json"
        if not self._store_path.exists() and legacy.exists() and legacy != self._store_path:
            try:
                self._store_path.parent.mkdir(parents=True, exist_ok=True)
                self._store_path.write_bytes(legacy.read_bytes())
            except Exception:
                pass
        try:
            if self._store_path.exists():
                raw = json.loads(self._store_path.read_text(encoding="utf-8"))
                now = time.time()
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, dict) and v.get("expires_at", 0) > now:
                            self._mem[k] = (float(v["expires_at"]), v.get("value"))
                    self._evict_mem_locked(now)
        except Exception as exc:
            logging.getLogger(__name__).warning("Failed loading local cache %s: %s", self._store_path, exc)

    def _flush_local_file(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            payload = {
                k: {"expires_at": exp, "value": val}
                for k, (exp, val) in self._mem.items()
                if exp > now
            }
            tmp_path = self._store_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_path, self._store_path)
        except Exception as exc:
            logging.getLogger(__name__).warning("Failed flushing local cache %s: %s", self._store_path, exc)

    def _evict_mem_locked(self, now: float) -> None:
        if len(self._mem) <= MEM_CACHE_MAX_ITEMS:
            return
        # 1) Purge already-expired transient entries first
        expired = [k for k, (exp, _) in self._mem.items() if exp <= now]
        for k in expired:
            self._mem.pop(k, None)
        if len(self._mem) <= MEM_CACHE_MAX_ITEMS:
            return
        # 2) Evict oldest non-persistent entries; never drop quota counters or user-config state
        if isinstance(self._mem, OrderedDict):
            candidates = [k for k in self._mem.keys() if not k.startswith(_PERSISTENT_KEY_PREFIXES)]
            over = len(self._mem) - MEM_CACHE_MAX_ITEMS
            for k in candidates[:over]:
                self._mem.pop(k, None)

    def _mem_put_locked(self, key: str, exp: float, value: Any, now: float | None = None) -> None:
        self._mem[key] = (exp, value)
        if isinstance(self._mem, OrderedDict):
            self._mem.move_to_end(key)
        self._evict_mem_locked(time.time() if now is None else now)

    # Firestore rejects arrays nested directly in arrays (hours.spans, timetable stops ...)
    # and indexes every leaf (40,000 entries per document). Store the value as one JSON
    # string instead, gzip'd bytes when large (bytes fields are not expanded or indexed).
    _FS_GZIP_MIN_BYTES = 2048
    _FS_MAX_BYTES = 1_000_000  # Firestore documents are capped at 1 MiB

    @classmethod
    def _encode_firestore_value(cls, value: Any) -> dict[str, Any] | None:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) < cls._FS_GZIP_MIN_BYTES:
            return {"value_json": raw.decode("utf-8")}
        packed = gzip.compress(raw, compresslevel=6)
        if len(packed) > cls._FS_MAX_BYTES:
            return None
        return {"value_gz": packed}

    @staticmethod
    def _decode_firestore_value(data: dict[str, Any]) -> Any:
        if data.get("value_gz") is not None:
            return json.loads(gzip.decompress(bytes(data["value_gz"])).decode("utf-8"))
        if data.get("value_json") is not None:
            return json.loads(data["value_json"])
        return data.get("value")  # documents written before 2026/12/21

    @staticmethod
    def _safe_doc_id(key: str) -> str:
        return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in key)[:240]

    def get(self, key: str) -> Any | None:
        now = time.time()
        neg_map = getattr(self, "_neg_until", None)
        with self._lock:
            hit = self._mem.get(key)
            if hit is not None:
                exp, val = hit
                if exp > now:
                    if isinstance(self._mem, OrderedDict):
                        self._mem.move_to_end(key)
                    return val
                self._mem.pop(key, None)
            if isinstance(neg_map, dict):
                neg = neg_map.get(key)
                if neg is not None:
                    if neg > now:
                        return None
                    neg_map.pop(key, None)

        if self._firestore_client is not None:
            try:
                doc = (
                    self._firestore_client.collection(FIRESTORE_COLLECTION)
                    .document(self._safe_doc_id(key))
                    .get(timeout=5.0)
                )
                if doc.exists:
                    data = doc.to_dict() or {}
                    exp = float(data.get("expires_at", 0))
                    if exp > now:
                        val = self._decode_firestore_value(data)
                        with self._lock:
                            self._mem_put_locked(key, exp, val)
                        return val
                if isinstance(neg_map, dict):
                    with self._lock:
                        if len(neg_map) > MEM_CACHE_MAX_ITEMS:
                            neg_map.clear()
                        neg_map[key] = now + NEGATIVE_CACHE_SECONDS
            except Exception as exc:
                self._note_firestore(False, exc)
        return None

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        exp = time.time() + max(1, int(ttl_seconds))
        neg_map = getattr(self, "_neg_until", None)
        with self._lock:
            if isinstance(neg_map, dict):
                neg_map.pop(key, None)
            self._mem_put_locked(key, exp, value)
            if self._backend_name == "local":
                self._flush_local_file()

        if self._firestore_client is not None:
            try:
                encoded = self._encode_firestore_value(value)
                if encoded is None:
                    logging.getLogger(__name__).warning("Cache value too large for Firestore, memory only: %s", key)
                    return
                self._firestore_client.collection(FIRESTORE_COLLECTION).document(
                    self._safe_doc_id(key)
                ).set(
                    {
                        "expires_at": exp,
                        "expire_at": datetime.fromtimestamp(exp, timezone.utc),
                        **encoded,
                        "updated_at": time.time(),
                    },
                    timeout=5.0,
                )
                self._note_firestore(True)
            except Exception as exc:
                self._note_firestore(False, exc)

    # ---- Firestore health: a silent failure means counters live only in memory and
    # reset whenever Cloud Run scales to zero, so surface it in logs and /api/health ----
    _firestore_ok: Any = None  # None = untested, True/False = last write result
    _firestore_error: str = ""
    _firestore_logged_at: float = 0.0

    def _note_firestore(self, ok: bool, exc: Exception | None = None) -> None:
        self._firestore_ok = ok
        if ok:
            self._firestore_error = ""
            return
        self._firestore_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        if time.time() - self._firestore_logged_at > 300:  # log at most every 5 minutes
            self._firestore_logged_at = time.time()
            logging.getLogger(__name__).error(
                "Firestore write failed; cache and free-quota counters are memory-only until fixed: %s",
                self._firestore_error,
            )

    def firestore_status(self) -> dict[str, Any]:
        return {"ok": self._firestore_ok, "error": self._firestore_error}


cache_store = CacheStore()


def get_feature_status() -> dict[str, Any]:
    """Return active integrations and configuration status (no secrets exposed)."""
    return {
        "bus_greater_taipei": True,
        "tdx_mrt": bool(TDX_CLIENT_ID and TDX_CLIENT_SECRET),
        "google_places": bool(GOOGLE_PLACES_API_KEY),
        "gemini_food_ai": bool(GEMINI_API_KEY),
        "gemini_model": GEMINI_MODEL,
        "web_search": [n for n, k in (("exa", EXA_API_KEY), ("tavily", TAVILY_API_KEY)) if k],
        "pin_protected": bool(APP_ACCESS_PIN),
        "require_pin_for_paid_api": REQUIRE_PIN_FOR_PAID_API,
        "cache_backend": cache_store.backend_name,
        "firestore": cache_store.firestore_status(),
        "host_role": HOST_ROLE,
        "peer_url": PEER_API_URL if PEER_API_URL.startswith("https://") else "",
        "google_login": bool(GOOGLE_OAUTH_CLIENT_ID and AUTH_SESSION_SECRET),
        "google_client_id": GOOGLE_OAUTH_CLIENT_ID if AUTH_SESSION_SECRET else "",
    }
