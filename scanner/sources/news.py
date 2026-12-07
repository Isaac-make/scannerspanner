"""Google News RSS search (free, no key). Used for three things:
  * financial-press mentions (Information Parity gate)
  * guidance-cut headlines (Falling Knife guard)
  * consumer press buzz + retailer stockout reports
"""
from __future__ import annotations

import logging
import random
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
from typing import Optional
from urllib.parse import urlparse

from .. import http

log = logging.getLogger(__name__)

RSS = "https://news.google.com/rss/search"


# ---- pacing, retry and in-run cache -------------------------------------------------------------
# Commerce workers search in parallel; each used to sleep 0.8s after its own request, so N workers
# hit news.google.com N times per 0.8s and some queries came back 429 (17 in run eb9f010). Now every
# request in the process waits for one shared, jittered gap, a 429 / 503 is retried twice with
# exponential backoff, and an identical query in the same run is answered from memory.
MIN_GAP = (0.35, 0.75)        # seconds between two request starts, process-wide, uniform jitter
RETRIES = 2                   # extra attempts on HTTP 429 / 503
BACKOFF_BASE = 2.0            # 2s, then 4s (+ up to 50% jitter)
RETRY_STATUS = (429, 503)

_PACE_LOCK = threading.Lock()
_next_at = 0.0
_CACHE: dict[tuple, list[dict]] = {}
_CACHE_LOCK = threading.Lock()


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _pace() -> None:
    """Block until this thread may send the next Google News request (one shared jittered gap)."""
    global _next_at
    with _PACE_LOCK:
        now = time.monotonic()
        start = max(now, _next_at)
        _next_at = start + random.uniform(*MIN_GAP)
    if start > now:
        time.sleep(start - now)


def _status(exc: BaseException) -> Optional[int]:
    return getattr(getattr(exc, "response", None), "status_code", None)


def _fetch(params: dict) -> bytes:
    """GET the RSS feed: paced, retried on 429 / 503 with backoff; raises on the final failure."""
    for attempt in range(RETRIES + 1):
        _pace()
        try:
            resp = http.get(RSS, params=params, headers={"User-Agent": http.BROWSER_UA})
            code = getattr(resp, "status_code", 200)
            if code in RETRY_STATUS:
                import requests
                raise requests.HTTPError(f"{code} from Google News", response=resp)
            return resp.content
        except Exception as exc:
            if _status(exc) not in RETRY_STATUS or attempt == RETRIES:
                raise
            wait = BACKOFF_BASE * 2 ** attempt
            wait += random.uniform(0, wait * 0.5)
            log.info("Google News %s; retry %d/%d in %.1fs", _status(exc), attempt + 1, RETRIES, wait)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def search(query: str, *, days: int = 30, geo: str = "US", end: Optional[date] = None
           ) -> Optional[list[dict]]:
    """Return [{title, link, source, source_url, published}] or None on failure.

    end=None  -> the last `days` days (live).
    end=date  -> the `days` days strictly before `end` (backtest; no look-ahead).
    """
    lang = "en-GB" if geo == "GB" else "en-US"
    if end is None:
        q = f"{query} when:{days}d"
    else:
        q = f"{query} after:{(end - timedelta(days=days)).isoformat()} before:{(end + timedelta(days=1)).isoformat()}"
    params = {"q": q, "hl": lang, "gl": geo, "ceid": f"{geo}:en"}
    key = (q, lang, geo)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return [dict(it) for it in cached]
    try:
        root = ET.fromstring(_fetch(params))
    except Exception as exc:
        log.warning("Google News search failed for %r: %s", query, exc)
        return None

    items = []
    for item in root.iter("item"):
        src = item.find("source")
        pub = item.findtext("pubDate")
        try:
            published = parsedate_to_datetime(pub) if pub else None
            if published and published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
        except Exception:
            published = None
        if end is not None and published is not None and published.date() > end:
            continue  # belt-and-braces: never let post-as-of articles through
        items.append(
            {
                "title": item.findtext("title", ""),
                "description": item.findtext("description", ""),
                "link": item.findtext("link", ""),
                "source": src.text if src is not None else "",
                "source_url": src.get("url", "") if src is not None else "",
                "published": published,
            }
        )
    with _CACHE_LOCK:
        _CACHE[key] = [dict(it) for it in items]
    return items


def domain(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def is_outlet(item: dict, outlets: list[str]) -> bool:
    d = domain(item.get("source_url", ""))
    return any(d == o or d.endswith("." + o) for o in outlets)


# Mainstream Wall Street finance press by publisher name, for items whose <source url> is missing
# or points at a syndication host (Google News gives the publisher's name either way).
FINANCE_NAME_RE = re.compile(r"\bbloomberg\b|\breuters\b|wall street journal|\bwsj\b|financial times|\bcnbc\b|"
                             r"marketwatch|barron'?s|yahoo!? finance|motley fool|\bfool\.com\b|seeking alpha|"
                             r"investor'?s business daily|\bthestreet\b|\bbenzinga\b|\bzacks\b|investorplace|"
                             r"investing\.com|proactive investors", re.I)


def is_finance(item: dict, outlets: list[str]) -> bool:
    """Pure: the item comes from a mainstream Wall Street finance outlet (domain or publisher name)."""
    return is_outlet(item, outlets) or bool(FINANCE_NAME_RE.search(item.get("source") or ""))


def within(item: dict, days: int, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    pub = item.get("published")
    return pub is None or (now - pub).days <= days
