"""Flask API and PWA static server for tw-transit-food."""

from __future__ import annotations

import gzip
import hmac
import logging
import math
import re
import time
import sys
from pathlib import Path
from typing import Any, Optional

from flask import Flask, g, jsonify, request, send_from_directory

# Allow direct execution: python backend/app.py
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend.config as config
from backend.billing_export import get_billing_usage, reconcile
from backend.places_budget import exa_budget, gemini_budget, gemini_mail_budget, places_budget, tavily_budget
from backend.security import get_client_ip, rate_limiter, verify_pin_constant_time
from backend import user_sync
from backend.services.alert_service import alert_service
from backend.services.bus_service import bus_service
from backend.services.food_service import food_service
from backend.services.geocode_service import search_address_or_shop
from backend.services.mrt_service import mrt_service
from backend.services.new_shop_service import new_shop_service
from backend.services.planner_service import planner_service
from backend.services.rail_service import rail_service
from backend.services.tw_bus_service import tw_bus_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder=None)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' https://accounts.google.com https://ssl.gstatic.com; "
    "style-src 'self' 'unsafe-inline' https://accounts.google.com; "
    "img-src 'self' data: https://wmts.nlsc.gov.tw https://*.tile.openstreetmap.org https://*.basemaps.cartocdn.com https://*.googleusercontent.com https://www.gstatic.com; "
    "connect-src 'self' https://*.ts.net https://*.run.app https://accounts.google.com https://oauth2.googleapis.com; "
    "frame-src https://accounts.google.com; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


def _json_dict_body() -> dict[str, Any]:
    raw = request.get_json(silent=True)
    return raw if isinstance(raw, dict) else {}


def _body_int(body: dict[str, Any], key: str, default: int) -> int:
    """Whole number from a JSON body; empty -> default, anything else non-numeric -> ValueError (400)."""
    raw = body.get(key)
    if raw is None or raw == "" or raw is False:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"{key} 格式錯誤")
    try:
        return int(float(raw))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{key} 格式錯誤") from None


def _paid_api_pin_guard():
    """Block paid Google Places / Gemini endpoints when REQUIRE_PIN_FOR_PAID_API=true and no PIN is set."""
    if config.REQUIRE_PIN_FOR_PAID_API and not config.APP_ACCESS_PIN:
        return jsonify({"ok": False, "error": "線上環境尚未設定 APP_ACCESS_PIN，已暫停付費分析端點"}), 503
    return None

if not config.SKIP_WARMUP:
    bus_service.start_background_warmup()
    # 家裡主機裝了 osmium 時，每 7 天背景重建本機 OSM 店家資料（雲端只用部署時上傳的檔）
    from backend.services.osm_local import start_auto_rebuild

    start_auto_rebuild(config.HOST_ROLE)


def _parse_float_arg(name: str, default: Optional[float] = None) -> Optional[float]:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def _valid_lat_lon(lat: Optional[float], lon: Optional[float]) -> bool:
    if lat is None or lon is None:
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _parse_optional_coords() -> tuple[Optional[float], Optional[float], bool]:
    """Parse optional lat/lon query args. Returns (lat, lon, is_valid)."""
    has_lat = (request.args.get("lat") or "") != ""
    has_lon = (request.args.get("lon") or "") != ""
    if not has_lat and not has_lon:
        return None, None, True
    if has_lat != has_lon:
        return None, None, False
    lat = _parse_float_arg("lat")
    lon = _parse_float_arg("lon")
    if not _valid_lat_lon(lat, lon):
        return None, None, False
    return lat, lon, True


def _allowed_cors_origin(origin: str) -> Optional[str]:
    cleaned = (origin or "").strip().rstrip("/")
    if not cleaned:
        return None
    if cleaned in config.CORS_ALLOWED_ORIGINS:
        return cleaned
    # The other host this one points pages to (cloud -> home PC): pages opened there call back here
    if config.PEER_API_URL.startswith("https://") and cleaned == config.PEER_API_URL:
        return cleaned
    # Allow HTTPS Tailscale Funnel nodes (*.ts.net) for Home PC <-> Backup PC failover
    if config.ALLOW_TAILSCALE_CORS and cleaned.startswith("https://"):
        host = cleaned[len("https://") :]
        if "/" in host or "@" in host or ":" in host:
            return None
        suffix = config.TAILSCALE_CORS_SUFFIX or ".ts.net"
        host_l = host.lower()
        if suffix.startswith("."):
            if host_l.endswith(suffix):
                return cleaned
        elif host_l == suffix or host_l.endswith(f".{suffix}"):
            return cleaned
    return None


EXTERNAL_USAGE_PATH = "/api/usage/gemini-external"
ALERT_ACK_PATH = "/api/alerts/ack"


def _resolve_pin_role(provided_pin: str) -> Optional[str]:
    """Return 'owner', 'guest', or None (invalid) against APP_ACCESS_PIN / GUEST_ACCESS_PINS."""
    pin_secret = config.APP_ACCESS_PIN
    if not pin_secret:
        return "owner"
    if not provided_pin:
        return None
    if verify_pin_constant_time(provided_pin, pin_secret):
        return "owner"
    matched_guest = False
    for guest_pin in getattr(config, "GUEST_ACCESS_PINS", ()):
        if guest_pin and verify_pin_constant_time(provided_pin, guest_pin):
            matched_guest = True
    return "guest" if matched_guest else None


