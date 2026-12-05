"""Shared HTTP session with retries and polite defaults."""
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

_session: requests.Session | None = None


def session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "POST"),
            respect_retry_after_header=True,
        )
        s.mount("https://", HTTPAdapter(max_retries=retry))
        s.mount("http://", HTTPAdapter(max_retries=retry))
        s.headers["User-Agent"] = BOT_UA
        _session = s
    return _session


def get(url: str, *, timeout: float = 20, **kwargs: Any) -> requests.Response:
    resp = session().get(url, timeout=timeout, **kwargs)
    resp.raise_for_status()
    return resp


def polite_sleep(seconds: float = 1.0) -> None:
    time.sleep(seconds)
