"""Google News RSS search (free, no key). Used for three things:
  * financial-press mentions (Information Parity gate)
  * guidance-cut headlines (Falling Knife guard)
  * consumer press buzz + retailer stockout reports
"""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
from typing import Optional
from urllib.parse import urlparse

from .. import http

log = logging.getLogger(__name__)

RSS = "https://news.google.com/rss/search"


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
    try:
        resp = http.get(RSS, params=params, headers={"User-Agent": http.BROWSER_UA})
        root = ET.fromstring(resp.content)
    except Exception as exc:
        log.warning("Google News search failed for %r: %s", query, exc)
        return None
    finally:
        http.polite_sleep(0.8)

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
                             r"investor'?s business daily|\bthestreet\b|\bbenzinga\b", re.I)


def is_finance(item: dict, outlets: list[str]) -> bool:
    """Pure: the item comes from a mainstream Wall Street finance outlet (domain or publisher name)."""
    return is_outlet(item, outlets) or bool(FINANCE_NAME_RE.search(item.get("source") or ""))


def within(item: dict, days: int, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    pub = item.get("published")
    return pub is None or (now - pub).days <= days