def _has_food_app_token() -> bool:
    """The owner's other app: a long random token that opens /api/food/* and nothing else."""
    token = config.FOOD_APP_TOKEN
    provided = (request.headers.get("X-Food-App-Token") or "").strip()
    return (
        len(token) >= 32
        and request.path.startswith("/api/food/")
        and bool(provided)
        and verify_pin_constant_time(provided, token)
    )


def _is_guest_request() -> bool:
    return getattr(g, "pin_role", "owner") == "guest"


@app.before_request
def check_pin_gate():
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        return "", 204
    if not request.path.startswith("/api/") or request.path in ("/api/health", "/api/ping"):
        return None
    if request.path == EXTERNAL_USAGE_PATH:
        return None  # has its own token (X-Usage-Token), checked in the view
    if request.path == ALERT_ACK_PATH and request.method == "POST":
        return None  # called by the service worker, which has no PIN; needs the alert's own random token

    pin_secret = config.APP_ACCESS_PIN
    if not pin_secret:
        g.pin_role = "owner"
        return None
    if _has_food_app_token():
        g.pin_role = "owner"
        return None

    ip = get_client_ip(request)
    if rate_limiter.is_blocked("pin_fail", ip, limit=5, window_sec=600) or rate_limiter.is_blocked(
        "pin_fail_global", "all", limit=30, window_sec=600
    ):
        return jsonify({"ok": False, "code": "PIN_LOCKED", "error": "密碼錯誤次數過多，請 10 分鐘後再試"}), 429

    provided_pin = (request.headers.get("X-App-Pin") or "").strip()
    if not provided_pin:
        return jsonify({"ok": False, "code": "PIN_REQUIRED", "error": "請輸入個人存取密碼"}), 401

    role = _resolve_pin_role(provided_pin)
    if role is None:
        rate_limiter.record_failure("pin_fail", ip, window_sec=600)
        rate_limiter.record_failure("pin_fail_global", "all", window_sec=600)
        return jsonify({"ok": False, "code": "PIN_INVALID", "error": "PIN 驗證失敗，請輸入正確存取密碼"}), 401

    rate_limiter.clear("pin_fail", ip)
    g.pin_role = role
    return None


@app.after_request
def apply_cors_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if (resp.mimetype or "") == "text/html":
        resp.headers.setdefault("Content-Security-Policy", _CSP_HEADER)
        resp.headers["Cache-Control"] = "no-cache"
    elif request.path == "/sw.js":
        resp.headers["Cache-Control"] = "no-cache"

    if request.path.startswith("/api/"):
        allowed = _allowed_cors_origin(request.headers.get("Origin", ""))
        if allowed:
            resp.headers["Access-Control-Allow-Origin"] = allowed
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-App-Pin, X-User-Session"
            resp.headers["Access-Control-Max-Age"] = "600"

    # Lightweight gzip for local Waitress server (Cloud Run Envoy compresses automatically)
    if (
        not config.IS_CLOUD
        and resp.status_code == 200
        and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
        and "Content-Encoding" not in resp.headers
        and (resp.mimetype or "").split(";")[0].strip()
        in ("application/json", "text/html", "application/javascript", "text/javascript", "text/css")
        and (resp.content_length is None or 1024 <= resp.content_length <= 5_000_000)
    ):
        resp.direct_passthrough = False
        raw = resp.get_data()
        if len(raw) >= 1024:
            compressed = gzip.compress(raw, compresslevel=5)
            if len(compressed) < len(raw):
                resp.set_data(compressed)
                resp.headers["Content-Encoding"] = "gzip"
                resp.headers["Content-Length"] = str(len(compressed))
                resp.headers.add("Vary", "Accept-Encoding")
    return resp


@app.get("/api/ping")
def api_ping():
    """Zero-I/O liveness check for watchdog.ps1 (no Firestore/BigQuery reads)."""
    return jsonify({"ok": True})


