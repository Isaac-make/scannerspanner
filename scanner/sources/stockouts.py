"""Collect "sold out / out of stock / restock" reports for a product from
Google News (US + UK) and Reddit mirrors (both work historically)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from . import news, reddit
from .ratelimit import RateLimited
from .text import mentions_phrase

STOCKOUT_RE = re.compile(
    r"\b(sold[ -]?out|sells? out|selling out|out of stock|back[ -]?order(ed)?|restock(ed|s|ing)?|"
    r"back in stock|shortage|can'?t find|cannot find|wiped out|flying off (the )?shelves|waitlist)\b",
    re.I,
)
QUERY_TERMS = '("sold out" OR "out of stock" OR restock OR "back in stock" OR backorder OR shortage)'


def retailers_named(text: str, retailers: list[str]) -> list[str]:
    return sorted({r for r in retailers if mentions_phrase(text, r)})


def collect(product: str, retailers: list[str], end: Optional[date], days: int = 30,
            rate_limited: Optional[set] = None, reddit_posts=None) -> Optional[list[dict]]:
    """Distinct reports: [{date, source, title, retailers, url}]. None if every source failed.
    Sources that were rate-limited are added to `rate_limited`."""
    reports: list[dict] = []
    any_ok = False
    for geo in ("US", "GB"):
        items = news.search(f'"{product}" {QUERY_TERMS}', days=days, geo=geo, end=end)
        if items is None:
            continue
        any_ok = True
        for it in items:
            text = f"{it['title']} {it.get('description', '')}"
            if not (mentions_phrase(text, product) and STOCKOUT_RE.search(text)):
                continue
            reports.append({
                "date": (it["published"] or datetime.now(timezone.utc)).date().isoformat(),
                "source": it.get("source") or news.domain(it.get("source_url", "")),
                "title": it["title"][:200],
                "retailers": retailers_named(text, retailers),
                "url": it["link"],
            })
    try:
        posts = reddit_posts() if reddit_posts else reddit.search_posts(product, end, days)
    except RateLimited:
        posts = None
        if rate_limited is not None:
            rate_limited.add("reddit")
    if posts is not None:
        any_ok = True
        for p in posts:
            text = f"{p['title']} {p['text']}"
            if STOCKOUT_RE.search(text):
                when = p["created"] or datetime.combine(end or date.today(), datetime.min.time())
                reports.append({
                    "date": when.date().isoformat(),
                    "source": f"r/{p['subreddit']}",
                    "title": p["title"][:200],
                    "retailers": retailers_named(text, retailers),
                    "url": p["url"],
                })
    if not any_ok:
        return None
    seen, unique = set(), []
    for r in reports:
        k = re.sub(r"\W+", " ", r["title"].lower()).strip()[:90]
        if k not in seen:
            seen.add(k)
            unique.append(r)
    return unique


def restock_episodes(reports: list[dict], min_gap_days: int = 3) -> list[dict]:
    """Pure function: cluster report dates into separate sell-out episodes."""
    dated = sorted(reports, key=lambda r: r["date"])
    episodes: list[dict] = []
    for r in dated:
        d = date.fromisoformat(r["date"])
        if episodes and (d - episodes[-1]["last"]).days < min_gap_days:
            episodes[-1]["last"] = d
            episodes[-1]["retailers"].update(r["retailers"])
            episodes[-1]["reports"] += 1
        else:
            episodes.append({"first": d, "last": d, "retailers": set(r["retailers"]), "reports": 1})
    return [{"first": e["first"].isoformat(), "last": e["last"].isoformat(),
             "retailers": sorted(e["retailers"]), "reports": e["reports"]} for e in episodes]
