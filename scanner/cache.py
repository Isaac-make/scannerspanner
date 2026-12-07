"""In-run shared cache: thread-safe, time-limited, single-flight.

get_or_set(key, fn, ttl): the first thread to ask for `key` runs fn(); threads asking for the same key
meanwhile wait for that one result instead of sending a duplicate request; later callers get the
cached value until it is `ttl` seconds old. Failures are never cached (the next caller retries),
and the exception reaches every waiting caller.

RUN is the process-wide instance: two engines in one run asking for the same ticker's price history,
company info or feed make one network request between them.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Hashable


class TTLCache:
    def __init__(self, ttl: float = 900.0, clock: Callable[[], float] = time.monotonic, max_items: int = 20000):
        self.ttl, self.clock, self.max_items = float(ttl), clock, max_items
        self._data: dict[Hashable, tuple[float, Any]] = {}
        self._inflight: dict[Hashable, threading.Event] = {}
        self._errors: dict[Hashable, BaseException] = {}
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get_or_set(self, key: Hashable, fn: Callable[[], Any], ttl: float | None = None) -> Any:
        ttl = self.ttl if ttl is None else float(ttl)
        while True:
            with self._lock:
                hit = self._data.get(key)
                if hit is not None and self.clock() - hit[0] < ttl:
                    self.hits += 1
                    return hit[1]
                ev = self._inflight.get(key)
                if ev is None:  # we fetch
                    ev = self._inflight[key] = threading.Event()
                    self.misses += 1
                    break
            ev.wait()  # another thread is fetching this key: share its result
            with self._lock:
                err = self._errors.get(key)
                hit = self._data.get(key)
            if hit is not None:
                with self._lock:
                    self.hits += 1
                return hit[1]
            if err is not None:
                raise err
        try:
            value = fn()
        except BaseException as exc:
            with self._lock:
                self._errors[key] = exc
                self._inflight.pop(key).set()
            raise
        with self._lock:
            if len(self._data) >= self.max_items:
                self._data.pop(next(iter(self._data)))
            self._data[key] = (self.clock(), value)
            self._errors.pop(key, None)
            self._inflight.pop(key).set()
        return value

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._errors.clear()
            self.hits = self.misses = 0


RUN = TTLCache()