@app.get("/api/health")
def api_health():
    pin_secret = config.APP_ACCESS_PIN
    provided = (request.headers.get("X-App-Pin") or "").strip()
    role: Optional[str] = None
    if not pin_secret:
        role = "owner"
    elif provided:
        ip = get_client_ip(request)
        if rate_limiter.is_blocked("pin_fail", ip, limit=5, window_sec=600) or rate_limiter.is_blocked(
            "pin_fail_global", "all", limit=30, window_sec=600
        ):
            return jsonify({"ok": False, "code": "PIN_LOCKED", "error": "密碼錯誤次數過多，請 10 分鐘後再試"}), 429
        role = _resolve_pin_role(provided)
        if role is None:
            rate_limiter.record_failure("pin_fail", ip, window_sec=600)
            rate_limiter.record_failure("pin_fail_global", "all", window_sec=600)
            return jsonify({"ok": False, "code": "PIN_INVALID", "error": "PIN 驗證失敗，請輸入正確存取密碼"}), 401
        rate_limiter.clear("pin_fail", ip)

    features = config.get_feature_status()
    if role != "owner":
        # Before owner PIN unlock (or in guest mode): avoid Firestore Places reads and omit billing/internal details
        safe_features = {
            **features,
            "pin_role": role,
            "peer_url": "" if role == "guest" else features.get("peer_url", ""),
            "firestore": {"ok": (features.get("firestore") or {}).get("ok"), "error": ""},
        }
        return jsonify(
            {
                "ok": True,
                "features": safe_features,
                "usage": {
                    "places": None,
                    "billing": None,
                    "billing_check": None,
                    "gemini": None,
                    "gemini_mail": (
                        gemini_mail_budget.status()
                        if (role is None and config.EXTERNAL_USAGE_TOKEN)
                        else None
                    ),
                    "exa": None,
                    "tavily": None,
                },
            }
        )

    from backend.places_budget import PLACES_SKUS
    from backend.shared_budget import shared_counter

    if shared_counter.online():
        shared_keys = [f"places_{s}" for s in PLACES_SKUS]
        if config.EXTERNAL_USAGE_TOKEN:
            shared_keys.append("gemini_mail")
        shared_counter.read_many(shared_keys)
    places = places_budget.status()

    billing = get_billing_usage()
    return jsonify(
        {
            "ok": True,
            "features": {**features, "pin_role": "owner"},
            "usage": {
                "places": places,
                "billing": billing,
                "billing_check": reconcile(places, billing),
                "gemini": gemini_budget.status(),
                "gemini_mail": gemini_mail_budget.status() if config.EXTERNAL_USAGE_TOKEN else None,
                "exa": exa_budget.status(),
                "tavily": tavily_budget.status(),
            },
        }
    )


@app.post(EXTERNAL_USAGE_PATH)
def api_usage_gemini_external():
    """The mail-digest Apps Script asks here before each Gemini call (same key, own allowance)."""
    token = config.EXTERNAL_USAGE_TOKEN
    provided = (request.headers.get("X-Usage-Token") or "").strip()
    ip = get_client_ip(request)
    if not token or rate_limiter.is_blocked("usage_token_fail", ip, limit=5, window_sec=600):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if not provided or not hmac.compare_digest(provided.encode(), token.encode()):
        rate_limiter.record_failure("usage_token_fail", ip, window_sec=600)
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if not rate_limiter.allow("usage_external", ip, limit=60, window_sec=600):
        return jsonify({"ok": False, "error": "too many requests"}), 429
    body = _json_dict_body()
    try:
        calls = max(1, min(3, int(body.get("calls") or 1)))
    except (TypeError, ValueError):
        calls = 1
    allowed = gemini_mail_budget.try_consume(calls)
    st = gemini_mail_budget.status()
    return jsonify(
        {
            "ok": True,
            "allowed": allowed,
            "used_today": st["used_today"],
            "daily_limit": st["daily_limit"],
            "used_month": st["used_month"],
            "monthly_limit": st["monthly_limit"],
            "message": "" if allowed else gemini_mail_budget.exhausted_message(),
        }
    )


@app.post("/api/auth/google")
def api_auth_google():
    """Exchange a "Sign in with Google" ID token for our own long-lived session."""
    ip = get_client_ip(request)
    if not rate_limiter.allow("auth_login", ip, limit=10, window_sec=600):
        return jsonify({"ok": False, "error": "登入太頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    try:
        user = user_sync.verify_google_credential(str(body.get("credential") or ""))
    except user_sync.SyncError as exc:
        # code keeps the app from mistaking this 401 for a PIN problem
        return jsonify({"ok": False, "code": "LOGIN_FAILED", "error": str(exc)}), exc.status
    return jsonify({"ok": True, "session": user_sync.make_session(user), "user": user})


@app.post("/api/sync")
def api_sync():
    """Send this device's changed items, get back the merged data of the signed-in account."""
    user = user_sync.read_session((request.headers.get("X-User-Session") or "").strip())
    if not user:
        return jsonify({"ok": False, "code": "LOGIN_EXPIRED", "error": "登入已失效，請重新用 Google 登入"}), 401
    sub = user["sub"]
    if not rate_limiter.allow("sync", sub, limit=60, window_sec=600) or not rate_limiter.allow(
        "sync_day", sub, limit=1500, window_sec=86400
    ):
        return jsonify({"ok": False, "error": "同步太頻繁，請稍後再試"}), 429
    if (request.content_length or 0) > user_sync.MAX_DOC_BYTES:
        return jsonify({"ok": False, "error": "同步資料太大"}), 413
    body = _json_dict_body()
    now_ms = int(time.time() * 1000)
    try:
        changes = user_sync.clean_changes(body.get("changes"), now_ms)
        data = user_sync.store.sync(sub, changes, now_ms)
    except user_sync.SyncError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    return jsonify({"ok": True, "data": data, "server_time": now_ms, "email": user.get("email", "")})


@app.get("/api/geocode/search")
def api_geocode_search():
    ip = get_client_ip(request)
    autocomplete = request.args.get("autocomplete") == "1"
    if not autocomplete and config.GOOGLE_PLACES_API_KEY:
        blocked = _paid_api_pin_guard()
        if blocked is not None:
            return blocked
    bucket, limit = ("geocode_ac", 120) if autocomplete else ("geocode", 30)
    if not rate_limiter.allow(bucket, ip, limit=limit, window_sec=600):
        return jsonify({"ok": False, "error": "地點搜尋過於頻繁，請稍後再試"}), 429

    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"ok": True, "places": [], "source": "none"})

    lat, lon, ok = _parse_optional_coords()
    if not ok:
        return jsonify({"ok": False, "error": "無效的參考經緯度"}), 400

    data = search_address_or_shop(q, bias_lat=lat, bias_lon=lon, autocomplete=autocomplete)
    if not data.get("places"):
        try:
            fallback_places = bus_service.suggest_places(q, mrt_service._by_system.get("TRTC", []), limit=6)
            if fallback_places:
                data = {
                    "places": [
                        {
                            "type": p["type"],
                            "name": p["name"],
                            "address": p.get("subtitle") or "",
                            "lat": p["lat"],
                            "lon": p["lon"],
                            "place_id": None,
                            "source": "transit_index",
                        }
                        for p in fallback_places
                    ],
                    "source": "transit_index",
                }
        except Exception:
            pass
    return jsonify({"ok": True, **data})


