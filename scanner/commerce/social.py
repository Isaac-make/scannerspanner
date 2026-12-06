"""Layer C (social spillover safety net).

Used (a) as one of the three free Layer B sources for every wholesale / blocked-DTC ticker
and (b) to confirm Layer A (DTC stockout) finalists.

Sources, per ticker:
  bluesky   app.bsky.feed.searchPosts, authenticated with BLUESKY_HANDLE + BLUESKY_APP_PASSWORD
            (one com.atproto.server.createSession per run; the unauthenticated public endpoint
            answers 403).
  reddit    public https://www.reddit.com/search.json?q=...&t=week&sort=new, used when the
            Bluesky credentials are missing or Bluesky refuses (401/403). After the first 403/429
            from Reddit it is not called again for the rest of the run.
  youtube   only once another free source has hit (100 quota units a search).

Counts UNIQUE authors (Bluesky DIDs, Reddit usernames, YouTube channel ids) whose recent posts pair the brand
with buying / restock language, and discards the name when the chatter is about recalls,
shipping delays or discontinued items instead.

  CONFIRMED     >= min_unique_authors positive authors and negatives don't dominate
  NEGATIVE      recall / delay / discontinued chatter dominates -> discard
  UNCONFIRMED   data came back but not enough independent authors
  DATA_MISSING  every social source failed or is not configured
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from .. import http
from ..config import env

log = logging.getLogger(__name__)

CONFIRMED, NEGATIVE, UNCONFIRMED, DATA_MISSING = "CONFIRMED", "NEGATIVE", "UNCONFIRMED", "DATA_MISSING"
POSITIVE_RE = re.compile(r"\b(restock(?:ed|s|ing)?|back in stock|sold[\s-]?out|selling out|sells out|"
                         r"can'?t find|cannot find|hard to find|where to buy|finally got|just got|bought|haul|"
                         r"obsessed|worth the hype|must[\s-]have)\b", re.I)
NEGATIVE_RE = re.compile(r"\b(recall(?:ed|s)?|safety notice|contaminat\w*|shipping delays?|delayed shipping|"
                         r"order (?:is )?delayed|backorder(?:ed)? until|discontinu\w+|no longer (?:made|available|sold)|"
                         r"being phased out|refund|lawsuit|class action)\b", re.I)
BSKY = "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"  # unauthenticated: answers 403
BSKY_PDS = "https://bsky.social/xrpc"
BSKY_SESSION = BSKY_PDS + "/com.atproto.server.createSession"
BSKY_SEARCH = BSKY_PDS + "/app.bsky.feed.searchPosts"
REDDIT = "https://www.reddit.com/search.json"
YT = "https://www.googleapis.com/youtube/v3/search"

_lock = threading.Lock()
_bsky_jwt: Optional[str] = None
_bsky_failed: Optional[str] = None   # why Bluesky is off for the rest of this run
_reddit_failed: Optional[str] = None  # circuit breaker: Reddit refused once, stop asking this run


def reset_run() -> None:
    """Forget the Bluesky session and both circuit breakers (start of every scan, and in tests)."""
    global _bsky_jwt, _bsky_failed, _reddit_failed
    with _lock:
        _bsky_jwt, _bsky_failed, _reddit_failed = None, None, None


def _status(exc: Exception) -> Optional[int]:
    return getattr(getattr(exc, "response", None), "status_code", None)


def _default_post(url, **kw):
    r = http.session().post(url, **kw)
    r.raise_for_status()
    return r


def classify_text(text: str, brand: str) -> Optional[str]:
    """Pure: "pos" / "neg" / None for one post about `brand`."""
    if not text or brand.lower() not in text.lower():
        return None
    if NEGATIVE_RE.search(text):
        return "neg"
    if POSITIVE_RE.search(text):
        return "pos"
    return None


def verdict(posts: Optional[list[dict]], brand: str, min_authors: int = 5, neg_share: float = 0.3) -> dict:
    """Pure: posts = [{"author", "text"}] from all sources, or None if every source failed."""
    if posts is None:
        return {"status": DATA_MISSING, "positive_authors": 0, "negative_authors": 0}
    pos, neg = set(), set()
    for p in posts:
        k = classify_text(p.get("text", ""), brand)
        if k == "pos":
            pos.add(p["author"])
        elif k == "neg":
            neg.add(p["author"])
    pos -= neg  # an author complaining about a recall is not a buyer
    if neg and len(neg) >= max(2, neg_share * (len(pos) + len(neg))):
        status = NEGATIVE
    elif len(pos) >= min_authors:
        status = CONFIRMED
    else:
        status = UNCONFIRMED
    return {"status": status, "positive_authors": len(pos), "negative_authors": len(neg)}


def bluesky_credentials() -> Optional[tuple[str, str]]:
    h, pw = env("BLUESKY_HANDLE"), env("BLUESKY_APP_PASSWORD")
    return (h, pw) if h and pw else None


def bluesky_token(post: Callable = _default_post) -> tuple[Optional[str], Optional[str]]:
    """(accessJwt, None) or (None, why). One createSession per run, shared by every thread."""
    global _bsky_jwt, _bsky_failed
    with _lock:
        if _bsky_failed:  # refused once this run (even with a token): don't ask again
            return None, _bsky_failed
        if _bsky_jwt:
            return _bsky_jwt, None
        creds = bluesky_credentials()
        if not creds:
            _bsky_failed = "no BLUESKY_HANDLE / BLUESKY_APP_PASSWORD"
            return None, _bsky_failed
        try:
            r = post(BSKY_SESSION, json={"identifier": creds[0], "password": creds[1]},
                     headers={"User-Agent": http.BOT_UA, "Accept": "application/json"}, timeout=15)
            _bsky_jwt = r.json()["accessJwt"]
            return _bsky_jwt, None
        except Exception as exc:  # never log the password or the token
            _bsky_failed = f"createSession failed (HTTP {_status(exc) or type(exc).__name__})"
            log.warning("Bluesky %s", _bsky_failed)
            return None, _bsky_failed


def bluesky(brand: str, days: int, get: Callable = http.get, post: Callable = _default_post
            ) -> tuple[Optional[list[dict]], Optional[str]]:
    """(posts, None) or (None, why). A 401/403 switches Bluesky off for the rest of the run."""
    global _bsky_failed
    token, why = bluesky_token(post)
    if not token:
        return None, why
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        r = get(BSKY_SEARCH, params={"q": f'"{brand}"', "limit": 100, "sort": "latest", "since": since},
                headers={"User-Agent": http.BOT_UA, "Accept": "application/json", "Authorization": f"Bearer {token}"},
                timeout=15)
        return [{"author": "bsky:" + (p.get("author") or {}).get("did", "?"),
                 "text": (p.get("record") or {}).get("text", "")} for p in r.json().get("posts", [])], None
    except Exception as exc:
        code = _status(exc)
        why = f"searchPosts HTTP {code}" if code else f"searchPosts {type(exc).__name__}"
        if code in (401, 403):
            with _lock:
                _bsky_failed = why
        log.info("Bluesky search failed for %r: %s", brand, why)
        return None, why


def reddit(brand: str, get: Callable = http.get) -> tuple[Optional[list[dict]], Optional[str]]:
    """Public Reddit search JSON, last week, newest first: (posts, None) or (None, why)."""
    global _reddit_failed
    if _reddit_failed:
        return None, _reddit_failed
    try:
        r = get(REDDIT, params={"q": f'"{brand}"', "t": "week", "sort": "new", "limit": 100, "raw_json": 1},
                headers={"User-Agent": http.BOT_UA, "Accept": "application/json"}, timeout=15)
        kids = ((r.json() or {}).get("data") or {}).get("children") or []
        return [{"author": "reddit:" + d.get("author", "?"),
                 "text": f"{d.get('title', '')} {d.get('selftext', '')}"}
                for d in (k.get("data") or {} for k in kids) if d.get("author") not in (None, "[deleted]")], None
    except Exception as exc:
        code = _status(exc)
        why = f"HTTP {code}" if code else type(exc).__name__
        if code in (403, 429):
            with _lock:
                _reddit_failed = f"{why} (not retried this run)"
        log.info("Reddit search failed for %r: %s", brand, why)
        return None, why


def youtube(brand: str, days: int, get: Callable = http.get) -> Optional[list[dict]]:
    key = env("YOUTUBE_API_KEY")
    if not key:
        return None
    after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        data = get(YT, params={"part": "snippet", "q": f'"{brand}"', "type": "video", "order": "date",
                               "publishedAfter": after, "maxResults": 50, "key": key}, timeout=15).json()
        return [{"author": "yt:" + (it.get("snippet") or {}).get("channelId", "?"),
                 "text": f"{(it.get('snippet') or {}).get('title', '')} {(it.get('snippet') or {}).get('description', '')}"}
                for it in data.get("items", [])]
    except Exception as exc:
        log.info("YouTube search failed for %r: %s", brand, str(exc)[:100])
        return None


def layer_c(company: dict, cfg: dict, get: Callable = http.get, post: Callable = _default_post) -> dict:
    brand = (company.get("search_terms") or company.get("brands") or [company["name"]])[0]
    days = cfg.get("window_days", 14)
    use_yt = cfg.get("youtube", True)  # Layer B passes False until another free source has hit
    bs, bs_why = bluesky(brand, days, get=get, post=post)
    rd, rd_why = (None, None) if bs is not None else reddit(brand, get=get)  # fallback only
    sources = {"bluesky": bs, "reddit": rd, "youtube": youtube(brand, days, get=get) if use_yt else None}
    ok = [p for p in sources.values() if p is not None]
    posts = None if not ok else [x for p in ok for x in p]
    v = verdict(posts, brand, cfg.get("min_unique_authors", 5), cfg.get("negative_share", 0.3))
    state = {"bluesky": "ok" if bs is not None else DATA_MISSING,
             "reddit": "ok" if rd is not None else ("NOT_RUN" if bs is not None else DATA_MISSING),
             "youtube": "ok" if sources["youtube"] is not None else ("NOT_RUN" if not use_yt else DATA_MISSING)}
    why = {k: w for k, w in (("bluesky", bs_why), ("reddit", rd_why)) if w}
    return {**v, "brand": brand, "sources": state, "why": why}
