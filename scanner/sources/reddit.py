"""Reddit mentions without Reddit API keys.

Reddit stopped issuing self-service API keys in 2026, and it blocks keyless
requests from cloud IPs. Mentions come from public mirrors and search instead:

  1. SerpApi Google search: site:reddit.com "<product>" (set SERPAPI_KEY).
     Live, covers all of Reddit; dates are Google's (often approximate).
     Spends a credit only within the budget (see sources/serpapi.py).
  2. PullPush full-text search (no key). Covers all of Reddit, but its index
     lags weeks behind, so it is used only when the window ends before its
     newest post: that makes Reddit available to backtests.
  3. Arctic Shift (no key). Fresh, but full-text search times out, so we pull
     recent posts from the configured shopping subreddits once per run and
     match product names locally.

Each backend answers None when it can't cover the window; the first that can wins.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from .. import http
from ..config import settings
from . import serpapi
from .ratelimit import RateLimited, with_backoff
from .text import mentions_phrase

log = logging.getLogger(__name__)

PULLPUSH = "https://api.pullpush.io/reddit/search/submission/"
ARCTIC = "https://arctic-shift.photon-reddit.com/api/posts/search"
SUB_RE = re.compile(r"reddit\.com/r/([A-Za-z0-9_]+)", re.I)

_pullpush_newest: Optional[datetime] = None
_pullpush_checked = False
_arctic_cache: dict[str, list[dict]] = {}


def _cfg() -> dict:
    return settings()["reddit"]


def _fetch_json(source: str, url: str, params: dict) -> dict:
    """GET with backoff. Arctic Shift signals throttling with a 422 'slow down', not 429."""
    def call() -> dict:
        resp = http.session().get(url, params=params, timeout=40)
        if resp.status_code in (422, 429) and "slow down" in resp.text.lower():
            raise Exception(f"429 {source} asked to slow down")
        resp.raise_for_status()
        return resp.json()
    try:
        return with_backoff(source, call, attempts=3, base=4)
    finally:
        http.polite_sleep(_cfg().get("request_spacing_seconds", 1.5))


def _post(title: str, text: str, sub: str, created: Optional[datetime], url: str, source: str,
          score: Optional[int] = None, comments: Optional[int] = None) -> dict:
    return {"title": title or "", "text": (text or "")[:2000], "subreddit": sub or "", "score": score,
            "comments": comments, "created": created, "url": url, "source": source}


def _from_dump(d: dict, source: str) -> dict:
    """PullPush / Arctic Shift return Reddit's own submission objects."""
    return _post(d.get("title", ""), d.get("selftext", ""), d.get("subreddit", ""),
                 datetime.fromtimestamp(float(d.get("created_utc", 0)), tz=timezone.utc),
                 "https://www.reddit.com" + d.get("permalink", "") if d.get("permalink") else d.get("url", ""),
                 source, int(d.get("score") or 0), int(d.get("num_comments") or 0))


# ---------------------------------------------------------------------------
# 1. SerpApi: Google search restricted to reddit.com
# ---------------------------------------------------------------------------
_REL = re.compile(r"(\d+)\s+(minute|hour|day|week|month)s?\s+ago", re.I)