@app.get("/api/bus/nearby")
def api_bus_nearby():
    lat = _parse_float_arg("lat", 25.0378)
    lon = _parse_float_arg("lon", 121.5072)
    radius = _parse_float_arg("radius", 450.0)
    if not _valid_lat_lon(lat, lon) or radius is None:
        return jsonify({"ok": False, "error": "無效的經緯度或半徑"}), 400
    stops = bus_service.get_nearby_physical_stops(lat, lon, radius_m=radius, limit=30)  # type: ignore[arg-type]
    source = "greater_taipei"
    warning = None
    # Query nationwide TDX buses when outside Greater Taipei OR in Keelung / Taoyuan border zones
    # (so Keelung City buses & Taoyuan buses aren't hidden by overlapping New Taipei bus routes).
    in_border_zone = (lon >= 121.68) or (lon <= 121.38) or (lat <= 24.91) or (lat >= 25.12)  # type: ignore[operator]
    if not stops or in_border_zone:
        tw_stops, tw_warn = tw_bus_service.get_nearby_with_status(lat, lon, radius_m=radius, limit=25)  # type: ignore[arg-type]
        if tw_warn:
            warning = tw_warn
        if not stops:
            stops = tw_stops
            if stops:
                source = "tdx_nationwide"
            elif tw_warn:
                source = "tdx_rate_limited"
        elif tw_stops:
            # Merge non-Greater-Taipei routes (e.g. Keelung/Taoyuan city buses) without duplicating Taipei/NTPC poles
            existing_names = {
                (p.get("name") or "", r.get("route_name") or "")
                for p in stops
                for r in (p.get("routes") or [])
            }
            merged = list(stops)
            for tp in tw_stops:
                if tp.get("city") in ("TPE", "NWT", "004", "005"):
                    continue
                kept_routes = [
                    r for r in (tp.get("routes") or [])
                    if (tp.get("name") or "", r.get("route_name") or "") not in existing_names
                ]
                if kept_routes:
                    merged.append({**tp, "routes": kept_routes})
            merged.sort(key=lambda p: (p.get("distance_m") or 0, p.get("name") or ""))
            stops = merged[:35]
            source = "greater_taipei+tdx"
    return jsonify({"ok": True, "lat": lat, "lon": lon, "radius": radius, "source": source, "warning": warning, "stops": stops})


@app.get("/api/bus/route/search")
def api_bus_route_search():
    q = request.args.get("q", "").strip()
    data = bus_service.search_routes(q)
    return jsonify({"ok": True, **data})


@app.get("/api/bus/places/suggest")
def api_bus_places_suggest():
    q = request.args.get("q", "").strip()
    mrt_all = []
    for sys_id in ("TRTC", "TYMC"):
        mrt_all.extend(mrt_service.list_stations(system=sys_id, limit=200)["stations"])
    places = bus_service.suggest_places(q, mrt_all)
    return jsonify({"ok": True, "places": places})


@app.get("/api/bus/direct")
def api_bus_direct():
    from_lat = _parse_float_arg("from_lat")
    from_lon = _parse_float_arg("from_lon")
    to_lat = _parse_float_arg("to_lat")
    to_lon = _parse_float_arg("to_lon")
    if not _valid_lat_lon(from_lat, from_lon) or not _valid_lat_lon(to_lat, to_lon):
        return jsonify({"ok": False, "error": "請提供有效的起點與終點經緯度"}), 400
    from_radius = _parse_float_arg("from_radius", 500.0) or 500.0
    to_radius = _parse_float_arg("to_radius", 550.0) or 550.0
    data = bus_service.plan_direct_buses(
        from_lat=from_lat,  # type: ignore[arg-type]
        from_lon=from_lon,  # type: ignore[arg-type]
        to_lat=to_lat,  # type: ignore[arg-type]
        to_lon=to_lon,  # type: ignore[arg-type]
        from_radius_m=from_radius,
        to_radius_m=to_radius,
    )
    return jsonify({"ok": True, **data})


