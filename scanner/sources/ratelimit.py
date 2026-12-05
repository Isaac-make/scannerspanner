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


# Hard caps so one stubborn source can't eat the run: at most MAX_ATTEMPTS tries and
# MAX_TOTAL_WAIT seconds of sleeping per call, whatever the caller asks for.
MAX_ATTEMPTS = 3
MAX_DELAY = 20.0
MAX_TOTAL_WAIT = 30.0


def backoff_delay(attempt: int, base: float = 5.0, cap: float = MAX_DELAY) -> float:
    """5s, 10s, 20s ... (capped) plus up to 30% jitter."""
    d = min(cap, base * (2 ** attempt))
    return d + random.uniform(0, d * 0.3)


def with_backoff(source: str, fn: Callable[[], T], attempts: int = MAX_ATTEMPTS, base: float = 5.0,
                 max_wait: float = MAX_TOTAL_WAIT) -> T:
    """Run fn; retry rate-limit errors with exponential backoff, re-raise others.

    `attempts` is capped at MAX_ATTEMPTS and the total sleep at `max_wait` (itself capped at
    MAX_TOTAL_WAIT). Raises RateLimited if every attempt was rate-limited or the wait budget ran out.
    """
    attempts = max(1, min(attempts, MAX_ATTEMPTS))
    max_wait = min(max_wait, MAX_TOTAL_WAIT)
    waited = 0.0
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if not is_rate_limit(exc):
                raise
            last = exc
            if attempt < attempts - 1:
                wait = min(backoff_delay(attempt, base), max_wait - waited)
                if wait <= 0:
                    break
                log.warning("%s rate-limited (attempt %d/%d); backing off %.0fs", source, attempt + 1,
                            attempts, wait)
                time.sleep(wait)
                waited += wait
    raise RateLimited(source, str(last)[:120])
