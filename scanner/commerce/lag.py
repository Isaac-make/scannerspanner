"""Wall Street lag gate, in order:
  1. muted 30-day price / volume action: the stock hasn't already run UP (a 30-day return
     above +max_move rejects; flat or pulled-back stocks pass) and volume hasn't spiked
  2. thin financial news: Google News RSS `when:30d` (gl=GB for `.L` tickers, else US) for the
     company name OR its brand / product terms next to stock / shares / investors. Distinct
     stories from mainstream Wall Street outlets (domain or publisher name: Bloomberg, Reuters,
     WSJ, FT, CNBC, MarketWatch, Barron's, Yahoo Finance, Motley Fool, Seeking Alpha ...) are
     counted; more than `max_stories` (settings: 1, i.e. >= 2 stories) rejects. Consumer / trade
     press never counts here.
Missing price data or a failed news search is DATA_MISSING: the name is kept (flagged), never
dropped, because "couldn't check" is not "already priced in".
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from statistics import mean
from typing import Callable, Optional

from ..sources import news

log = logging.getLogger(__name__)
PASS, FAIL, DATA_MISSING = "PASS", "FAIL", "DATA_MISSING"


def price_volume(rows: list[tuple[date, float, float]], today: date) -> dict:
    """Pure: rows = (day, close, volume). 30-day % move and last-30d / prior-60d volume ratio."""
    pts = sorted(r for r in rows or [] if r[0] <= today and r[1] and r[1] > 0)
    if len(pts) < 25:
        return {"status": DATA_MISSING, "reason": "too few closes", "price": pts[-1][1] if pts else None}
    then = [p for p in pts if p[0] <= today - timedelta(days=30)]
    move = round((pts[-1][1] / then[-1][1] - 1) * 100, 1) if then else None
    last30 = [p[2] for p in pts if p[0] > today - timedelta(days=30) and p[2] is not None]
    prior = [p[2] for p in pts if today - timedelta(days=90) < p[0] <= today - timedelta(days=30) and p[2] is not None]
    vr = round(mean(last30) / mean(prior), 2) if last30 and prior and mean(prior) > 0 else None
    return {"status": "OK", "price": pts[-1][1], "move_30d_pct": move, "volume_ratio": vr}


def muted(pv: dict, max_move: float, max_vol_ratio: float) -> dict:
    if pv.get("status") != "OK" or pv.get("move_30d_pct") is None:
        return {"status": DATA_MISSING, "reason": pv.get("reason") or "no 30-day move"}
    if pv["move_30d_pct"] > max_move:  # upside only: a pull-back is not "priced in"
        return {"status": FAIL, "reason": f"price already ran up {pv['move_30d_pct']:+.1f}% in 30d"}
    if pv.get("volume_ratio") is not None and pv["volume_ratio"] > max_vol_ratio:
        return {"status": FAIL, "reason": f"volume {pv['volume_ratio']}x its prior 60-day average"}
    return {"status": PASS, "reason": None}


def stories(items: Optional[list[dict]], outlets: list[str]) -> Optional[int]:
    """Pure: distinct mainstream finance stories (syndicated copies count once)."""
    if items is None:
        return None
    keys = {re.sub(r"\W+", " ", it.get("title", "").lower()).split(" - ")[0].strip()[:80]
            for it in items if news.is_finance(it, outlets)}
    return len(keys)


def thin_news(company: dict, outlets: list[str], max_stories: int,
              search: Callable = news.search) -> dict:
    from .demand import news_terms, or_terms
    terms = news_terms(company)
    geo = "GB" if company["ticker"].upper().endswith(".L") else (company.get("geo") or "US")
    items = search(f"{or_terms(terms)} (stock OR shares OR investors)", days=30, geo=geo)
    n = stories(items, outlets)
    if n is None:
        return {"status": DATA_MISSING, "stories": None, "reason": "news search failed", "terms": terms}
    return {"status": PASS if n <= max_stories else FAIL, "stories": n, "terms": terms,
            "reason": None if n <= max_stories else f"{n} mainstream finance stories in 30d"}


def gate(pv_result: dict, news_fn: Callable[[], dict]) -> dict:
    """Price/volume first; news only checked when price/volume didn't already fail."""
    if pv_result["status"] == FAIL:
        return {"status": FAIL, "price_volume": pv_result, "news": None, "reason": pv_result["reason"]}
    nr = news_fn()
    if nr["status"] == FAIL:
        return {"status": FAIL, "price_volume": pv_result, "news": nr, "reason": nr["reason"]}
    status = PASS if pv_result["status"] == PASS and nr["status"] == PASS else DATA_MISSING
    return {"status": status, "price_volume": pv_result, "news": nr, "reason": None}
