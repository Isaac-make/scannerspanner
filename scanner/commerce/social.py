"""Layer C (social spillover safety net).

Used (a) as one of the three free Layer B sources for every wholesale / blocked-DTC ticker
(Bluesky always; YouTube only once another free source has hit, to stay inside its quota) and
(b) to confirm Layer A (DTC stockout) finalists.

Counts UNIQUE authors (Bluesky DIDs, YouTube channel ids) whose recent posts pair the brand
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
BSKY = "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"
YT = "https://www.googleapis.com/youtube/v3/search"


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


def bluesky(brand: str, days: int, get: Callable = http.get) -> Optional[list[dict]]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        r = get(BSKY, params={"q": f'"{brand}"', "limit": 100, "sort": "latest", "since": since},
                headers={"User-Agent": http.BOT_UA, "Accept": "application/json"}, timeout=15)
        if getattr(r, "status_code", 200) != 200:
            log.info("Bluesky search HTTP %s for %r", r.status_code, brand)
            return None
        return [{"author": "bsky:" + (p.get("author") or {}).get("did", "?"),
                 "text": (p.get("record") or {}).get("text", "")} for p in r.json().get("posts", [])]
    except Exception as exc:
        log.info("Bluesky search failed for %r: %s", brand, str(exc)[:100])
        return None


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


def layer_c(company: dict, cfg: dict, get: Callable = http.get) -> dict:
    brand = (company.get("search_terms") or company.get("brands") or [company["name"]])[0]
    days = cfg.get("window_days", 14)
    use_yt = cfg.get("youtube", True)  # Layer B passes False until another free source has hit
    sources = {"bluesky": bluesky(brand, days, get=get), "youtube": youtube(brand, days, get=get) if use_yt else None}
    ok = [p for p in sources.values() if p is not None]
    posts = None if not ok else [x for p in ok for x in p]
    v = verdict(posts, brand, cfg.get("min_unique_authors", 5), cfg.get("negative_share", 0.3))
    return {**v, "brand": brand,
            "sources": {k: ("ok" if p is not None else ("NOT_RUN" if k == "youtube" and not use_yt else DATA_MISSING))
                        for k, p in sources.items()}}
