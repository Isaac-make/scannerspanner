"""Rate-limit handling shared by the free (keyless) sources.

A 429 is not evidence about the product, so it must never reject a candidate.
Sources retry with exponential backoff; if the limit persists they raise
RateLimited, the gate reports DATA_UNAVAILABLE_RETRY, and the scan re-checks
that ticker in a smaller retry queue (and carries leftovers to the next run).
"""
from __future__ import annotations

import logging
import random
import time
from typing import Callable, TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")


class RateLimited(Exception):
    """The source kept answering 429 / Too Many Requests after all retries."""

    def __init__(self, source: str, detail: str = ""):
        super().__init__(f"{source} rate-limited{': ' + detail if detail else ''}")
        self.source = source


def is_rate_limit(exc: BaseException) -> bool:
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 429:
        return True
    text = f"{exc.__class__.__name__} {exc}".lower()
    return "429" in text or "too many requests" in text or "toomanyrequests" in text or "too many 429" in text


def backoff_delay(attempt: int, base: float = 5.0, cap: float = 60.0) -> float:
    """5s, 10s, 20s, 40s ... (capped) plus up to 30% jitter."""
    d = min(cap, base * (2 ** attempt))
    return d + random.uniform(0, d * 0.3)


def with_backoff(source: str, fn: Callable[[], T], attempts: int = 4, base: float = 5.0) -> T:
    """Run fn; retry rate-limit errors with exponential backoff, re-raise others.

    Raises RateLimited if every attempt was rate-limited.
    """
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if not is_rate_limit(exc):
                raise
            last = exc
            if attempt < attempts - 1:
                wait = backoff_delay(attempt, base)
                log.warning("%s rate-limited (attempt %d/%d); backing off %.0fs", source, attempt + 1,
                            attempts, wait)
                time.sleep(wait)
    raise RateLimited(source, str(last)[:120])
