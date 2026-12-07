"""Thread-safe rate limiting shared by every worker thread in one process.

TokenBucket(rate, burst): at most `burst` calls back to back, then one every 1/rate seconds,
however many threads ask. Each caller reserves its own start time under the lock and sleeps
outside it, so threads queue in arrival order without holding the lock while they wait.

SEC: rate 7.5/s, burst 1, so any 1-second window (closed at both ends) holds at most 8 requests:
under SEC's 10/s fair-access limit and the scanner's own <= 8/s rule. Every SEC call in the package
goes through scanner.commerce.sec_revenue.LIMITER (an instance of this class).

host(name) gives one shared bucket per external site, so parallel workers stay polite to it:
Investegate 3/s, Yahoo Finance 8/s (Arctic Shift keeps its own spacing in sources.reddit).
"""
from __future__ import annotations

import threading
import time
from typing import Callable

SEC_RATE = 7.5


class TokenBucket:
    def __init__(self, rate: float, burst: int = 1, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be > 0 and burst >= 1")
        self.rate, self.burst, self.clock, self.sleep = float(rate), int(burst), clock, sleep
        self.interval = 1.0 / self.rate
        self._tat = None            # theoretical arrival time of the next call (GCRA)
        self._lock = threading.Lock()
        self.calls = 0

    def reserve(self) -> float:
        """The monotonic time at which this caller may start (never earlier than now)."""
        with self._lock:
            now = self.clock()
            tat = now if self._tat is None else max(self._tat, now)
            start = max(now, tat - (self.burst - 1) * self.interval)
            self._tat = tat + self.interval
            self.calls += 1
            return start

    def wait(self) -> None:
        start = self.reserve()
        delay = start - self.clock()
        if delay > 0:
            self.sleep(delay)


_HOSTS: dict[str, TokenBucket] = {}
_HOSTS_LOCK = threading.Lock()
HOST_RATES = {"investegate": 3.0, "yahoo": 8.0, "default": 8.0}


def host(name: str) -> TokenBucket:
    """One shared bucket per external site (created on first use)."""
    with _HOSTS_LOCK:
        if name not in _HOSTS:
            _HOSTS[name] = TokenBucket(HOST_RATES.get(name, HOST_RATES["default"]))
        return _HOSTS[name]
