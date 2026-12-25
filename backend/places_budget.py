"""Daily / monthly call budgets for metered APIs, so the app stays in the free tier.

Every Google Places request must call ``places_budget.require()`` (or
``try_consume``) first, and every Gemini request ``gemini_budget``. When a budget
is spent, callers fall back to free sources (OpenStreetMap / Photon) or show a
"free quota used up" notice. Cached answers never touch a budget.

Calls are counted *before* the request, so failed requests still count; that only
makes the guard more conservative. Counts live in the shared cache (Firestore in
production), keyed by Taiwan date, so they survive restarts. With two Cloud Run
instances a few calls could race past a cap; the defaults leave headroom for that.

Google Places gets one counter PER SKU (``PlacesBudgets``): each SKU has its own free
allowance, so e.g. place search no longer eats into the food-search allowance.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import backend.config as config
from backend.config import cache_store
from backend.shared_budget import shared_counter

TAIPEI_TZ = timezone(timedelta(hours=8))
BUDGET_TTL_SECONDS = 40 * 86400


class PlacesBudgetExceeded(RuntimeError):
    """Raised when a budget is spent; callers catch it to switch to a free fallback."""

    def __init__(self, message: str = "", sku: Optional[str] = None) -> None:
        super().__init__(message)
        self.sku = sku  # which Places SKU ran out (None for non-Places budgets)


def _today(now: Optional[datetime] = None) -> tuple[str, str]:
    dt = (now or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")


class ApiBudget:
    def __init__(
        self,
        cache_key: str,
        daily_limit: Callable[[], int],
        monthly_limit: Callable[[], int],
        label: str,
        official_usage: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
        total_daily_limit: Optional[Callable[[], int]] = None,
        total_monthly_limit: Optional[Callable[[], int]] = None,
        legacy_key: Optional[str] = None,
    ) -> None:
        self.cache_key = cache_key
        self._daily_limit = daily_limit
        self._monthly_limit = monthly_limit
        self.label = label
        # Google's own count across ALL hosts sharing the key, checked against the combined caps
        self._official_usage = official_usage
        self._total_daily = total_daily_limit
        self._total_monthly = total_monthly_limit
        # Counter this one replaced: its usage this month still counts (conservative)
        self._legacy_key = legacy_key
        self._lock = threading.Lock()

    def _official(self) -> Optional[dict[str, Any]]:
        if not self._official_usage:
            return None
        try:
            return self._official_usage()
        except Exception:
            return None

    def _official_blocks(self, calls: int, official: Optional[dict[str, Any]]) -> bool:
        if not official or not self._total_daily or not self._total_monthly:
            return False
        return (
            official.get("today", 0) + calls > self._total_daily()
            or official.get("month", 0) + calls > self._total_monthly()
        )

    def _load(self, now: Optional[datetime] = None) -> dict[str, Any]:
        day, month = _today(now)
        raw = cache_store.get(self.cache_key)
        if raw is None and self._legacy_key:
            raw = cache_store.get(self._legacy_key)
        state = dict(raw) if isinstance(raw, dict) else {}
        if state.get("month") != month:
            state = {"month": month, "month_count": 0, "day": day, "day_count": 0}
        elif state.get("day") != day:
            state = {**state, "day": day, "day_count": 0}
        state.setdefault("month_count", 0)
        state.setdefault("day_count", 0)
        return state

    def try_consume(self, calls: int = 1, now: Optional[datetime] = None) -> bool:
        """Reserve `calls` requests. Returns False (reserving nothing) if over budget."""
        if calls <= 0:
            return True
        official = self._official()  # outside the lock: may do a (cached) network read
        if self._official_blocks(calls, official):
            return False
        with self._lock:
            state = self._load(now)
            if (
                state["day_count"] + calls > self._daily_limit()
                or state["month_count"] + calls > self._monthly_limit()
            ):
                return False
            state["day_count"] += calls
            state["month_count"] += calls
            cache_store.set(self.cache_key, state, BUDGET_TTL_SECONDS)
            return True

    def refund(self, calls: int) -> None:
        """Give back calls reserved by try_consume() that were never sent."""
        if calls <= 0:
            return
        with self._lock:
            state = self._load()
            state["day_count"] = max(0, state["day_count"] - calls)
            state["month_count"] = max(0, state["month_count"] - calls)
            cache_store.set(self.cache_key, state, BUDGET_TTL_SECONDS)

    def require(self, calls: int = 1) -> None:
        if not self.try_consume(calls):
            raise PlacesBudgetExceeded(self.exhausted_message())

    def status(self, now: Optional[datetime] = None) -> dict[str, Any]:
        state = self._load(now)
        daily, monthly = self._daily_limit(), self._monthly_limit()
        official = self._official()
        out: dict[str, Any] = {
            "used_today": state["day_count"],
            "daily_limit": daily,
            "used_month": state["month_count"],
            "monthly_limit": monthly,
            "exhausted": state["day_count"] >= daily
            or state["month_count"] >= monthly
            or self._official_blocks(1, official),
        }
        if self._official_usage:
            out["google"] = official  # None when not available yet / not configured
            if self._total_daily and self._total_monthly:
                out["total_daily_limit"] = self._total_daily()
                out["total_monthly_limit"] = self._total_monthly()
        return out

    def blocked_here(self) -> bool:
        """This host's own share is spent, but the shared total (if tracked) still has room.

        The other host may then still serve the request within the same free allowance, so the
        app can send it there instead (see ``quota_exhausted_here`` in app.py).
        """
        state = self._load()
        if state["day_count"] < self._daily_limit() and state["month_count"] < self._monthly_limit():
            return False
        return not self._official_blocks(1, self._official())

    def exhausted_message(self) -> str:
        s = self.status()
        g = s.get("google") or {}
        if g and s.get("total_monthly_limit") and g.get("month", 0) >= s["total_monthly_limit"]:
            return f"本月 {self.label} 免費額度（兩台主機合計）已用完，下個月自動恢復"
        if s["used_month"] >= s["monthly_limit"]:
            return f"本月 {self.label} 免費額度已用完，下個月自動恢復"
        return f"今天的 {self.label} 免費額度已用完，明天自動恢復"


OFFLINE_MESSAGE = "暫時無法確認 Google 免費額度還剩多少，為避免超用先不查詢，請約 1 分鐘後再試"


class SharedApiBudget(ApiBudget):
    """A Places SKU counted on ONE Firestore counter shared by both hosts (shared_budget.py).

    Online: the shared total (80% of the SKU's free allowance) is the only cap, so either
    host may use all of it. Offline (Firestore unreachable): this host falls back to its
    fixed share, counted from the last shared value it saw plus what it used since; those
    calls are added to the shared counter when it is reachable again. Without credentials
    at all it behaves exactly like ApiBudget (fixed shares, local counter).
    """

    def __init__(
        self,
        *args: Any,
        shared_key: str,
        shared_total: Callable[[], tuple[int, int]],
        method_usage: Callable[[], Optional[dict[str, Any]]],
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.shared_key = shared_key
        self._shared_total = shared_total
        self._method_usage = method_usage

    def _load(self, now: Optional[datetime] = None) -> dict[str, Any]:
        state = super()._load(now)
        if state.get("pending_day_of") != state["day"]:
            state["pending_day"] = 0
            state["pending_day_of"] = state["day"]
        if state.get("pending_month_of") != state["month"]:
            state["pending_month"] = 0
            state["pending_month_of"] = state["month"]
        return state

    def _seen(self, state: dict[str, Any]) -> tuple[int, int]:
        """(today, month) on the shared counter as far as this host knows, incl. offline calls."""
        seen = state.get("seen") or {}
        if seen.get("month") == state["month"]:
            month = int(seen.get("month_count") or 0) + int(state.get("pending_month") or 0)
        else:
            month = state["month_count"]
        if seen.get("day") == state["day"]:
            day = int(seen.get("day_count") or 0) + int(state.get("pending_day") or 0)
        else:
            day = state["day_count"]
        return day, month

    def _fallback_allows(self, state: dict[str, Any], calls: int) -> bool:
        day, month = self._seen(state)
        return day + calls <= self._daily_limit() and month + calls <= self._monthly_limit()

    def _seed(self, state: dict[str, Any], usage: Optional[dict[str, Any]]) -> tuple[int, int]:
        """Usage before the shared counter existed this month: the larger of ours and Google's."""
        u = usage or {}
        return (
            max(state["day_count"], int(u.get("today") or 0)),
            max(state["month_count"], int(u.get("month") or 0)),
        )

    def _shared_call(
        self,
        state: dict[str, Any],
        calls: int,
        flush_m: int,
        flush_d: int,
        usage: Optional[dict[str, Any]] = None,
    ) -> Optional[tuple[bool, dict]]:
        total_d, total_m = self._shared_total()
        seed_d, seed_m = self._seed(state, usage)
        return shared_counter.consume(
            self.shared_key,
            calls,
            day=state["day"],
            month=state["month"],
            daily_limit=total_d,
            monthly_limit=total_m,
            flush_month=flush_m,
            flush_day=flush_d,
            seed_month=seed_m,
            seed_day=seed_d,
        )

    @staticmethod
    def _remember(state: dict[str, Any], doc: dict[str, Any]) -> None:
        state["pending_month"] = 0
        state["pending_day"] = 0
        state["seen"] = {k: doc.get(k) for k in ("month", "day", "month_count", "day_count")}

    def try_consume(self, calls: int = 1, now: Optional[datetime] = None) -> bool:
        if calls <= 0:
            return True
        if not shared_counter.configured():
            return super().try_consume(calls, now=now)
        official = self._official()
        if self._official_blocks(calls, official):
            return False
        # Fetch method usage BEFORE acquiring self._lock so network I/O never blocks other callers
        method_usage = self._method_usage()
        with self._lock:
            state = self._load(now)
            prev_snapshot = (state.get("day_count"), state.get("month_count"), state.get("pending_day"), state.get("pending_month"), dict(state.get("seen") or {}))
            res = self._shared_call(state, calls, state["pending_month"], state["pending_day"], usage=method_usage)
            if res is not None:
                allowed, doc = res
                self._remember(state, doc)
            else:
                allowed = self._fallback_allows(state, calls)
                if allowed:
                    state["pending_month"] += calls
                    state["pending_day"] += calls
            if allowed:
                state["day_count"] += calls
                state["month_count"] += calls
            cur_snapshot = (state.get("day_count"), state.get("month_count"), state.get("pending_day"), state.get("pending_month"), dict(state.get("seen") or {}))
            if cur_snapshot != prev_snapshot:
                cache_store.set(self.cache_key, state, BUDGET_TTL_SECONDS)
            return allowed

    def refund(self, calls: int) -> None:
        if calls <= 0:
            return
        if not shared_counter.configured():
            return super().refund(calls)
        method_usage = self._method_usage()
        with self._lock:
            state = self._load()
            res = self._shared_call(state, 0, state["pending_month"] - calls, state["pending_day"] - calls, usage=method_usage)
            if res is not None:
                self._remember(state, res[1])
            else:
                state["pending_month"] = max(0, state["pending_month"] - calls)
                state["pending_day"] = max(0, state["pending_day"] - calls)
            state["day_count"] = max(0, state["day_count"] - calls)
            state["month_count"] = max(0, state["month_count"] - calls)
            cache_store.set(self.cache_key, state, BUDGET_TTL_SECONDS)

    def status(self, now: Optional[datetime] = None) -> dict[str, Any]:
        out = super().status(now)
        if not shared_counter.configured():
            out["mode"] = "local"
            return out
        state = self._load(now)
        total_d, total_m = self._shared_total()
        online = shared_counter.online()
        doc = shared_counter.read(self.shared_key) if online else None
        if doc is not None:
            month = int(doc.get("month_count") or 0) if doc.get("month") == state["month"] else 0
            day = int(doc.get("day_count") or 0) if doc.get("day") == state["day"] and month else 0
            exhausted = day >= total_d or month >= total_m
            hosts = {h: int((v or {}).get("month_count") or 0) for h, v in (doc.get("hosts") or {}).items()} if month else {}
        else:
            day, month = self._seen(state)
            exhausted = not self._fallback_allows(state, 1)
            hosts = {}
        out.update(
            {
                "mode": "shared" if online else "shared_offline",
                "host_used_today": out["used_today"],
                "host_used_month": out["used_month"],
                "used_today": day,
                "used_month": month,
                "daily_limit": total_d if online else self._daily_limit(),
                "monthly_limit": total_m if online else self._monthly_limit(),
                "hosts_month": hosts,
                "exhausted": exhausted or self._official_blocks(1, self._official()),
            }
        )
        return out

    def blocked_here(self) -> bool:
        if not shared_counter.configured():
            return super().blocked_here()
        if shared_counter.online():
            return False  # one shared pool: the other host has nothing extra
        state = self._load()
        if self._fallback_allows(state, 1):
            return False
        return not self._official_blocks(1, self._official())

    def exhausted_message(self) -> str:
        if not shared_counter.configured():
            return super().exhausted_message()
        s = self.status()
        total_d, total_m = self._shared_total()
        room_when_last_seen = s["used_today"] < total_d and s["used_month"] < total_m
        if s.get("mode") == "shared_offline" and room_when_last_seen and self.blocked_here():
            return OFFLINE_MESSAGE  # not used up: we just can't check, so we don't spend
        scope = "兩台主機合計" if s.get("mode") == "shared" else "這台主機的份額"
        if s["used_month"] >= s["monthly_limit"]:
            return f"本月 {self.label} 免費額度（{scope}）已用完，下個月自動恢復"
        return f"今天的 {self.label} 免費額度（{scope}）已用完，明天自動恢復"


def _google_places_usage() -> Optional[dict[str, Any]]:
    from backend.google_usage import get_google_places_usage  # lazy: avoids import cycle

    return get_google_places_usage()


# Places API (New) SKUs this app can trigger: key -> (label, API method, free calls/month).
# A request is billed as ONE SKU: the highest tier of any field in its field mask.
PLACES_SKUS: dict[str, tuple[str, str, int]] = {
    "nearby_enterprise": ("附近美食搜尋＋新店偵測", "SearchNearby", 1000),
    "nearby_atmosphere": ("聚餐模式附近搜尋", "SearchNearby", 1000),
    "nearby_pro": ("附近美食「最近」那一輪（基本欄位）", "SearchNearby", 5000),
    "text_enterprise": ("關鍵字找美食＋新店偵測", "SearchText", 1000),
    "text_atmosphere": ("聚餐模式關鍵字", "SearchText", 1000),
    "text_pro": ("地點搜尋", "SearchText", 5000),
    "details_atmosphere": ("店家評論（AI 分析）", "GetPlace", 1000),
}
DEFAULT_PLACES_SKU = "nearby_enterprise"
LEGACY_PLACES_KEY = "places_budget:v1"  # the old single shared counter
PLACES_METHODS = ("SearchNearby", "SearchText", "GetPlace")


BILLING_STOP_MESSAGE = "Google 帳單出現 Places 費用，本月已自動停用 Google 地圖查詢（改用免費來源），請到設定頁查看帳單對帳"


def places_billing_stop() -> bool:
    """The billing export shows Places costing money this month: stop every Places call."""
    try:
        from backend.billing_export import get_billing_usage, places_charged  # lazy: avoids import cycle

        return places_charged(get_billing_usage())
    except Exception:
        return False


def places_sku_for(kind: str, tier: str) -> str:
    """SKU of a "nearby" / "text" search given the food field tier ("pro" / "full" / "group")."""
    level = {"pro": "pro", "group": "atmosphere"}.get(tier, "enterprise")
    return f"{kind}_{level}"


def _capped(value: int, ceiling: Optional[int]) -> int:
    return value if ceiling is None else min(value, ceiling)


class PlacesBudgets:
    """One ApiBudget per Places SKU, since Google gives each SKU its own free allowance.

    Google's official count (Cloud Monitoring) can only be split by API method, not by
    SKU, so the cross-host check works per method: SearchNearby / SearchText / GetPlace
    usage must stay under the summed safe totals of that method's SKUs. Each SKU itself
    is held to its cap by this host's counter, and the home + cloud shares add up to at
    most 80% of that SKU's free allowance.
    """

    def __init__(self) -> None:
        self.skus: dict[str, ApiBudget] = {}
        for key, (label, method, free) in PLACES_SKUS.items():
            self.skus[key] = SharedApiBudget(
                f"places_budget:v2:{key}",
                (lambda f=free: _capped(config.places_sku_host_limits(f)[0], config.PLACES_DAILY_LIMIT)),
                (lambda f=free: _capped(config.places_sku_host_limits(f)[1], config.PLACES_MONTHLY_LIMIT)),
                f"Google 地圖（{label}）",
                official_usage=(lambda m=method: self.method_usage(m)),
                total_daily_limit=(lambda m=method: self.method_cap(m)[0]),
                total_monthly_limit=(lambda m=method: self.method_cap(m)[1]),
                legacy_key=LEGACY_PLACES_KEY,
                shared_key=f"places_{key}",
                shared_total=(
                    lambda f=free: (
                        _capped(config.places_sku_total(f)[0], config.PLACES_DAILY_LIMIT),
                        _capped(config.places_sku_total(f)[1], config.PLACES_MONTHLY_LIMIT),
                    )
                ),
                method_usage=(lambda m=method: self.method_usage(m)),
            )

    # ---- Google's official usage, per API method ----
    def _official(self) -> Optional[dict[str, Any]]:
        try:
            return _google_places_usage()
        except Exception:
            return None

    def method_usage(self, method: str) -> Optional[dict[str, Any]]:
        official = self._official()
        if not official:
            return None
        by_method = official.get("by_method")
        if isinstance(by_method, dict):
            m = by_method.get(method) or {}
        else:
            m = official  # older report without the split: count ALL Places calls (safe side)
        return {"today": int(m.get("today") or 0), "month": int(m.get("month") or 0), "as_of": official.get("as_of")}

    @staticmethod
    def _method_frees(method: str) -> list[int]:
        frees = []
        for key, (_label, m, free) in PLACES_SKUS.items():
            if m != method:
                continue
            frees.append(free)
        return frees

    def method_cap(self, method: str) -> tuple[int, int]:
        daily = monthly = 0
        for free in self._method_frees(method):
            d, mo = config.places_sku_total(free)
            daily, monthly = daily + d, monthly + mo
        return daily, monthly

    # ---- Spending ----
    def _budget(self, sku: Optional[str]) -> ApiBudget:
        return self.skus.get(sku or DEFAULT_PLACES_SKU) or self.skus[DEFAULT_PLACES_SKU]

    def try_consume(self, calls: int = 1, sku: Optional[str] = None, now: Optional[datetime] = None) -> bool:
        if calls > 0 and places_billing_stop():
            return False
        return self._budget(sku).try_consume(calls, now=now)

    def require(self, calls: int = 1, sku: Optional[str] = None) -> None:
        if not self.try_consume(calls, sku=sku):
            raise PlacesBudgetExceeded(self.exhausted_message(sku), sku or DEFAULT_PLACES_SKU)

    def reserve(self, wants: dict[str, int]) -> Optional[str]:
        """Reserve calls on several SKUs, all or nothing. Returns the SKU that is spent, or None."""
        done: list[tuple[str, int]] = []
        for sku, calls in wants.items():
            if not self.try_consume(calls, sku=sku):
                for prev, n in done:
                    self._budget(prev).refund(n)
                return sku
            done.append((sku, calls))
        return None

    def blocked_here(self, sku: Optional[str] = None) -> bool:
        if places_billing_stop():
            return False  # the other host stops too: don't send the request there
        return self._budget(sku).blocked_here()

    def exhausted_message(self, sku: Optional[str] = None) -> str:
        if places_billing_stop():
            return BILLING_STOP_MESSAGE
        return self._budget(sku).exhausted_message()

    def status(self) -> dict[str, Any]:
        skus: dict[str, Any] = {}
        for key, budget in self.skus.items():
            label, method, free = PLACES_SKUS[key]
            st = budget.status()
            for k in ("google", "total_daily_limit", "total_monthly_limit"):
                st.pop(k, None)  # reported once per method below
            in_use = True
            skus[key] = {**st, "label": label, "method": method, "free_monthly": free, "in_use": in_use}
        tight_key = max(skus, key=lambda k: skus[k]["used_month"] / max(1, skus[k]["monthly_limit"]))
        tight = skus[tight_key]
        official = self._official()
        methods = {}
        for method in PLACES_METHODS:
            d, mo = self.method_cap(method)
            split = bool(official) and isinstance(official.get("by_method"), dict)
            methods[method] = {"daily_limit": d, "monthly_limit": mo, "google": self.method_usage(method) if split else None}
        return {
            # Summary of the tightest SKU, so older app versions' settings page still works
            "used_today": tight["used_today"],
            "daily_limit": tight["daily_limit"],
            "used_month": tight["used_month"],
            "monthly_limit": tight["monthly_limit"],
            "exhausted": tight["exhausted"] or places_billing_stop(),
            "tightest": tight_key,
            "billing_stop": places_billing_stop(),
            "shared": {
                "configured": shared_counter.configured(),
                "online": shared_counter.online(),
                "error": shared_counter.last_error(),
            },
            "skus": skus,
            "methods": methods,
            "google": official,  # the home PC's google_usage.py reads this from the cloud
            "total_daily_limit": sum(m["daily_limit"] for m in methods.values()),
            "total_monthly_limit": sum(m["monthly_limit"] for m in methods.values()),
        }


places_budget = PlacesBudgets()
gemini_budget = ApiBudget(
    "gemini_budget:v1",
    lambda: config.GEMINI_DAILY_LIMIT,
    lambda: config.GEMINI_MONTHLY_LIMIT,
    "AI 分析",
)
# Gemini calls of the mail-digest Apps Script, reported via /api/usage/gemini-external
gemini_mail_budget = SharedApiBudget(
    "gemini_mail_budget:v1",
    lambda: config.gemini_mail_host_limits()[0],
    lambda: config.gemini_mail_host_limits()[1],
    "外部程式（共用 Gemini 金鑰）",
    shared_key="gemini_mail",
    shared_total=lambda: (config.GEMINI_MAIL_DAILY_LIMIT, config.GEMINI_MAIL_MONTHLY_LIMIT),
    method_usage=lambda: None,
)
exa_budget = ApiBudget(
    "exa_budget:v1",
    lambda: config.EXA_DAILY_LIMIT,
    lambda: config.EXA_MONTHLY_LIMIT,
    "網路食記搜尋（Exa）",
)
tavily_budget = ApiBudget(
    "tavily_budget:v1",
    lambda: config.TAVILY_DAILY_LIMIT,
    lambda: config.TAVILY_MONTHLY_LIMIT,
    "網路食記搜尋（Tavily）",
)
