"""Shared HTTP session with bounded timeouts and retries.

Every request made through `session()` / `get()` is capped, whatever timeout the
caller asks for:
  connect timeout  <= CONNECT_TIMEOUT seconds
  read timeout     <= MAX_READ_TIMEOUT seconds (per socket read)
  transport retries RETRY_TOTAL (5xx / connection errors only), backoff <= RETRY_BACKOFF_MAX
429s are NOT retried here and Retry-After is ignored (a server could ask for an hour);
they surface as HTTP errors and sources/ratelimit.py applies its own capped backoff.
`worst_case_seconds()` is the upper bound for one call on a server that answers slowly
but steadily, used by the tests and the run-time budget.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
BOT_UA = "social-arbitrage-scanner/1.0 (personal research tool)"

CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 15.0
MAX_READ_TIMEOUT = 20.0
RETRY_TOTAL = 2
RETRY_BACKOFF = 1.0
RETRY_BACKOFF_MAX = 4.0

_session: requests.Session | None = None


def bounded_timeout(timeout: Any) -> tuple[float, float]:
    """Clamp any requests-style timeout (None, number or (connect, read)) to the caps."""
    if timeout is None:
        return CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT
    if isinstance(timeout, (tuple, list)):
        c, r = timeout
        c = CONNECT_TIMEOUT if c is None else min(float(c), CONNECT_TIMEOUT)
        r = DEFAULT_READ_TIMEOUT if r is None else min(float(r), MAX_READ_TIMEOUT)
        return c, r
    return CONNECT_TIMEOUT, min(float(timeout), MAX_READ_TIMEOUT)


def make_retry() -> Retry:
    return Retry(
        total=RETRY_TOTAL,
        connect=RETRY_TOTAL,
        read=RETRY_TOTAL,
        status=RETRY_TOTAL,
        backoff_factor=RETRY_BACKOFF,
        backoff_max=RETRY_BACKOFF_MAX,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        respect_retry_after_header=False,
        raise_on_status=False,
    )


def worst_case_seconds() -> float:
    """Upper bound for one call: every attempt times out on connect + one read, plus backoff."""
    attempts = RETRY_TOTAL + 1
    backoff = sum(min(RETRY_BACKOFF_MAX, RETRY_BACKOFF * 2 ** i) for i in range(RETRY_TOTAL))
    return attempts * (CONNECT_TIMEOUT + MAX_READ_TIMEOUT) + backoff


class BoundedSession(requests.Session):
    def request(self, method, url, **kwargs):  # type: ignore[override]
        kwargs["timeout"] = bounded_timeout(kwargs.get("timeout"))
        return super().request(method, url, **kwargs)


def session() -> requests.Session:
    global _session
    if _session is None:
        s = BoundedSession()
        adapter = HTTPAdapter(max_retries=make_retry())
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers["User-Agent"] = BOT_UA
        _session = s
    return _session


def get(url: str, *, timeout: float = DEFAULT_READ_TIMEOUT, **kwargs: Any) -> requests.Response:
    resp = session().get(url, timeout=timeout, **kwargs)
    resp.raise_for_status()
    return resp


def polite_sleep(seconds: float = 1.0) -> None:
    time.sleep(seconds)
