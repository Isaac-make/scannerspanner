"""Volatility-scaled quarter-Kelly position sizer + portfolio drawdown circuit breaker:
`python -m scanner size-positions [--dry-run]` (after the 22:45 UTC scorecard).

For every active signal (each open or pending trade in data/open_trades.json, plus every ledger
signal of the last 7 days, revision-momentum hits included) on a £50,000 bankroll:

  volatility size  position_gbp = 250 / (2 * ATR_pct)   (0.50% = £250 risk per trade, a 2-ATR
                   stop; ATR = 20-day average true range as a fraction of the close), capped at
                   5.0% = £2,500
  edge             by the engine's live Scoreboard Verdict:
                     NO EDGE      £0
                     TESTING      the volatility size clamped to the £250-£500 test band
                     PROVEN EDGE  min(volatility size, 0.25 x Kelly x bankroll, £2,500), where
                                  Kelly f* = W - (1 - W) / R (W = win rate, R = avg win / avg loss)
  circuit breaker  equity = £50,000 + simulated closed P&L (the scoreboard's £1,000 per alert,
                   in alert-date order) + open P&L. Once the drawdown from the equity peak
                   reaches -5.0% (-£2,500) every size is halved (0.5x) until equity recovers
                   above -2.5%. The state is replayed over the whole curve each run, so it needs
                   no state file and cannot drift.

Writes data/position_sizes.json only (the dashboard shows the size on the signal and open-trade
cards). Never pushes.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

log = logging.getLogger(__name__)

BANKROLL_GBP = 50000.0
RISK_GBP = 250.0            # 0.50% of the bankroll per trade
STOP_ATR = 2.0
MAX_GBP = 2500.0            # 5.0% per position
TEST_BAND = (250.0, 500.0)
KELLY_FRACTION = 0.25
ATR_DAYS = 20
BREAKER_TRIGGER_PCT = -5.0
BREAKER_RELEASE_PCT = -2.5
BREAKER_MULT = 0.5
RECENT_DAYS = 7
FILE = "position_sizes.json"
PROVEN, TESTING, NO_EDGE = "PROVEN EDGE", "TESTING", "NO EDGE"


def atr_pct(bars: list[tuple], days: int = ATR_DAYS) -> Optional[float]:
    """Pure: the `days`-session average true range over bars [(date, o, h, l, c)] as a fraction
    of the last close (None with fewer than days + 1 bars)."""
    if len(bars) < days + 1:
        return None
    trs = []
    for prev, cur in zip(bars[-days - 1:-1], bars[-days:]):
        h, l, pc = cur[2], cur[3], prev[4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    last = bars[-1][4]
    return round(sum(trs) / days / last, 5) if last else None


def vol_size(atr: Optional[float]) -> Optional[float]:
    """Pure: £250 / (2 x ATR%), capped at £2,500."""
    if not atr or atr <= 0:
        return None
    return round(min(RISK_GBP / (STOP_ATR * atr), MAX_GBP), 2)


def kelly(v: dict) -> Optional[float]:
    """Pure: full Kelly fraction f* = W - (1 - W) / R from a scoreboard verdict line."""
    n, w = v.get("scored") or 0, v.get("wins") or 0
    aw, al = v.get("avg_win_pct"), v.get("avg_loss_pct")
    if not n or aw is None:
        return None
    W = w / n
    if al is None or al >= 0:
        return round(W, 4) if W else None  # no losing trade yet: R is unbounded, f* -> W
    R = aw / abs(al)
    return round(W - (1 - W) / R, 4) if R > 0 else None


def size(verdict: Optional[dict], atr: Optional[float], breaker_mult: float = 1.0) -> dict:
    """Pure: {gbp, basis, vol_gbp, kelly, ...} for one signal."""
    badge = (verdict or {}).get("verdict") or TESTING
    vg = vol_size(atr)
    k = kelly(verdict or {})
    out = {"verdict": badge, "atr_pct": None if atr is None else round(atr * 100, 2), "vol_gbp": vg,
           "kelly": k, "quarter_kelly_gbp": None if k is None else round(max(k, 0) * KELLY_FRACTION * BANKROLL_GBP, 2),
           "breaker_mult": breaker_mult}
    if badge == NO_EDGE:
        return {**out, "gbp": 0.0, "basis": "NO EDGE: no position"}
    if vg is None:
        return {**out, "gbp": None, "basis": "DATA_MISSING: no 20-day ATR"}
    if badge == PROVEN:
        qk = out["quarter_kelly_gbp"]
        g = min(vg, MAX_GBP, qk if qk is not None else MAX_GBP)
        basis = "PROVEN EDGE: min(volatility, 0.25x Kelly, £2,500)"
    else:
        g = min(max(vg, TEST_BAND[0]), TEST_BAND[1])
        basis = "TESTING: volatility size in the £250-£500 test band"
    if breaker_mult != 1.0:
        basis += f" x {breaker_mult:g} (drawdown breaker)"
    return {**out, "gbp": round(g * breaker_mult, 2), "basis": basis}


def breaker(curve: list[float], bankroll: float = BANKROLL_GBP) -> dict:
    """Pure: replays the circuit breaker over an equity curve (P&L points added to the bankroll):
    active from a drawdown <= -5.0% until the drawdown is back above -2.5%."""
    peak, active, dd, eq = bankroll, False, 0.0, bankroll
    for pnl in curve:
        eq = bankroll + pnl
        peak = max(peak, eq)
        dd = (eq / peak - 1) * 100
        if not active and dd <= BREAKER_TRIGGER_PCT:
            active = True
        elif active and dd > BREAKER_RELEASE_PCT:
            active = False
    return {"equity_gbp": round(eq, 2), "peak_gbp": round(peak, 2), "drawdown_pct": round(dd, 2),
            "drawdown_gbp": round(eq - peak, 2), "active": active, "multiplier": BREAKER_MULT if active else 1.0,
            "trigger_pct": BREAKER_TRIGGER_PCT, "release_pct": BREAKER_RELEASE_PCT}


def equity_curve(data_dir=None) -> list[float]:
    """Cumulative simulated P&L: closed trades in alert-date order, then the open P&L on top."""
    from .. import csvlog, scorecard
    d = Path(data_dir or DATA_DIR)
    closed = []
    for name, fname, col in scorecard.LEDGERS:
        for r in scorecard.trade_rows(csvlog.read(d / fname)[1], col):
            v = scorecard.trade_ret(r)
            if v is not None:
                closed.append((str(r.get(col) or "")[:10], scorecard.STAKE_GBP * v / 100))
    closed.sort(key=lambda x: x[0])
    cum, out = 0.0, []
    for _, p in closed:
        cum += p
        out.append(cum)
    ot = _json(d / scorecard.OPEN_TRADES)
    out.append(cum + float(((ot.get("totals") or {}).get("pnl_gbp")) or 0.0))
    return out


def _json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def active_signals(data_dir=None, today: Optional[date] = None) -> list[dict]:
    """[{engine, ticker, date, source}] - open / pending trades plus ledger signals of the last 7 days
    (the revisions ledger included)."""
    from .. import csvlog, scorecard
    d = Path(data_dir or DATA_DIR)
    today = today or datetime.now(timezone.utc).date()
    seen, out = set(), []
    for t in _json(d / scorecard.OPEN_TRADES).get("trades") or []:
        k = (scorecard.ENGINE_NAME.get(t.get("engine"), t.get("engine")), t.get("ticker"))
        if k[1] and k not in seen:
            seen.add(k)
            out.append({"engine": k[0], "ticker": k[1], "date": t.get("date"), "source": "open_trades.json"})
    for name, fname, col in scorecard.LEDGERS:
        for r in scorecard.trade_rows(csvlog.read(d / fname)[1], col):
            dd = scorecard._date(r.get(col))
            k = (scorecard.ENGINE_NAME.get(name, name), r.get("ticker"))
            if dd and k[1] and (today - dd).days <= RECENT_DAYS and k not in seen:
                seen.add(k)
                out.append({"engine": k[0], "ticker": k[1], "date": dd.isoformat(), "source": fname})
    from . import revisions  # digest-only voter: sized too (no scoreboard verdict yet -> TESTING band)
    for r in csvlog.read(d / revisions.LEDGER)[1]:
        dd = scorecard._date(r.get("date"))
        k = ("REVISIONS", r.get("ticker"))
        if dd and k[1] and (today - dd).days <= RECENT_DAYS and k not in seen:
            seen.add(k)
            out.append({"engine": k[0], "ticker": k[1], "date": dd.isoformat(), "source": revisions.LEDGER})
    return out


def _bars(tickers: list[str]) -> dict:
    from .. import scorecard
    return scorecard.fetch_bars(tickers, datetime.now(timezone.utc).date() - timedelta(days=60))


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Callable = _bars,
        verdicts_fn: Optional[Callable] = None) -> dict:
    from .. import scorecard
    from ..state import atomic_write_text
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    vs = {v["engine"]: v for v in (verdicts_fn or scorecard.verdicts)(data_dir)}
    br = breaker(equity_curve(data_dir))
    sigs = active_signals(data_dir, now.date())
    bars = bars_fn(sorted({s["ticker"] for s in sigs})) if sigs else {}
    rows = []
    for s in sigs:
        rows.append({**s, **size(vs.get(s["engine"]), atr_pct(bars.get(s["ticker"]) or []), br["multiplier"])})
    by_ticker = {}
    for r in rows:  # one card per ticker: the largest recommended size across its engines
        cur = by_ticker.get(r["ticker"])
        if cur is None or (r["gbp"] or 0) > (cur["gbp"] or 0):
            by_ticker[r["ticker"]] = r
    doc = {"run_utc": now.isoformat(timespec="minutes"), "bankroll_gbp": BANKROLL_GBP, "risk_gbp": RISK_GBP,
           "max_gbp": MAX_GBP, "test_band_gbp": list(TEST_BAND), "kelly_fraction": KELLY_FRACTION, "breaker": br,
           "engines": {e: {"verdict": v["verdict"], "kelly": kelly(v)} for e, v in vs.items()},
           "signals": rows, "by_ticker": by_ticker}
    if not dry_run:
        atomic_write_text(d / FILE, json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    return {"doc": doc, "written": [] if dry_run else [FILE]}


def report(out: dict) -> str:
    doc, b = out["doc"], out["doc"]["breaker"]
    lines = [f"Position sizes {doc['run_utc']}: {len(doc['signals'])} signal(s) | equity £{b['equity_gbp']:,.0f} "
             f"drawdown {b['drawdown_pct']:+.2f}% | breaker {'ON (0.5x)' if b['active'] else 'off'}"]
    for r in doc["signals"]:
        g = "—" if r["gbp"] is None else f"£{r['gbp']:,.0f}"
        lines.append(f"  {r['ticker']} ({r['engine']}, {r['verdict']}): {g} | ATR {r['atr_pct']}% | {r['basis']}")
    return "\n".join(lines)
