"""One JSON document shared by BOTH hosts in Firestore (new-shop watch areas and scan results).

Uses the same connection as the shared counters. The home PC creates the document from its own
data; the cloud only joins once it exists, so the owner's areas are never replaced by an older copy.
"""

from __future__ import annotations

import time
from typing import Any, Optional

import backend.config as config
from backend.config import CacheStore
from backend.shared_budget import shared_counter

COLLECTION = "shared_state"


class SharedStateOffline(ValueError):
    """The shared copy exists for this setup but can't be reached right now."""

    def __init__(self) -> None:
        super().__init__("暫時連不上兩台共用的資料，請稍後再試")


class SharedDoc:
    def __init__(self, name: str) -> None:
        self._name = name
        self._joined = False  # this host has seen the shared document

    def _ref(self) -> tuple[Any, Any, Any]:
        got = shared_counter.client_and_runner()
        if got is None:
            raise SharedStateOffline()
        client, run = got
        return client, client.collection(COLLECTION).document(self._name), run

    def _call(self, run: Any, fn: Any) -> Any:
        try:
            return run(fn)
        except Exception as exc:
            shared_counter.note_error(exc)
            raise SharedStateOffline() from exc

    def read(self, seed: Any) -> Optional[Any]:
        """Current shared value; None = not shared, use this host's own copy. Raises when offline."""
        if not shared_counter.configured():
            return None
        _client, ref, run = self._ref()
        snap = self._call(run, lambda: ref.get(timeout=5.0))
        if snap.exists:
            self._joined = True
            return CacheStore._decode_firestore_value(snap.to_dict() or {})
        if config.HOST_ROLE != "home":
            return None
        value = seed()
        self._joined = True
        self.write(value)
        return value

    def write(self, value: Any, *, release: bool = False) -> None:
        """Save for both hosts (no-op when not shared). ``release`` ends this host's claim."""
        if not self._joined:
            return
        _client, ref, run = self._ref()
        encoded = CacheStore._encode_firestore_value(value)
        if encoded is None:
            raise ValueError("資料太大，無法儲存")
        doc = {"value_gz": None, "value_json": None, **encoded, "updated_at": time.time(), "updated_by": config.HOST_ROLE}
        if release:
            doc["claimed_at"] = 0
        self._call(run, lambda: ref.set(doc, merge=True, timeout=5.0))

    def claim(self, seconds: float) -> bool:
        """Only one host may do the work (a paid scan) at a time; False = the other one has it."""
        if not self._joined:
            return True
        client, ref, run = self._ref()
        from google.cloud import firestore  # type: ignore

        @firestore.transactional
        def _txn(transaction: Any) -> bool:
            snap = ref.get(transaction=transaction)
            now = time.time()
            if now - float((snap.to_dict() or {}).get("claimed_at") or 0) < seconds:
                return False
            transaction.set(ref, {"claimed_at": now}, merge=True)
            return True

        return bool(self._call(run, lambda: _txn(client.transaction())))
