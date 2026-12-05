"""Amazon bestseller-rank history via Keepa (optional, set KEEPA_API_KEY).

Keepa is the only practical source of *historical* Amazon sales rank, so it
powers the "Top 100 for 7+ days" mass-market test, live and in backtests.
Needs an ASIN per product (watchlist `asin_us` / `asin_uk`, or manual input).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from .. import http
from ..config import env

log = logging.getLogger(__name__)

KEEPA_EPOCH = datetime(2011, 1, 1, tzinfo=timezone.utc)
DOMAINS = {"US": 1, "GB": 2}


def _keepa_date(minutes: int) -> date:
    return (KEEPA_EPOCH + timedelta(minutes=minutes)).date()


def longest_top_run(rank_series: list[tuple[date, int]], start: date, end: date, top: int = 100) -> int:
    """Pure function: longest run of consecutive days (start..end) with rank <= top.
    Ranks are carried forward between Keepa observations."""
    pts = sorted(rank_series)
    best = run = 0
    current: Optional[int] = None
    i = 0
    day = min((d for d, _ in pts), default=start)
    while day <= end:
        while i < len(pts) and pts[i][0] <= day:
            current = pts[i][1]
            i += 1
        if day >= start:
            if current is not None and 0 < current <= top:
                run += 1
                best = max(best, run)
            else:
                run = 0
        day += timedelta(days=1)
    return best


def best_rank_run(asin: str, geo: str, end: date, window_days: int = 30, top: int = 100) -> Optional[dict]:
    key = env("KEEPA_API_KEY")
    if not key or not asin:
        return None
    try:
        data = http.get("https://api.keepa.com/product",
                        params={"key": key, "domain": DOMAINS.get(geo, 1), "asin": asin, "history": 1},
                        timeout=40).json()
    except Exception as exc:
        log.warning("Keepa failed for %s: %s", asin, exc)
        return None
    products = data.get("products") or []
    if not products:
        return None
    start = end - timedelta(days=window_days)
    best = {"asin": asin, "geo": geo, "longest_top_run_days": 0, "category": None}
    for cat, arr in (products[0].get("salesRanks") or {}).items():
        series = [(_keepa_date(arr[j]), int(arr[j + 1])) for j in range(0, len(arr) - 1, 2)]
        series = [(d, r) for d, r in series if d <= end]  # no look-ahead
        run = longest_top_run(series, start, end, top)
        if run > best["longest_top_run_days"]:
            best = {"asin": asin, "geo": geo, "longest_top_run_days": run, "category": cat}
    return best
