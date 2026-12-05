"""Google Trends: daily search interest for the last ~90 days, per geo.

Backends (first that works wins):
  1. SerpAPI (set SERPAPI_KEY) — reliable from cloud runners.
  2. pytrends (free, unofficial) — Google often rate-limits GitHub runner IPs.
Rate limits (429) are retried with exponential backoff; if they persist we
raise RateLimited and the ticker goes to the retry queue (never rejected).
"""
from __future__ import annotations

import logging
import random
import time
from datetime import date, datetime, timedelta, timezone
from statistics import mean
from typing import Optional

from .. import http
from ..config import env
from .ratelimit import RateLimited, with_backoff

log = logging.getLogger(__name__)

Series = list[tuple[date, float]]

_pytrends = None


def _pytrends_client():
    global _pytrends
    if _pytrends is None:
        from pytrends.request import TrendReq  # imported lazily

        # retries=0: pytrends' own retry path breaks on urllib3 v2; we retry ourselves.
        _pytrends = TrendReq(hl="en-US", tz=0, timeout=(10, 25), retries=0)
    return _pytrends


def _via_pytrends(keyword: str, geo: str, timeframe: str) -> Optional[Series]:
    """Raises RateLimited when Google keeps answering 429 (common from datacenter IPs)."""
    def fetch() -> Series:
        client = _pytrends_client()
        client.build_payload([keyword], timeframe=timeframe, geo=geo)
        df = client.interest_over_time()
        if df is None or df.empty or keyword not in df:
            return []
        return [(idx.date(), float(v)) for idx, v in df[keyword].items()]

    try:
        return with_backoff(f"Google Trends ({keyword}/{geo})", fetch)
    except RateLimited:
        raise
    except Exception as exc:
        log.warning("pytrends %s/%s failed: %s", keyword, geo, exc)
        return None


def _via_serpapi(keyword: str, geo: str, key: str, timeframe: str) -> Optional[Series]:
    try:
        data = http.get(
            "https://serpapi.com/search.json",
            params={
                "engine": "google_trends",
                "q": keyword,
                "geo": geo,
                "date": timeframe,
                "data_type": "TIMESERIES",
                "api_key": key,
            },
            timeout=40,
        ).json()
        out: Series = []
        for point in data.get("interest_over_time", {}).get("timeline_data", []):
            ts = int(point["timestamp"])
            val = point["values"][0].get("extracted_value", 0)
            out.append((datetime.fromtimestamp(ts, tz=timezone.utc).date(), float(val)))
        return out
    except Exception as exc:
        log.warning("SerpAPI trends %s/%s failed: %s", keyword, geo, exc)
        return None


def interest_series(keyword: str, geo: str, end: Optional[date] = None, days: int = 90) -> Optional[Series]:
    """Daily interest (0–100) for the `days` days ending on `end` (default today).

    In backtests `end` is the as-of date, so no data after it is ever requested.
    None = data unavailable. Raises RateLimited if Google keeps returning 429.
    """
    end = end or datetime.now(timezone.utc).date()
    timeframe = f"{(end - timedelta(days=days)).isoformat()} {end.isoformat()}"
    key = env("SERPAPI_KEY")
    if key:
        series = _via_serpapi(keyword, geo, key, timeframe)
        if series is not None:
            return [(d, v) for d, v in series if d <= end]
    series = _via_pytrends(keyword, geo, timeframe)
    http.polite_sleep(2 + random.uniform(0, 2))
    return [(d, v) for d, v in series if d <= end] if series is not None else None


def batch_interest(keywords: list[str], geo: str, days: int = 90) -> Optional[dict[str, Series]]:
    """Up to 5 keywords in ONE Google Trends request (top-down pre-screen).

    Keywords share a 0–100 scale, so a tiny brand next to a big one can flatten
    to zeros; that only causes a miss in the pre-screen, never a false pass,
    because promoted brands are re-checked individually by the velocity gate.
    """
    end = datetime.now(timezone.utc).date()
    timeframe = f"{(end - timedelta(days=days)).isoformat()} {end.isoformat()}"
    keywords = list(dict.fromkeys(keywords))[:5]  # pytrends rejects duplicates

    def fetch() -> dict[str, Series]:
        client = _pytrends_client()
        client.build_payload(keywords, timeframe=timeframe, geo=geo)
        df = client.interest_over_time()
        if df is None or df.empty:
            return {}
        return {kw: [(idx.date(), float(v)) for idx, v in df[kw].items()] for kw in keywords if kw in df}

    try:
        return with_backoff("Google Trends batch", fetch)  # raises RateLimited
    except RateLimited:
        raise
    except Exception as exc:
        log.warning("batch trends failed for %s: %s", keywords, exc)
        return None
    finally:
        http.polite_sleep(4 + random.uniform(0, 3))


def rising_queries(seed: str, geo: str) -> list[dict]:
    """Rising related queries for a seed term over the last 30 days.

    Returns [{"query": str, "value": int, "breakout": bool}]. Best effort only.
    """
    try:
        client = _pytrends_client()
        client.build_payload([seed], timeframe="today 1-m", geo=geo)
        related = client.related_queries().get(seed, {}) or {}
        df = related.get("rising")
        if df is None or df.empty:
            return []
        rows = []
        for _, row in df.iterrows():
            value = int(row["value"])
            rows.append({"query": str(row["query"]), "value": value, "breakout": value >= 5000})
        return rows
    except Exception as exc:
        log.warning("rising queries for %r/%s failed: %s", seed, geo, exc)
        return []
    finally:
        http.polite_sleep(3)


def surge_metrics(series: Series, today: date, cfg: dict) -> dict:
    """Pure function: compute surge stats from a daily series.

    baseline = mean of the `baseline_days` before the 30-day window
    recent   = mean of the last `recent_days`
    surge_pct = (recent / baseline - 1) * 100   (baseline floored at 0.5)
    """
    window = cfg["window_days"]
    recent_n = cfg["recent_days"]
    baseline_n = cfg["baseline_days"]

    pts = sorted((d, v) for d, v in series if d <= today)
    if len(pts) < window + 14:
        return {"ok": False, "reason": f"only {len(pts)} daily points"}

    last = pts[-1][0]
    window_start = last - timedelta(days=window - 1)
    baseline_start = window_start - timedelta(days=baseline_n)

    in_window = [(d, v) for d, v in pts if d >= window_start]
    baseline_vals = [v for d, v in pts if baseline_start <= d < window_start]
    recent_vals = [v for d, v in pts if d > last - timedelta(days=recent_n)]
    last14 = [v for d, v in pts if d > last - timedelta(days=14)]
    days15_30 = [v for d, v in in_window if d <= last - timedelta(days=14)]

    if not baseline_vals or not recent_vals:
        return {"ok": False, "reason": "insufficient baseline/recent data"}

    baseline = mean(baseline_vals)
    recent = mean(recent_vals)
    surge_pct = (recent / max(baseline, 0.5) - 1.0) * 100.0

    peak_day, peak_val = max(pts, key=lambda p: p[1])
    peak_age = (last - peak_day).days

    return {
        "ok": True,
        "baseline_avg": round(baseline, 2),
        "recent_avg": round(recent, 2),
        "surge_pct": round(surge_pct, 1),
        "peak_date": peak_day.isoformat(),
        "peak_age_days": peak_age,
        "building_in_window": bool(days15_30) and mean(last14) >= mean(days15_30),
        "last_point": last.isoformat(),
    }
