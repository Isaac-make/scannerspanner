"""Google Trends: search interest over a 30-day window plus a 12-month baseline, per geo.

A ~15-month range comes back from Google as WEEKLY points; the surge maths below
works on daily or weekly series alike.

Backends:
  1. pytrends (free, unofficial). Google often rate-limits GitHub runner IPs.
  2. SerpApi google_trends, ONLY as a fallback and only within the credit budget
     (priority candidates, max 3 per run; see sources/serpapi.py).
Rate limits (429) are retried with exponential backoff; if they persist and no
SerpApi credit may be spent, we raise RateLimited and the ticker goes to the
retry queue (never rejected).
"""
from __future__ import annotations

import logging
import random
import time
from datetime import date, datetime, timedelta, timezone
from statistics import mean
from typing import Optional

from .. import http
from . import serpapi
from .ratelimit import RateLimited, with_backoff

log = logging.getLogger(__name__)

Series = list[tuple[date, float]]

_pytrends = None


def _pytrends_client():
    global _pytrends
    if _pytrends is None:
        from pytrends.request import TrendReq  # imported lazily

        # retries=0: pytrends' own retry path breaks on urllib3 v2; we retry ourselves.
        _pytrends = TrendReq(hl="en-US", tz=0, timeout=http.bounded_timeout(None), retries=0)
    return _pytrends


def _complete(df):
    """Drop Google's in-progress (partial) period: a half-finished week reads near zero
    and would fake a crash in the 'recent' average."""
    if "isPartial" in df:
        df = df[~df["isPartial"].astype(str).str.lower().isin(["true", "1"])]
    return df


def _via_pytrends(keyword: str, geo: str, timeframe: str) -> Optional[Series]:
    """Raises RateLimited when Google keeps answering 429 (common from datacenter IPs)."""
    def fetch() -> Series:
        client = _pytrends_client()
        client.build_payload([keyword], timeframe=timeframe, geo=geo)
        df = client.interest_over_time()
        if df is None or df.empty or keyword not in df:
            log.warning("[WARN] pytrends returned no data for %r (%s)", keyword, geo)
            return None
        return [(idx.date(), float(v)) for idx, v in _complete(df)[keyword].items()]

    try:
        return with_backoff(f"Google Trends ({keyword}/{geo})", fetch)
    except RateLimited:
        raise
    except Exception as exc:
        log.warning("pytrends %s/%s failed: %s", keyword, geo, exc)
        return None


def _via_serpapi(keyword: str, geo: str, timeframe: str) -> Optional[Series]:
    """None when the credit budget says no or the call fails."""
    data = serpapi.search({"engine": "google_trends", "q": keyword, "geo": geo, "date": timeframe,
                           "data_type": "TIMESERIES"}, purpose=f"trends:{keyword}/{geo}")
    if data is None:
        return None
    try:
        out: Series = []
        for point in data.get("interest_over_time", {}).get("timeline_data", []):
            ts = int(point["timestamp"])
            if point.get("partial_data"):
                continue  # in-progress period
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
    try:
        series = _via_pytrends(keyword, geo, timeframe)  # free first
    except RateLimited:
        series = _via_serpapi(keyword, geo, timeframe)  # budgeted fallback
        if series is None:
            raise
    finally:
        http.polite_sleep(2 + random.uniform(0, 2))
    if series is None:
        series = _via_serpapi(keyword, geo, timeframe)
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
        df = _complete(df)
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
    """Pure function: surge stats from a daily OR weekly series.

    baseline        = mean of the `baseline_days` (12 months) before the 30-day window
    recent          = mean of the last `recent_days` (at least the latest point)
    surge_pct       = (recent / baseline - 1) * 100            (baseline floored at 0.5)
    window_lift_pct = (mean of the 30-day window / baseline - 1) * 100
                      -> how high the whole last month held (the "plateau" test)
    """
    window = cfg["window_days"]
    recent_n = cfg["recent_days"]
    baseline_n = cfg["baseline_days"]

    pts = sorted((d, v) for d, v in series if d <= today)
    if len(pts) < 8:
        return {"ok": False, "reason": f"only {len(pts)} data points"}

    last = pts[-1][0]
    window_start = last - timedelta(days=window - 1)
    baseline_start = window_start - timedelta(days=baseline_n)

    in_window = [(d, v) for d, v in pts if d >= window_start]
    baseline_vals = [v for d, v in pts if baseline_start <= d < window_start]
    gaps = sorted((y[0] - x[0]).days for x, y in zip(pts, pts[1:]))
    weekly = bool(gaps) and gaps[len(gaps) // 2] >= 7
    # One weekly point is too noisy to be "recent" (sparse UK data can read 0 one week, 40 the
    # next), so weekly series average their last two weeks.
    recent_span = max(recent_n, 14) if weekly else recent_n
    recent_vals = [v for d, v in pts if d > last - timedelta(days=recent_span)] or [pts[-1][1]]
    last14 = [v for d, v in pts if d > last - timedelta(days=14)]
    days15_30 = [v for d, v in in_window if d <= last - timedelta(days=14)]

    if len(baseline_vals) < 4 or not in_window:
        return {"ok": False, "reason": "insufficient baseline/window data"}

    baseline = max(mean(baseline_vals), 0.5)
    recent = mean(recent_vals)

    peak_day, _ = max(pts, key=lambda p: p[1])
    return {
        "ok": True,
        "granularity": "weekly" if weekly else "daily",
        "baseline_avg": round(baseline, 2),
        "recent_avg": round(recent, 2),
        "window_avg": round(mean(v for _, v in in_window), 2),
        "surge_pct": round((recent / baseline - 1.0) * 100.0, 1),
        "window_lift_pct": round((mean(v for _, v in in_window) / baseline - 1.0) * 100.0, 1),
        "peak_date": peak_day.isoformat(),
        "peak_age_days": (last - peak_day).days,
        "building_in_window": bool(days15_30) and bool(last14) and mean(last14) >= mean(days15_30),
        "last_point": last.isoformat(),
    }


FRESH_PEAK = "fresh_peak"
SUSTAINED_PLATEAU = "sustained_plateau"


def trend_passes(m: dict, vc: dict, breakout: bool = False, surge_min: float | None = None
                 ) -> tuple[bool, str | None]:
    """Pure: does one region's trend pass, and by which route?

    Always: recent interest > `surge_min_pct` above the 12-month baseline (or a Breakout query).
    Then EITHER
      a) fresh peak: the peak is within `max_peak_age_days` (30) and still building, OR
      b) sustained plateau: the peak is within `plateau_max_peak_age_days` (75) AND the
         whole last 30 days averaged >= `plateau_min_window_lift_pct` (+200% = 3x) above
         baseline, i.e. demand held a high plateau instead of crashing.
    """
    if not m.get("ok"):
        return False, None
    surge_min = vc["surge_min_pct"] if surge_min is None else surge_min
    if not (m["surge_pct"] > surge_min or breakout):
        return False, None
    if m["peak_age_days"] <= vc["max_peak_age_days"] and m["building_in_window"]:
        return True, FRESH_PEAK
    if (vc.get("plateau_enabled", True) and m["peak_age_days"] <= vc["plateau_max_peak_age_days"]
            and m["window_lift_pct"] >= vc["plateau_min_window_lift_pct"]):
        return True, SUSTAINED_PLATEAU
    return False, None
