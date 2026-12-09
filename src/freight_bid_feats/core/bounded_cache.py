"""Thread-safe bounded LRU cache used by feature adapters and row packers.

The旺季混批 runtime processes tens of thousands of unique quotes per batch.
The previous content-addressed dicts retained every entry for the whole process
lifetime, so RSS grew without bound ("内存越跑越高"). ``BoundedLRUCache`` keeps
the hot working set (default 4096 entries) while preserving the exact same
``get`` / ``setitem`` / ``clear`` / ``len`` surface as a plain dict.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Any


def default_cache_max_entries() -> int | None:
    """Resolve the cache cap from ``FREIGHT_CACHE_MAX_ENTRIES``.

    ``0`` (or a negative value) means unbounded, matching the legacy behaviour
    for callers that explicitly opt in.
    """
    raw = os.environ.get("FREIGHT_CACHE_MAX_ENTRIES", "4096").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 4096
    return None if value <= 0 else value


class BoundedLRUCache:
    """Small thread-safe LRU map with an optional entry cap."""

    def __init__(self, max_entries: int | None = None, name: str = "lru") -> None:
        self._name = name
        self._max_entries = (
            max_entries if max_entries is not None else default_cache_max_entries()
        )
        self._store: "OrderedDict[str, Any]" = OrderedDict()
        self._lock = threading.RLock()
        self.evictions = 0

    @property
    def max_entries(self) -> int | None:
        return self._max_entries

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key not in self._store:
                return default
            self._store.move_to_end(key)
            return self._store[key]

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            value = self._store[key]
            self._store.move_to_end(key)
            return value

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = value
            if self._max_entries is not None:
                while len(self._store) > self._max_entries:
                    self._store.popitem(last=False)
                    self.evictions += 1

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._store

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def stats(self) -> dict[str, int | str | None]:
        with self._lock:
            return {
                "name": self._name,
                "entries": len(self._store),
                "max_entries": self._max_entries if self._max_entries is not None else "unbounded",
                "evictions": self.evictions,
            }
