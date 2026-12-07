"""Shared thread-safe HTTP connection pool for backend services.

Routes live traffic through a pooled requests.Session (reusing TCP + TLS connections),
while honoring module-level `requests.get`/`requests.post` monkeypatches in unit tests.
"""

from __future__ import annotations

import threading
from typing import Any

import requests
from requests.adapters import HTTPAdapter

_ORIG_GET = requests.get
_ORIG_POST = requests.post

_session_lock = threading.Lock()
_session: requests.Session | None = None


def get_session() -> requests.Session:
    global _session
    if _session is not None:
        return _session
    with _session_lock:
        if _session is None:
            s = requests.Session()
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            _session = s
        return _session


def pooled_get(requests_mod: Any, url: str, **kwargs: Any) -> requests.Response:
    if getattr(requests_mod, "get", None) is _ORIG_GET:
        return get_session().get(url, **kwargs)
    return requests_mod.get(url, **kwargs)


def pooled_post(requests_mod: Any, url: str, **kwargs: Any) -> requests.Response:
    if getattr(requests_mod, "post", None) is _ORIG_POST:
        return get_session().post(url, **kwargs)
    return requests_mod.post(url, **kwargs)