def parse_google_date(s: Optional[str], now: datetime) -> Optional[datetime]:
    """'3 days ago' / 'Nov 12, 2026' -> datetime (None if unparseable)."""
    if not s:
        return None
    m = _REL.search(s)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {"minute": timedelta(minutes=n), "hour": timedelta(hours=n), "day": timedelta(days=n),
                 "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[unit]
        return now - delta
    for fmt in ("%b %d, %Y", "%d %b %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _via_serpapi(query: str, end: Optional[date], days: int) -> Optional[list[dict]]:
    if end is not None or not serpapi.can_spend():  # Google's date filter is relative to today
        return None
    data = serpapi.search({"engine": "google", "q": f'site:reddit.com "{query}"', "tbs": "qdr:m", "num": 100},
                          purpose=f"reddit:{query}")
    if data is None:
        return None
    now = datetime.now(timezone.utc)
    posts = []
    for r in data.get("organic_results", []) or []:
        link = r.get("link", "")
        m = SUB_RE.search(link)
        if not m:
            continue
        posts.append(_post(r.get("title", ""), r.get("snippet", ""), m.group(1),
                           parse_google_date(r.get("date"), now), link, "serpapi"))
    return posts


# ---------------------------------------------------------------------------
# 2. PullPush: full-text over all of Reddit (lagging index)
# ---------------------------------------------------------------------------
def _pullpush_index_end() -> Optional[datetime]:
    global _pullpush_newest, _pullpush_checked
    if not _pullpush_checked:
        _pullpush_checked = True
        try:
            d = _fetch_json("PullPush", PULLPUSH, {"size": 1, "sort": "desc", "sort_type": "created_utc"})
            if d.get("data"):
                _pullpush_newest = datetime.fromtimestamp(float(d["data"][0]["created_utc"]), tz=timezone.utc)
                log.info("PullPush index reaches %s", _pullpush_newest.date())
        except Exception as exc:
            log.warning("PullPush unavailable: %s", str(exc)[:120])
    return _pullpush_newest


def _via_pullpush(query: str, end: Optional[date], days: int) -> Optional[list[dict]]:
    newest = _pullpush_index_end()
    end_dt = datetime.combine(end, datetime.min.time(), tzinfo=timezone.utc) if end else datetime.now(timezone.utc)
    if newest is None or newest < end_dt - timedelta(days=2):
        return None  # index doesn't reach the end of the window
    start = end_dt - timedelta(days=days)
    posts, before = [], int(end_dt.timestamp())
    for _ in range(3):
        d = _fetch_json("PullPush", PULLPUSH, {"q": f'"{query}"', "after": int(start.timestamp()), "before": before,
                                                "size": 100, "sort": "desc", "sort_type": "created_utc"})
        batch = d.get("data") or []
        posts.extend(_from_dump(p, "pullpush") for p in batch)
        if len(batch) < 100:
            break
        before = int(min(float(p["created_utc"]) for p in batch))
    return posts


# ---------------------------------------------------------------------------
# 3. Arctic Shift: fresh posts from shopping subreddits, matched locally
# ---------------------------------------------------------------------------
def _arctic_recent(sub: str) -> list[dict]:
    """Newest posts of the last 30 days (up to N pages), fetched once per run and shared
    by product matching and discovery. Busy subreddits are covered only for their newest posts."""
    key = sub.lower()
    if key not in _arctic_cache:
        after = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
        posts: list[dict] = []
        before = None
        for _ in range(_cfg().get("arctic_pages_per_subreddit", 2)):
            params = {"subreddit": sub, "after": after, "limit": 100, "sort": "desc"}
            if before:
                params["before"] = before
            batch = _fetch_json("Arctic Shift", ARCTIC, params).get("data") or []
            posts.extend(_from_dump(p, "arctic_shift") for p in batch)
            if len(batch) < 100:
                break
            before = int(min(float(p["created_utc"]) for p in batch))
        _arctic_cache[key] = posts
    return _arctic_cache[key]


def _subreddits() -> list[str]:
    d = settings()["discovery"]
    return list(dict.fromkeys(d["shopping_subreddits"] + d["uk_subreddits"]))


def _via_arctic(query: str, end: Optional[date], days: int) -> Optional[list[dict]]:
    if end is not None:
        return None  # local matching uses a live cache of recent posts
    posts, ok = [], False
    for sub in _subreddits():
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            posts.extend(p for p in _arctic_recent(sub) if p["created"] >= cutoff)
            ok = True
        except RateLimited:
            raise
        except Exception as exc:
            log.warning("Arctic Shift r/%s failed: %s", sub, str(exc)[:120])
    if not ok:
        return None
    return [p for p in posts if mentions_phrase(f"{p['title']} {p['text']}", query)]


BACKENDS: list[tuple[str, Callable]] = [("serpapi", _via_serpapi), ("pullpush", _via_pullpush),
                                        ("arctic_shift", _via_arctic)]


def search_posts(query: str, end: Optional[date] = None, days: int = 30) -> Optional[list[dict]]:
    """Posts in the `days` before `end` (None = now) that mention `query`.

    None = no backend could cover the window. Raises RateLimited only when every
    backend that applied was rate-limited, so the ticker is re-checked later.
    """
    if end is not None and end >= datetime.now(timezone.utc).date() - timedelta(days=1):
        end = None  # a window ending today is a live window: live sources may answer
    limited = []
    for name, fn in BACKENDS:
        try:
            posts = fn(query, end, days)
        except RateLimited:
            limited.append(name)
            continue
        except Exception as exc:
            log.warning("Reddit via %s failed: %s", name, str(exc)[:120])
            continue
        if posts is not None:
            return [p for p in posts if mentions_phrase(f"{p['title']} {p['text']}", query)]
    if limited:
        raise RateLimited("Reddit", "/".join(limited))
    return None


def top_posts(subreddit: str, period: str = "week", limit: int = 50) -> list[dict]:
    """Discovery: the highest-scoring recent posts in a subreddit (Arctic Shift)."""
    days = {"day": 1, "week": 7, "month": 30}.get(period, 7)
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        posts = [p for p in _arctic_recent(subreddit) if p["created"] >= cutoff]
    except Exception as exc:
        log.warning("Arctic Shift discovery r/%s skipped: %s", subreddit, str(exc)[:120])
        return []
    return sorted(posts, key=lambda p: -(p["score"] or 0))[:limit]


def reset_cache() -> None:
    _arctic_cache.clear()
