"""Free web search for the AI food analysis: Exa first, then Tavily.

Free Gemini models can no longer search the web themselves, so we look up recent food blog
posts here and hand the snippets to the AI. Each provider has its own daily/monthly budget
(places_budget.py); both accounts have no card on file, so even past the budget they would only
refuse requests, never charge. Results are cached for 7 days per query.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from typing import Any, Optional

import requests

import backend.config as config
from backend.config import cache_store
from backend.http_client import pooled_post
from backend.places_budget import exa_budget, tavily_budget

logger = logging.getLogger(__name__)

EXA_URL = "https://api.exa.ai/search"
TAVILY_URL = "https://api.tavily.com/search"
SEARCH_CACHE_PREFIX = "web_search:v2:"
SEARCH_CACHE_SECONDS = 7 * 86400
MAX_ARTICLES = 6
SNIPPET_CHARS = 500
FAIL_COOLDOWN_SECONDS = 300
# Taiwanese food platforms searched first; only when they give fewer than MIN_TARGETED
# articles is one more (unrestricted) search spent on the same provider.
TW_FOOD_SITES = {
    "ifoodie.tw": "愛食記",
    "pixnet.net": "痞客邦",
    "ptt.cc": "PTT",
    "dcard.tw": "Dcard",
    "walkerland.com.tw": "窩客島",
    "popdaily.com.tw": "PopDaily",
}
MIN_TARGETED = 2
EMPTY_CACHE_SECONDS = 2 * 86400  # nothing found: don't search the same shop again for 2 days

_AREA_RE = re.compile(r"(?:台北市|臺北市|新北市|基隆市|桃園市)?[一-鿿]{1,3}區")
_down_until: dict[str, float] = {}
_down_lock = threading.Lock()


def _area_of(address: str) -> str:
    m = _AREA_RE.search(address or "")
    return m.group(0) if m else ""


def build_query(name: str, address: str) -> str:
    return " ".join(p for p in (name.strip(), _area_of(address), "食記 必點") if p)


def site_label(url: str) -> str:
    """Short platform name for an article link ('痞客邦', 'PTT'…), else the bare host."""
    host = re.sub(r"^https?://", "", url or "").split("/")[0].split(":")[0].lower()
    for domain, label in TW_FOOD_SITES.items():
        if host == domain or host.endswith("." + domain):
            return label
    return host[4:] if host.startswith("www.") else host


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:SNIPPET_CHARS]


def _search_exa(query: str, domains: Optional[list[str]] = None) -> list[dict[str, str]]:
    body: dict[str, Any] = {
        "query": query,
        "numResults": MAX_ARTICLES,
        "type": "auto",
        "contents": {"highlights": {"numSentences": 3, "highlightsPerUrl": 2}},
    }
    if domains:
        body["includeDomains"] = domains
    resp = pooled_post(
        requests,
        EXA_URL,
        headers={"x-api-key": config.EXA_API_KEY},
        json=body,
        timeout=(4, 12),
    )
    resp.raise_for_status()
    out = []
    for r in resp.json().get("results") or []:
        snippet = _clean(" ".join(r.get("highlights") or []) or r.get("text") or "")
        if r.get("url") and snippet:
            out.append(
                {
                    "title": _clean(r.get("title") or r["url"])[:120],
                    "url": r["url"],
                    "published": (r.get("publishedDate") or "")[:10],
                    "snippet": snippet,
                }
            )
    return out


def _search_tavily(query: str, domains: Optional[list[str]] = None) -> list[dict[str, str]]:
    body: dict[str, Any] = {"query": query, "search_depth": "basic", "max_results": MAX_ARTICLES}
    if domains:
        body["include_domains"] = domains
    resp = pooled_post(
        requests,
        TAVILY_URL,
        headers={"Authorization": f"Bearer {config.TAVILY_API_KEY}"},
        json=body,
        timeout=(4, 12),
    )
    resp.raise_for_status()
    out = []
    for r in resp.json().get("results") or []:
        snippet = _clean(r.get("content") or "")
        if r.get("url") and snippet:
            out.append(
                {
                    "title": _clean(r.get("title") or r["url"])[:120],
                    "url": r["url"],
                    "published": (r.get("published_date") or "")[:10],
                    "snippet": snippet,
                }
            )
    return out


def _providers() -> list[tuple[str, Any, Any]]:
    out = []
    if config.EXA_API_KEY:
        out.append(("exa", exa_budget, _search_exa))
    if config.TAVILY_API_KEY:
        out.append(("tavily", tavily_budget, _search_tavily))
    return out


def has_providers() -> bool:
    return bool(_providers())


def search_food_articles(name: str, address: str) -> tuple[list[dict[str, str]], Optional[str]]:
    """Return (articles, provider). Empty list when nothing is configured, spent or found."""
    name = (name or "").strip()
    if not name:
        return [], None
    query = build_query(name, address)
    cache_key = SEARCH_CACHE_PREFIX + hashlib.sha1(query.encode("utf-8")).hexdigest()[:20]
    cached = cache_store.get(cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("articles"), list):
        return cached["articles"], cached.get("provider")

    searched = False
    for provider, budget, fetch in _providers():
        with _down_lock:
            if _down_until.get(provider, 0) > time.time():
                continue
        if not budget.try_consume(1):
            continue
        try:
            articles = fetch(query, list(TW_FOOD_SITES))
            if len(articles) < MIN_TARGETED and budget.try_consume(1):
                seen = {a["url"] for a in articles}
                articles += [a for a in fetch(query, None) if a["url"] not in seen]
            articles = [{**a, "site": site_label(a["url"])} for a in articles[:MAX_ARTICLES]]
            searched = True
        except Exception as exc:
            logger.warning("Web search via %s failed: %s", provider, exc.__class__.__name__)
            with _down_lock:
                _down_until[provider] = time.time() + FAIL_COOLDOWN_SECONDS
            continue
        if articles:
            cache_store.set(cache_key, {"articles": articles, "provider": provider}, SEARCH_CACHE_SECONDS)
            return articles, provider
    if searched:  # a provider answered "nothing": remember that instead of asking again
        cache_store.set(cache_key, {"articles": [], "provider": None}, EMPTY_CACHE_SECONDS)
    return [], None