@app.get("/api/transit/plan")
def api_transit_plan():
    ip = get_client_ip(request)
    if not rate_limiter.allow("transit_plan", ip, limit=40, window_sec=600):
        return jsonify({"ok": False, "error": "路線規劃過於頻繁，請稍後再試"}), 429

    from_lat = _parse_float_arg("from_lat")
    from_lon = _parse_float_arg("from_lon")
    to_lat = _parse_float_arg("to_lat")
    to_lon = _parse_float_arg("to_lon")
    if not _valid_lat_lon(from_lat, from_lon) or not _valid_lat_lon(to_lat, to_lon):
        return jsonify({"ok": False, "error": "請提供有效的起點與終點經緯度"}), 400
    priority = (request.args.get("priority") or "fastest").strip()
    time_mode = (request.args.get("time_mode") or "now").strip()
    target_time = (request.args.get("target_time") or "").strip()
    data = planner_service.plan_trip(
        from_lat=from_lat,  # type: ignore[arg-type]
        from_lon=from_lon,  # type: ignore[arg-type]
        to_lat=to_lat,  # type: ignore[arg-type]
        to_lon=to_lon,  # type: ignore[arg-type]
        priority=priority,
        time_mode=time_mode,
        target_time=target_time,
    )
    return jsonify({"ok": True, **data})


@app.get("/api/bus/vehicles")
def api_bus_vehicles():
    route_key = (request.args.get("route_key") or "").strip()
    if not route_key:
        return jsonify({"ok": False, "error": "請提供 route_key"}), 400
    vehicles = bus_service.list_live_buses_on_route(route_key)
    return jsonify({"ok": True, "route_key": route_key, "vehicles": vehicles})


@app.get("/api/alerts/vapid-public-key")
def api_alerts_vapid_key():
    pub = alert_service.webpush.ensure_keys()
    return jsonify({"ok": True, "public_key": pub, "webpush_supported": bool(pub)})


@app.get("/api/alerts")
def api_alerts_list():
    client_id = (request.args.get("client_id") or "").strip()
    return jsonify({"ok": True, "alerts": alert_service.list_for_client(client_id)})


@app.post(ALERT_ACK_PATH)
def api_alerts_ack():
    if not rate_limiter.allow("alerts_ack", get_client_ip(request), limit=120, window_sec=600):
        return jsonify({"ok": False, "error": "操作過於頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    ok = alert_service.acknowledge(str(body.get("alert_id") or ""), str(body.get("ack_token") or ""))
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.post("/api/alerts/test-push")
def api_alerts_test_push():
    if not rate_limiter.allow("alerts_test", get_client_ip(request), limit=20, window_sec=600):
        return jsonify({"ok": False, "error": "測試太頻繁，請過幾分鐘再試"}), 429
    body = _json_dict_body()
    subscription = body.get("subscription")
    test_id = str(body.get("test_id") or "")
    if not isinstance(subscription, dict) or not re.fullmatch(r"check-[a-z0-9]{1,40}", test_id):
        return jsonify({"ok": False, "error": "缺少通知登記資料"}), 400
    try:
        delay = min(30, max(0, _body_int(body, "delay_seconds", 0)))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "push_state": alert_service.send_test_push(subscription, test_id, delay)})


