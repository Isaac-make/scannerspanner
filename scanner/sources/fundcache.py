"""Weekly fundamentals cache (data/cache/fundamentals.json, committed by the Action).

Company name, market cap, revenue YoY and the yfinance earnings calendar change slowly,
and fetching them (yfinance + SEC) is the slowest part of a daily run. Each ticker is
fetched at most once per `fundamentals.cache_days` (7) and re-used by the ranker and the
position monitor. Prices are NOT cached: they are fetched live where they matter.
The manual verifier always fetches live and refreshes the cache entry.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR, settings

log = logging.getLogger(__name__)

CACHE = DATA_DIR / "cache" / "fundamentals.json"
FIELDS = ("name", "market_cap", "currency", "industry", "revenue_yoy_pct", "revenue_source",
          "next_earnings", "earnings_dates")


def ttl_days() -> int:
    return int(settings().get("fundamentals", {}).get("cache_days", 7))


def is_fresh(entry: Optional[dict], now: datetime, days: int) -> bool:
    if not entry or not entry.get("fetched"):
        return False
    try:
        fetched = datetime.fromisoformat(entry["fetched"])
    except ValueError:
        return False
    return now - fetched < timedelta(days=days)


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception as exc:
        log.warning("fundamentals cache unreadable (%s); starting fresh", exc)
        return {}


def _save(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")


def from_snapshot(snap: dict) -> dict:
    """Keep only the slow-moving fields of fundamentals.snapshot()."""
    from . import fundamentals
    rev = snap.get("revenue") or {}
    dates = fundamentals.earnings_dates(snap["ticker"]) if snap.get("ticker") else None
    return {"name": snap.get("name"), "market_cap": snap.get("market_cap"), "currency": snap.get("currency"),
            "industry": snap.get("industry"), "revenue_yoy_pct": rev.get("yoy_pct"),
            "revenue_source": rev.get("source"), "next_earnings": snap.get("next_earnings"),
            "earnings_dates": [d.isoformat() for d in dates] if dates else None}


def _fetch_live(ticker: str) -> dict:
    from . import fundamentals
    return from_snapshot(fundamentals.snapshot(ticker))


def get(ticker: str, *, now: Optional[datetime] = None, days: Optional[int] = None,
        fetch: Optional[Callable[[str], dict]] = None, path: Path = CACHE, force: bool = False) -> Optional[dict]:
    """Cached fundamentals for `ticker`; fetches (and stores) when missing or older than `days`.
    Returns the stale entry if a refresh fails, None if there is nothing at all."""
    now = now or datetime.now(timezone.utc)
    days = ttl_days() if days is None else days
    key = ticker.upper()
    data = _load(path)
    entry = data.get(key)
    if not force and is_fresh(entry, now, days):
        return {**entry, "cache": "hit"}
    try:
        fresh = (fetch or _fetch_live)(key)
    except Exception as exc:
        log.warning("fundamentals fetch failed for %s: %s", key, exc)
        return {**entry, "cache": "stale"} if entry else None
    fresh = {k: fresh.get(k) for k in FIELDS}
    fresh["fetched"] = now.isoformat()
    data[key] = fresh
    _save(data, path)
    return {**fresh, "cache": "refreshed"}


def next_earnings_after(entry: Optional[dict], after: date) -> Optional[date]:
    for s in (entry or {}).get("earnings_dates") or []:
        d = date.fromisoformat(s)
        if d > after:
            return d
    return None
