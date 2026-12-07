"""Yahoo Finance reads shared by every engine in one process (scanner.cache.RUN, single-flight).

One daily-history download per ticker serves PEAD (1 year), the 8-K price / volume confirmation
(last ~3 months), options' 30-day return, Wide-Net's lag / liquidity gates and the RVOL check; one
get_info per ticker serves the squeeze tag and Wide-Net's market cap. All Yahoo calls share the
`yahoo` token bucket (scanner.limits), so 8 worker threads never burst past ~8 requests a second.

TTLs: history 15 min by default (a loop that needs a fresher bar passes ttl=), info and earnings
dates 6 h, liquidity 6 h (a poller re-checking the same ticker all day asks Yahoo once).
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Optional

from . import limits
from .cache import RUN

HIST_TTL, INFO_TTL, EARN_TTL, LIQ_TTL = 900.0, 6 * 3600.0, 6 * 3600.0, 6 * 3600.0
SESSIONS_3MO = 63


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def _ticker(sym: str):
    import yfinance as yf
    limits.host("yahoo").wait()
    return yf.Ticker(sym)


def history(sym: str, ttl: Optional[float] = None):
    """1 year of daily bars (pandas DataFrame, may be empty). Shared by every caller this run."""
    return RUN.get_or_set(("history", sym), lambda: _ticker(sym).history(period="1y", interval="1d", auto_adjust=False),
                          HIST_TTL if ttl is None else ttl)


def bars(sym: str, ttl: Optional[float] = None) -> list[dict]:
    """[{date, open, high, low, close, volume}] with every field present and close > 0."""
    h = history(sym, ttl)
    out = []
    if h is not None and not h.empty:
        for ts, row in h.iterrows():
            vals = [_num(row.get(k)) for k in ("Open", "High", "Low", "Close", "Volume")]
            if None in vals or vals[3] <= 0:
                continue
            out.append({"date": ts.date(), "open": vals[0], "high": vals[1], "low": vals[2], "close": vals[3],
                        "volume": vals[4]})
    return out


def daily(sym: str, sessions: Optional[int] = SESSIONS_3MO, ttl: Optional[float] = None) -> list[tuple[date, float, float]]:
    """[(date, close, volume)] for the last `sessions` sessions (None = the whole year)."""
    h = history(sym, ttl)
    if h is None or h.empty:
        return []
    rows = [(ts.date(), float(c), float(v)) for ts, c, v in zip(h.index, h["Close"], h["Volume"])]
    return rows[-sessions:] if sessions else rows


def info(sym: str) -> dict:
    return RUN.get_or_set(("info", sym), lambda: _ticker(sym).get_info() or {}, INFO_TTL)


def earnings_dates(sym: str, limit: int = 8):
    """yfinance get_earnings_dates(limit=8) (callers needing fewer take the head)."""
    df = RUN.get_or_set(("earnings", sym), lambda: _ticker(sym).get_earnings_dates(limit=8), EARN_TTL)
    return None if df is None else df.head(limit)


def liquidity_of(rows: list[tuple[date, float, float]]) -> dict:
    """Pure: last close, 30-day return, 20-session average volume and dollar volume, today's volume."""
    rows = [(d, c, v) for d, c, v in rows if c and c > 0 and v is not None and v == v]
    if not rows:
        return {"close": None, "ret30": None, "avg_vol20": None, "adv": None, "volume": None, "pct_1d": None}
    d_last, close, vol = rows[-1]
    base = [c for d, c, _ in rows if d <= d_last - timedelta(days=30)]
    prior = rows[-21:-1]
    avg = sum(v for _, _, v in prior) / len(prior) if prior else None
    adv = sum(c * v for _, c, v in prior) / len(prior) if prior else None
    return {"close": close, "ret30": round((close / base[-1] - 1) * 100, 2) if base else None,
            "avg_vol20": avg, "adv": adv, "volume": vol, "date": d_last,
            "pct_1d": round((close / rows[-2][1] - 1) * 100, 2) if len(rows) > 1 else None}


def liquidity(sym: str, ttl: float = LIQ_TTL) -> dict:
    return RUN.get_or_set(("liquidity", sym), lambda: liquidity_of(daily(sym, None)), ttl)
