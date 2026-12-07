"""Post-Earnings Announcement Drift (PEAD) breakout detector.

For a ticker that reported within the last 1-5 trading days, a PEAD_BREAKOUT needs all four:
  a) EPS surprise >= +15% vs the consensus estimate, with positive reported EPS
     (estimate missing or zero -> DATA_MISSING: never divide by zero)
  b) reaction-session gain >= +5% (reaction close vs the close before it: gap + follow-through)
  c) reaction-session volume >= 2.5x the average of the 30 sessions before it
  d) latest close within 10% of the 52-week high (252 sessions)
Stop-loss = the reaction session's low. Exit = reaction session + 60 calendar days, rolled back
to Friday if that lands on a weekend.

Timestamps: every earnings timestamp from yfinance is normalised to aware UTC first. The
reaction session is found in New York time: a report before 16:00 ET trades that same session
(pre-market reports), at or after 16:00 ET the next session. Session dates are exchange dates.
Every yfinance call is wrapped: a failure is DATA_MISSING for that ticker, never a crash.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
import math
from datetime import date, datetime, time, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from ..commerce.earnings import to_utc
from . import DATA_MISSING, HIT, NO_SIGNAL, PEAD_BREAKOUT, exit_date

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
MARKET_CLOSE = time(16, 0)
_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="pead")
DEFAULTS = {"max_trading_days": 5, "min_eps_surprise_pct": 15.0, "min_reaction_gain_pct": 5.0,
            "min_volume_multiple": 2.5, "volume_lookback": 30, "max_below_52w_high_pct": 10.0,
            "exit_days": 60}


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def eps_surprise(actual: Any, estimate: Any) -> tuple[Optional[float], Optional[str]]:
    """Pure: (surprise %, None) or (None, why). Missing / zero estimate is DATA_MISSING."""
    a, e = _num(actual), _num(estimate)
    if a is None:
        return None, "reported EPS missing"
    if e is None:
        return None, "EPS estimate missing"
    if e == 0:
        return None, "EPS estimate is zero (surprise undefined)"
    return round((a - e) / abs(e) * 100, 2), None


def reaction_index(sessions: list[date], earnings_utc: datetime) -> Optional[int]:
    """Pure: index of the first session that traded on the news (None if it hasn't traded yet)."""
    et = earnings_utc.astimezone(ET)
    after_close = et.time() >= MARKET_CLOSE
    for i, d in enumerate(sessions):
        if d > et.date() or (d == et.date() and not after_close):
            return i
    return None


def evaluate(ticker: str, reports: list[dict], bars: list[dict], now: datetime, cfg: Optional[dict] = None) -> dict:
    """Pure. reports = [{"when": UTC datetime, "estimate", "actual"}]; bars = daily sessions, oldest
    first: [{"date", "open", "high", "low", "close", "volume"}]."""
    c = {**DEFAULTS, **(cfg or {})}
    out = {"ticker": ticker, "type": PEAD_BREAKOUT, "status": NO_SIGNAL, "reason": None, "gates": {}}
    done = [r for r in reports if r.get("when") and r["when"] <= now and _num(r.get("actual")) is not None]
    if not done:
        return {**out, "reason": "no reported earnings"}
    rep = max(done, key=lambda r: r["when"])
    out.update(earnings_utc=rep["when"].astimezone(timezone.utc).isoformat(timespec="minutes"),
               eps_actual=_num(rep.get("actual")), eps_estimate=_num(rep.get("estimate")))
    if not bars:
        return {**out, "status": DATA_MISSING, "reason": "no price history"}
    sessions = [b["date"] for b in bars]
    i = reaction_index(sessions, rep["when"])
    if i is None:
        return {**out, "reason": "reaction session has not traded yet"}
    age = len(bars) - i  # 1 = the reaction session is the latest session
    out.update(reaction_date=sessions[i].isoformat(), trading_days_since=age)
    if not 1 <= age <= int(c["max_trading_days"]):
        return {**out, "reason": f"last report was {age} trading days ago (window 1-{c['max_trading_days']})"}

    surprise, why = eps_surprise(rep.get("actual"), rep.get("estimate"))
    if surprise is None:
        out["gates"]["eps"] = {"status": DATA_MISSING, "reason": why}
        return {**out, "status": DATA_MISSING, "reason": why}
    lb = int(c["volume_lookback"])
    if i < lb:
        return {**out, "status": DATA_MISSING, "reason": f"fewer than {lb} sessions before the reaction day"}
    r, prev = bars[i], bars[i - 1]
    gain = (r["close"] / prev["close"] - 1) * 100 if prev["close"] else None
    avg_vol = sum(b["volume"] for b in bars[i - lb:i]) / lb
    vol_mult = r["volume"] / avg_vol if avg_vol else None
    last = bars[-1]
    high52 = max(b["high"] for b in bars[-252:])
    below = (1 - last["close"] / high52) * 100 if high52 else None
    out.update(eps_surprise_pct=surprise, reaction_gain_pct=round(gain, 2) if gain is not None else None,
               volume_multiple=round(vol_mult, 2) if vol_mult is not None else None,
               close=round(last["close"], 4), high_52w=round(high52, 4),
               pct_below_high=round(below, 2) if below is not None else None,
               stop_loss=round(r["low"], 4), exit_date=exit_date(sessions[i], int(c["exit_days"])).isoformat())
    g = out["gates"]
    g["eps"] = {"status": "PASS" if (out["eps_actual"] > 0 and surprise >= c["min_eps_surprise_pct"]) else "FAIL",
                "value": surprise, "need": f">= +{c['min_eps_surprise_pct']}% and EPS > 0"}
    g["reaction"] = {"status": "PASS" if gain is not None and gain >= c["min_reaction_gain_pct"] else "FAIL",
                     "value": out["reaction_gain_pct"], "need": f">= +{c['min_reaction_gain_pct']}%"}
    g["volume"] = {"status": "PASS" if vol_mult is not None and vol_mult >= c["min_volume_multiple"] else "FAIL",
                   "value": out["volume_multiple"], "need": f">= {c['min_volume_multiple']}x {lb}-day avg"}
    g["near_high"] = {"status": "PASS" if below is not None and below <= c["max_below_52w_high_pct"] else "FAIL",
                      "value": out["pct_below_high"], "need": f"<= {c['max_below_52w_high_pct']}% below 52w high"}
    failed = [k for k, v in g.items() if v["status"] != "PASS"]
    if failed:
        return {**out, "reason": "failed: " + ", ".join(failed)}
    return {**out, "status": HIT, "reason": "all four PEAD gates pass"}


def _fetch(sym: str) -> tuple[list[dict], list[dict]]:
    import yfinance as yf
    t = yf.Ticker(sym)
    reports = []
    df = t.get_earnings_dates(limit=8)
    if df is not None and not df.empty:
        for ts, row in df.iterrows():
            reports.append({"when": to_utc(ts), "estimate": row.get("EPS Estimate"), "actual": row.get("Reported EPS")})
    h = t.history(period="1y", interval="1d", auto_adjust=False)
    bars = []
    if h is not None and not h.empty:
        for ts, row in h.iterrows():
            vals = [_num(row.get(k)) for k in ("Open", "High", "Low", "Close", "Volume")]
            if None in vals or vals[3] <= 0:
                continue
            bars.append({"date": ts.date(), "open": vals[0], "high": vals[1], "low": vals[2], "close": vals[3],
                         "volume": vals[4]})
    return reports, bars


def check(company: dict, now: datetime, cfg: Optional[dict] = None, fetch: Callable = _fetch,
          timeout: float = 30.0) -> dict:
    """One ticker: never raises. Network / parsing failures are DATA_MISSING."""
    t = company["ticker"]
    try:
        reports, bars = _POOL.submit(fetch, t).result(timeout=timeout)
    except cf.TimeoutError:
        return {"ticker": t, "type": PEAD_BREAKOUT, "status": DATA_MISSING, "reason": f"yfinance timeout {timeout:.0f}s", "gates": {}}
    except Exception as exc:
        return {"ticker": t, "type": PEAD_BREAKOUT, "status": DATA_MISSING, "reason": f"yfinance error: {type(exc).__name__}", "gates": {}}
    if not reports:
        log.warning("[WARN] PEAD %s: yfinance returned no earnings dates (throttled or none listed)", t)
        return {"ticker": t, "type": PEAD_BREAKOUT, "status": DATA_MISSING,
                "reason": "yfinance returned no earnings dates", "gates": {}}
    try:
        return evaluate(t, reports, bars, now, cfg)
    except Exception as exc:  # belt and braces
        log.exception("PEAD evaluate failed for %s", t)
        return {"ticker": t, "type": PEAD_BREAKOUT, "status": DATA_MISSING, "reason": f"error: {type(exc).__name__}", "gates": {}}
