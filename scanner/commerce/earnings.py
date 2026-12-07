"""Next earnings + T-48h exit, safe against yfinance's mixed date types.

yfinance returns `datetime.date` (calendar), naive `datetime`, or tz-aware pandas
`Timestamp` (get_earnings_dates). Everything is normalised to an aware UTC datetime before it
is compared with `now` or has 48h subtracted, so mixing them can never raise TypeError.
A bare date means the time of day is unknown: it is read as 00:00 UTC that day (the earliest
it could be, so the exit is never late).

Missing, past, ambiguous (the calendar gives a date range and no timestamped row confirms
one day) or errored -> DATA_MISSING, never an exception.
The exit is earnings - 48h, rolled back to the preceding Friday (same clock time) if it falls
on a Saturday or Sunday.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

DATA_MISSING = "DATA_MISSING"
_POOL = cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="earnings")


def to_utc(x: Any) -> Optional[datetime]:
    """date / naive datetime / aware datetime / pandas Timestamp / ISO string -> aware UTC."""
    if x is None:
        return None
    try:
        if hasattr(x, "to_pydatetime"):  # pandas Timestamp (tz-aware or naive)
            if x != x:  # NaT
                return None
            x = x.to_pydatetime()
        if isinstance(x, str):
            x = datetime.fromisoformat(x.replace("Z", "+00:00")) if "T" in x or " " in x else date.fromisoformat(x)
        if isinstance(x, datetime):
            return x.replace(tzinfo=timezone.utc) if x.tzinfo is None else x.astimezone(timezone.utc)
        if isinstance(x, date):
            return datetime.combine(x, time(0, 0), tzinfo=timezone.utc)
    except Exception:
        return None
    return None


def t48_exit(earnings_utc: datetime) -> datetime:
    """earnings - 48h, rolled back to Friday when that lands on a weekend."""
    ex = earnings_utc - timedelta(hours=48)
    if ex.weekday() == 5:      # Saturday
        ex -= timedelta(days=1)
    elif ex.weekday() == 6:    # Sunday
        ex -= timedelta(days=2)
    return ex


def pick(timestamped: list[Any], calendar: list[Any], now: datetime) -> dict:
    """Pure: choose the next earnings moment from raw yfinance values."""
    now = to_utc(now)
    ts = sorted(d for d in (to_utc(x) for x in timestamped or []) if d and d > now)
    cal = sorted({d for d in (to_utc(x) for x in calendar or []) if d})
    cal_future = [d for d in cal if d > now - timedelta(days=1)]
    if ts:
        nxt, source = ts[0], "get_earnings_dates"
    elif len({d.date() for d in cal_future}) == 1:
        nxt, source = cal_future[0], "calendar"
    elif len({d.date() for d in cal_future}) > 1:
        return {"status": DATA_MISSING, "reason": "ambiguous calendar range "
                + " to ".join(d.date().isoformat() for d in (cal_future[0], cal_future[-1]))}
    else:
        had_any = any(to_utc(x) for x in list(timestamped or []) + list(calendar or []))
        return {"status": DATA_MISSING, "reason": "no future date" if had_any else "missing"}
    if nxt <= now:
        return {"status": DATA_MISSING, "reason": "past"}
    ex = t48_exit(nxt)
    return {"status": "OK", "earnings_utc": nxt.isoformat(), "date_only": nxt.time() == time(0, 0),
            "t48_exit_utc": ex.isoformat(), "rolled_from_weekend": (nxt - timedelta(hours=48)).weekday() >= 5,
            "hours_to_exit": round((ex - now).total_seconds() / 3600, 1), "source": source}


def _raw(sym: str) -> tuple[list, list]:
    import yfinance as yf
    t = yf.Ticker(sym)
    stamped, cal = [], []
    try:
        df = t.get_earnings_dates(limit=12)
        if df is not None and not df.empty:
            stamped = list(df.index)
    except Exception as exc:
        log.info("get_earnings_dates failed for %s: %s", sym, str(exc)[:100])
    try:
        c = t.calendar or {}
        raw = c.get("Earnings Date") if isinstance(c, dict) else None
        cal = list(raw or [])
    except Exception as exc:
        log.info("calendar failed for %s: %s", sym, str(exc)[:100])
    return stamped, cal


def next_earnings(sym: str, now: Optional[datetime] = None, timeout: float = 20.0,
                  fetch: Callable[[str], tuple[list, list]] = _raw) -> dict:
    now = now or datetime.now(timezone.utc)
    try:
        stamped, cal = _POOL.submit(fetch, sym).result(timeout=timeout)
    except cf.TimeoutError:
        return {"status": DATA_MISSING, "reason": f"timeout after {timeout:.0f}s"}
    except Exception as exc:
        return {"status": DATA_MISSING, "reason": f"error: {type(exc).__name__}"}
    try:
        return pick(stamped, cal, now)
    except Exception as exc:  # belt and braces: never crash the scan on a date
        return {"status": DATA_MISSING, "reason": f"error: {type(exc).__name__}"}