@app.post("/api/alerts/alight")
def api_alerts_create_alight():
    ip = get_client_ip(request)
    if not rate_limiter.allow("alerts_write", ip, limit=30, window_sec=600):
        return jsonify({"ok": False, "error": "設定提醒過於頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    raw_lat = body.get("dest_lat")
    raw_lon = body.get("dest_lon")
    dest_lat: Optional[float] = None
    dest_lon: Optional[float] = None
    if raw_lat is not None and raw_lon is not None:
        try:
            dest_lat = float(raw_lat)
            dest_lon = float(raw_lon)
            if not _valid_lat_lon(dest_lat, dest_lon):
                return jsonify({"ok": False, "error": "無效的下車站經緯度"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "無效的下車站經緯度"}), 400

    dest_pos_raw = body.get("dest_pos")
    dest_pos = int(dest_pos_raw) if isinstance(dest_pos_raw, int) or (isinstance(dest_pos_raw, str) and dest_pos_raw.isdigit()) else None

    try:
        alert = alert_service.create_alight_alert(
            client_id=str(body.get("client_id") or ""),
            route_key=str(body.get("route_key") or ""),
            route_name=str(body.get("route_name") or ""),
            bus_id=str(body.get("bus_id") or ""),
            dest_go_back=str(body.get("dest_go_back") or "0"),
            dest_stop_name=str(body.get("dest_stop_name") or ""),
            dest_pos=dest_pos,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            lead_stops=_body_int(body, "lead_stops", 3),
            subscription=body.get("subscription") if isinstance(body.get("subscription"), dict) else None,
        )
        return jsonify({"ok": True, "alert": alert})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/alerts/board")
def api_alerts_create_board():
    ip = get_client_ip(request)
    if not rate_limiter.allow("alerts_write", ip, limit=30, window_sec=600):
        return jsonify({"ok": False, "error": "設定提醒過於頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    try:
        from_lat = float(body.get("from_lat"))
        from_lon = float(body.get("from_lon"))
        to_lat = float(body.get("to_lat"))
        to_lon = float(body.get("to_lon"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "請提供有效的起訖經緯度"}), 400
    if not (_valid_lat_lon(from_lat, from_lon) and _valid_lat_lon(to_lat, to_lon)):
        return jsonify({"ok": False, "error": "請提供有效的起訖經緯度"}), 400

    try:
        lead_minutes = _body_int(body, "lead_minutes", 6)
        duration_minutes = _body_int(body, "duration_minutes", 45)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    alert = alert_service.create_board_alert(
        client_id=str(body.get("client_id") or ""),
        from_lat=from_lat,
        from_lon=from_lon,
        from_name=str(body.get("from_name") or "目前位置"),
        to_lat=to_lat,
        to_lon=to_lon,
        to_name=str(body.get("to_name") or "目的地"),
        pole_id=str(body.get("pole_id") or "").strip() or None,
        lead_minutes=lead_minutes,
        duration_minutes=duration_minutes,
        subscription=body.get("subscription") if isinstance(body.get("subscription"), dict) else None,
    )
    return jsonify({"ok": True, "alert": alert})


@app.post("/api/alerts/board-stop")
def api_alerts_create_stop_board():
    ip = get_client_ip(request)
    if not rate_limiter.allow("alerts", ip, limit=40, window_sec=600):
        return jsonify({"ok": False, "error": "操作過於頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    try:
        alert = alert_service.create_stop_board_alert(
            client_id=str(body.get("client_id") or ""),
            route_key=str(body.get("route_key") or ""),
            route_name=str(body.get("route_name") or ""),
            go_back=str(body.get("go_back") or "0"),
            stop_key=str(body.get("stop_key") or ""),
            stop_name=str(body.get("stop_name") or ""),
            lead_minutes=_body_int(body, "lead_minutes", 5),
            duration_minutes=_body_int(body, "duration_minutes", 45),
            subscription=body.get("subscription") if isinstance(body.get("subscription"), dict) else None,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "alert": alert})


@app.delete("/api/alerts/<alert_id>")
def api_alerts_cancel(alert_id: str):
    client_id = (request.args.get("client_id") or "").strip()
    if not client_id:
        return jsonify({"ok": False, "error": "缺少 client_id"}), 400
    removed = alert_service.cancel_alert(alert_id, client_id=client_id)
    if not removed:
        return jsonify({"ok": False, "error": "找不到此提醒或已結束"}), 404
    return jsonify({"ok": True})


@app.get("/api/bus/route/<path:route_key>")
def api_bus_route_detail(route_key: str):
    lat, lon, ok = _parse_optional_coords()
    if not ok:
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    detail = bus_service.get_route_detail(route_key, user_lat=lat, user_lon=lon)
    if detail is None:
        return jsonify({"ok": False, "error": f"找不到路線 {route_key}"}), 404
    return jsonify({"ok": True, **detail})


@app.get("/api/mrt/stations")
def api_mrt_stations():
    system = request.args.get("system", "TRTC")
    lat, lon, ok = _parse_optional_coords()
    if not ok:
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    q = request.args.get("q", "")
    data = mrt_service.list_stations(system=system, lat=lat, lon=lon, query=q)
    return jsonify({"ok": True, **data})


@app.get("/api/mrt/station/<system>/<station_uid>")
def api_mrt_station_detail(system: str, station_uid: str):
    detail = mrt_service.get_station_detail(system=system, station_uid=station_uid)
    if detail is None:
        return jsonify({"ok": False, "error": f"找不到捷運站 {system}/{station_uid}"}), 404
    return jsonify({"ok": True, **detail})


@app.get("/api/transit/alerts")
def api_transit_alerts():
    from backend.services.transit_alerts import transit_alert_service

    systems = [s for s in request.args.get("systems", "").split(",") if s][:6]
    return jsonify({"ok": True, **transit_alert_service.get(systems)})


@app.get("/api/rail/stations")
def api_rail_stations():
    mode = request.args.get("mode", "THSR")
    lat, lon, ok = _parse_optional_coords()
    if not ok:
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    q = request.args.get("q", "")
    try:
        limit = max(1, min(300, int(request.args.get("limit", "300"))))
    except ValueError:
        limit = 300
    data = rail_service.list_stations(mode=mode, lat=lat, lon=lon, query=q, limit=limit)
    return jsonify({"ok": True, **data})


@app.get("/api/rail/liveboard/<mode>/<station_id>")
def api_rail_liveboard(mode: str, station_id: str):
    detail = rail_service.get_station_liveboard(mode=mode, station_id=station_id)
    if detail is None:
        return jsonify({"ok": False, "error": f"找不到車站 {mode}/{station_id}"}), 404
    return jsonify({"ok": True, **detail})


@app.get("/api/rail/timetable")
def api_rail_timetable():
    from backend.services.tdx_service import TdxRateLimitError

    mode = request.args.get("mode", "THSR")
    origin = request.args.get("origin", "")
    dest = request.args.get("dest", "")
    date_str = request.args.get("date", "")
    show_all = request.args.get("all") == "1"
    express_only = request.args.get("express") == "1"
    try:
        data = rail_service.search_timetable(
            mode=mode,
            origin_id=origin,
            dest_id=dest,
            date_str=date_str,
            show_all=show_all,
            express_only=express_only,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except TdxRateLimitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 429
    except Exception as exc:
        logger.warning("Rail timetable lookup failed: %s", exc)
        return jsonify({"ok": False, "error": "高鐵／台鐵時刻表暫時無法取得，請稍後再試"}), 502
    return jsonify({"ok": True, **data})


@app.get("/api/food/nearby")
def api_food_nearby():
    if config.GOOGLE_PLACES_API_KEY:
        blocked = _paid_api_pin_guard()
        if blocked is not None:
            return blocked
    ip = get_client_ip(request)
    if not rate_limiter.allow("food_nearby", ip, limit=30, window_sec=600):
        return jsonify({"ok": False, "error": "查詢過於頻繁，請稍後再試"}), 429

    lat = _parse_float_arg("lat", 25.0422)
    lon = _parse_float_arg("lon", 121.5082)
    radius = _parse_float_arg("radius", 500.0)
    if not _valid_lat_lon(lat, lon) or radius is None:
        return jsonify({"ok": False, "error": "無效的經緯度或半徑"}), 400
    category = request.args.get("category", "all")
    keyword = request.args.get("q", "")
    mode = request.args.get("mode", "all")
    # "Scan more" spends up to 6 extra Places calls, so it gets its own tighter limit.
    more = request.args.get("more") == "1" and rate_limiter.allow("food_more", ip, limit=10, window_sec=3600)
    osm_extra = request.args.get("osm_extra") == "1"
    data = food_service.search_nearby_food(
        lat=lat, lon=lon, radius_m=radius, category=category, keyword=keyword, mode=mode, more=more, osm_extra=osm_extra  # type: ignore[arg-type]
    )
    here = bool(data.get("budget_exhausted") or data.get("basic_fallback")) and places_budget.blocked_here(data.get("budget_sku"))
    return jsonify({"ok": True, "lat": lat, "lon": lon, **data, "quota_exhausted_here": here})


@app.get("/api/food/usage")
def api_food_usage():
    """Google / AI usage against the shared limits (the PIN gate also accepts the food app token)."""
    if _is_guest_request():
        return jsonify({"ok": False, "error": "親友訪客模式無法檢視用量"}), 403
    from backend.places_budget import PLACES_SKUS
    from backend.shared_budget import shared_counter

    if shared_counter.online():
        shared_counter.read_many([f"places_{s}" for s in PLACES_SKUS])
    return jsonify({"ok": True, "places": places_budget.status(), "gemini": gemini_budget.status()})


@app.get("/api/food/new-shops")
def api_food_new_shops():
    """List newly detected shops; runs the daily scan lazily if it is due."""
    if _is_guest_request():
        return jsonify({"ok": True, "restricted": True, "areas": [], "shops": [], "max_areas": 0})
    if config.GOOGLE_PLACES_API_KEY:
        blocked = _paid_api_pin_guard()
        if blocked is not None:
            return blocked
    ip = get_client_ip(request)
    allow_scan = rate_limiter.allow("new_shops_scan", ip, limit=10, window_sec=3600)
    return jsonify({"ok": True, **new_shop_service.get_new_shops(allow_scan=allow_scan)})


@app.post("/api/food/new-shops/scan")
def api_food_new_shops_scan():
    """Force a scan (for Cloud Scheduler); still limited to once an hour."""
    if _is_guest_request():
        return jsonify({"ok": False, "error": "親友訪客模式無法檢視或掃描新店監測區"}), 403
    if config.GOOGLE_PLACES_API_KEY:
        blocked = _paid_api_pin_guard()
        if blocked is not None:
            return blocked
    ip = get_client_ip(request)
    if not rate_limiter.allow("new_shops_force", ip, limit=3, window_sec=3600):
        return jsonify({"ok": False, "error": "掃描過於頻繁，請稍後再試"}), 429
    return jsonify({"ok": True, **new_shop_service.scan()})


@app.post("/api/food/watch-areas")
def api_food_watch_area_add():
    if _is_guest_request():
        return jsonify({"ok": False, "error": "親友訪客模式無法修改新店監測區"}), 403
    if config.GOOGLE_PLACES_API_KEY:
        blocked = _paid_api_pin_guard()
        if blocked is not None:
            return blocked
    ip = get_client_ip(request)
    if not rate_limiter.allow("watch_area", ip, limit=20, window_sec=600):
        return jsonify({"ok": False, "error": "操作過於頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    try:
        lat = float(body.get("lat"))
        lon = float(body.get("lon"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    if not (math.isfinite(lat) and math.isfinite(lon)) or not _valid_lat_lon(lat, lon):
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    try:
        data = new_shop_service.add_area(str(body.get("name") or ""), lat, lon)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **data})


@app.delete("/api/food/watch-areas/<area_id>")
def api_food_watch_area_remove(area_id: str):
    if _is_guest_request():
        return jsonify({"ok": False, "error": "親友訪客模式無法修改新店監測區"}), 403
    ip = get_client_ip(request)
    if not rate_limiter.allow("watch_area", ip, limit=20, window_sec=600):
        return jsonify({"ok": False, "error": "操作過於頻繁，請稍後再試"}), 429
    try:
        name = (request.args.get("name") or "").strip()
        data = new_shop_service.remove_area(area_id, name=name)
    except KeyError:
        return jsonify({"ok": False, "error": "找不到這個關注區域"}), 404
    except ValueError as exc:  # the copy shared by both hosts is unreachable
        return jsonify({"ok": False, "error": str(exc)}), 503
    return jsonify({"ok": True, **data})


def _analysis_quota_exhausted_here(data: dict) -> bool:
    """True when a part of the analysis is missing only because THIS host's share is spent."""
    if data.get("gemini_configured") and not data.get("ai_analysis") and gemini_budget.blocked_here():
        return True
    if data.get("places_configured") and data.get("place_id") and not data.get("place_details"):
        return places_budget.blocked_here("details_atmosphere")
    return False


@app.post("/api/food/analyze")
def api_food_analyze():
    blocked = _paid_api_pin_guard()
    if blocked is not None:
        return blocked

    ip = get_client_ip(request)
    if not rate_limiter.allow("food_analyze", ip, limit=15, window_sec=600):
        return jsonify({"ok": False, "error": "美食深度分析呼叫次數達上限，請 10 分鐘後再試"}), 429

    body = _json_dict_body()
    raw_lat = body.get("lat")
    raw_lon = body.get("lon")
    if raw_lat is not None and raw_lon is not None:
        try:
            lat_f = float(raw_lat)
            lon_f = float(raw_lon)
            if not _valid_lat_lon(lat_f, lon_f):
                return jsonify({"ok": False, "error": "無效的店家經緯度"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "無效的店家經緯度"}), 400
    elif raw_lat is not None or raw_lon is not None:
        return jsonify({"ok": False, "error": "無效的店家經緯度"}), 400
    else:
        lat_f = None
        lon_f = None

    try:
        data = food_service.analyze_place(
            place_id=body.get("place_id"),
            name=body.get("name", ""),
            address=body.get("address", ""),
            lat=lat_f,
            lon=lon_f,
            force_refresh=bool(body.get("force_refresh", False)),
            defer_when_ai_blocked=bool(body.get("defer_if_quota", False)),
        )
        return jsonify({"ok": True, **data, "quota_exhausted_here": _analysis_quota_exhausted_here(data)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        logger.exception("Unhandled error in /api/food/analyze")
        return jsonify({"ok": False, "error": "分析暫時失敗，請稍後再試"}), 500


@app.post("/api/food/enrich")
def api_food_enrich():
    """Free extra info for listed shops: Taipei hygiene grade, OSM cuisine/vegetarian/hours, closures."""
    ip = get_client_ip(request)
    if not rate_limiter.allow("food_enrich", ip, limit=60, window_sec=600):
        return jsonify({"ok": False, "error": "補充資料查詢太頻繁，請稍後再試"}), 429
    body = _json_dict_body()
    raw = body.get("places")
    if not isinstance(raw, list):
        return jsonify({"ok": False, "error": "places 必須是清單"}), 400
    places = []
    for item in raw[:80]:
        if not isinstance(item, dict):
            continue
        place = {
            "key": str(item.get("key") or item.get("place_id") or "")[:300],
            "place_id": str(item.get("place_id") or "")[:300] or None,
            "name": str(item.get("name") or "")[:80],
            "address": str(item.get("address") or "")[:160],
        }
        try:
            plat, plon = float(item.get("lat")), float(item.get("lon"))
            if _valid_lat_lon(plat, plon):
                place["lat"], place["lon"] = plat, plon
        except (TypeError, ValueError):
            pass
        if place["key"] and place["name"]:
            places.append(place)
    lat = lon = None
    try:
        if body.get("lat") is not None and body.get("lon") is not None:
            lat, lon = float(body["lat"]), float(body["lon"])
            if not _valid_lat_lon(lat, lon):
                lat = lon = None
        radius = max(150.0, min(float(body.get("radius") or 600), 2000.0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "無效的經緯度"}), 400
    try:
        extras, osm_pending = food_service.enrich(places, lat, lon, radius)
        return jsonify({"ok": True, "extras": extras, "osm_pending": osm_pending})
    except Exception:
        logger.exception("Unhandled error in /api/food/enrich")
        return jsonify({"ok": False, "error": "補充資料暫時無法取得"}), 500


@app.get("/")
def serve_index():
    return send_from_directory(config.FRONTEND_DIR, "index.html")


@app.get("/<path:asset_path>")
def serve_frontend_asset(asset_path: str):
    target = (config.FRONTEND_DIR / asset_path).resolve()
    if target.is_file() and str(target).startswith(str(config.FRONTEND_DIR.resolve())):
        return send_from_directory(config.FRONTEND_DIR, asset_path)
    return send_from_directory(config.FRONTEND_DIR, "index.html")


def main() -> None:
    host = "0.0.0.0"
    try:
        from waitress import serve  # type: ignore

        print(f"Starting Waitress server on http://127.0.0.1:{config.PORT}")
        serve(app, host=host, port=config.PORT, threads=8)
    except ImportError:
        app.run(host=host, port=config.PORT, debug=False)


if __name__ == "__main__":
    main()
