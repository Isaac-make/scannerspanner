"""Volatility-scaled quarter-Kelly position sizer + portfolio drawdown circuit breaker:
`python -m scanner size-positions [--dry-run]` (after the 22:45 UTC scorecard).

Primary alpha catalyst engines: COMMERCE and MATERIAL_8K (the two whose scored trades beat SPY / ^FTSE
over identical dates); flagged on every row and in position_sizes.json for the dashboard. WIDENET and
OPTIONS_SWEEP stay DISABLED at £0 (scorecard.SILENT_ENGINES).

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

Before any of that (Task P+Q):
  quarantine       an engine with >= 8 scored trades and negative expectancy is QUARANTINED: £0,
                   watch-only, whatever its badge (it keeps logging and being scored)
  market regime    scanner/quant/regime.py, SPY for US listings, ^FTSE for London: BULL 1.0x,
                   CAUTION 0.5x with single-source TESTING at £0, BEAR 0.25x for PROVEN EDGE /
                   CONFLUENCE stocks above their own 200-day MA, £0 for everything else
  high conviction  PROVEN EDGE engines and CONFLUENCE: quarter-Kelly clamped to £4,000-£6,000
                   (8-12% of £50k), cut to £500 / (2 x ATR%) when the stock is volatile; no £2,500 cap

Writes data/position_sizes.json and each open trade's size into data/open_trades.json (size_gbp,
size_basis), so the dashboard never shows a blank size. Never pushes.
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
RECENT_DAYS = 30            # every signal the dashboard feed still lists gets a size
QUARANTINE_MIN_SCORED = 8
HIGH_CONVICTION_GBP = (4000.0, 6000.0)   # 8-12% of £50k for PROVEN EDGE / CONFLUENCE in a BULL market
HIGH_RISK_GBP = 500.0                    # 1.0% risk on a 2-ATR stop caps a volatile high-conviction size
FILE = "position_sizes.json"
PROVEN, TESTING, NO_EDGE = "PROVEN EDGE", "TESTING", "NO EDGE"
PRIMARY_ENGINES = ("COMMERCE", "MATERIAL_8K")   # benchmark-beating catalyst engines (highlighted, sized by the same rules)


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


def quarantined(v: Optional[dict]) -> bool:
    """Pure: >= 8 scored trades and negative expectancy = QUARANTINED (watch-only, £0)."""
    v = v or {}
    exp = v.get("expectancy_pct")
    return (v.get("scored") or 0) >= QUARANTINE_MIN_SCORED and exp is not None and exp < 0


def size(verdict: Optional[dict], atr: Optional[float], breaker_mult: float = 1.0, regime: Optional[str] = None,
         engine: str = "", sources: int = 1, above_own_200d: Optional[bool] = None) -> dict:
    """Pure: {gbp, basis, vol_gbp, kelly, ...} for one signal. Order: quarantine, NO EDGE, market
    regime, then the size (high conviction / proven / testing), x regime x drawdown breaker.
    Never None: without a 20-day ATR the floor of the signal's band is used."""
    from . import regime as rg
    badge = (verdict or {}).get("verdict") or TESTING
    vg = vol_size(atr)
    k = kelly(verdict or {})
    qk = None if k is None else round(max(k, 0) * KELLY_FRACTION * BANKROLL_GBP, 2)
    out = {"verdict": badge, "atr_pct": None if atr is None else round(atr * 100, 2), "vol_gbp": vg, "kelly": k,
           "quarter_kelly_gbp": qk, "breaker_mult": breaker_mult, "regime": regime, "quarantined": False}
    from ..scorecard import SILENT_ENGINES
    if engine in SILENT_ENGINES:
        return {**out, "gbp": 0.0, "quarantined": True, "zero_reason": "DISABLED",
                "basis": "DISABLED — 0 allocation (no standalone virtual trades; Wide-Net votes in CONFLUENCE only)"}
    if quarantined(verdict):
        return {**out, "gbp": 0.0, "quarantined": True, "zero_reason": "QUARANTINED",
                "basis": f"QUARANTINED — watch-only ({verdict.get('scored')} scored, expectancy {verdict.get('expectancy_pct'):+.2f}%)"}
    if badge == NO_EDGE:
        return {**out, "gbp": 0.0, "zero_reason": "NO EDGE", "basis": "NO EDGE: no position"}
    rmult, block = rg.gate(regime, badge, engine, sources, above_own_200d)
    if block:
        return {**out, "gbp": 0.0, "regime_mult": 0.0, "zero_reason": f"{regime} REGIME", "basis": block}
    high = badge == PROVEN or engine == "CONFLUENCE"
    if badge == PROVEN and k is not None and k <= 0:
        return {**out, "gbp": 0.0, "zero_reason": "KELLY <= 0", "basis": "PROVEN EDGE but Kelly <= 0 (win rate too low for its payoff): no position"}
    if high:   # concentrated: quarter-Kelly inside 8-12% of capital, cut when a 2-ATR stop would risk > 1%
        lo, hi = HIGH_CONVICTION_GBP
        g = min(max(qk if qk is not None else lo, lo), hi)
        if atr:
            g = min(g, HIGH_RISK_GBP / (STOP_ATR * atr))
        basis = ("PROVEN EDGE" if badge == PROVEN else "CONFLUENCE") + ": quarter-Kelly in £4,000-£6,000, volatility-capped"
        if not atr:
            basis += " (no 20-day ATR: Kelly only)"
    elif vg is None:
        g, basis = TEST_BAND[0], "TESTING: no 20-day ATR, test-band floor"
    else:
        g = min(max(vg, TEST_BAND[0]), TEST_BAND[1])
        basis = "TESTING: volatility size in the £250-£500 test band"
    if rmult != 1.0:
        basis += f" x {rmult:g} ({regime} regime)"
    if breaker_mult != 1.0:
        basis += f" x {breaker_mult:g} (drawdown breaker)"
    return {**out, "gbp": round(g * rmult * breaker_mult, 2), "regime_mult": rmult, "zero_reason": None, "basis": basis}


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
    """[{engine, ticker, date, source, sources}] - open / pending trades plus ledger signals of the
    last 30 days (the revisions ledger included); `sources` = scanners agreeing (CONFLUENCE rows)."""
    from .. import csvlog, scorecard
    d = Path(data_dir or DATA_DIR)
    today = today or datetime.now(timezone.utc).date()
    seen, out = set(), []
    conf = {}
    for r in csvlog.read(d / "confluence_ledger.csv")[1]:
        conf[r.get("ticker")] = max(conf.get(r.get("ticker"), 0), len([x for x in str(r.get("scanners") or "").split("+") if x]))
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
    for x in out:
        x["sources"] = conf.get(x["ticker"], 2) if x["engine"] == "CONFLUENCE" else 1
    return out


def above_200d(bars: list[tuple]) -> Optional[bool]:
    """Pure: the stock's last close above its own 200-day average (None with < 200 bars)."""
    xs = [b[4] for b in bars if b[4]]
    return None if len(xs) < 200 else xs[-1] > sum(xs[-200:]) / 200


def _bars(tickers: list[str]) -> dict:
    from .. import scorecard
    return scorecard.fetch_bars(tickers, datetime.now(timezone.utc).date() - timedelta(days=310))  # ATR + own 200d MA


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Callable = _bars,
        verdicts_fn: Optional[Callable] = None, regime_doc: Optional[dict] = None) -> dict:
    from .. import scorecard
    from ..state import atomic_write_text
    from . import regime as rg
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    vs = {v["engine"]: v for v in (verdicts_fn or scorecard.verdicts)(data_dir)}
    if regime_doc is None:
        regime_doc = rg.run(dry_run=dry_run, now=now, data_dir=data_dir)   # also writes data/regime.json
    br = breaker(equity_curve(data_dir))
    sigs = active_signals(data_dir, now.date())
    bars = bars_fn(sorted({s["ticker"] for s in sigs})) if sigs else {}
    rows = []
    for s in sigs:
        b = bars.get(s["ticker"]) or []
        rows.append({**s, **size(vs.get(s["engine"]), atr_pct(b), br["multiplier"], rg.for_ticker(regime_doc, s["ticker"]),
                                 s["engine"], s.get("sources", 1), above_200d(b)), "primary": s["engine"] in PRIMARY_ENGINES})
    dsz = {m: {e: size(v, None, br["multiplier"], (regime_doc.get(m) or {}).get("regime"), e)
               for e, v in vs.items()} for m in ("US", "UK")}
    defaults = {m: {e: x["gbp"] for e, x in dsz[m].items()} for m in dsz}   # the dashboard's size for a row not listed here
    default_reasons = {m: {e: x["zero_reason"] for e, x in dsz[m].items() if x["zero_reason"]} for m in dsz}
    by_ticker = {}
    for r in rows:  # one card per ticker: the largest recommended size across its engines
        cur = by_ticker.get(r["ticker"])
        if cur is None or (r["gbp"] or 0) > (cur["gbp"] or 0):
            by_ticker[r["ticker"]] = r
    doc = {"run_utc": now.isoformat(timespec="minutes"), "bankroll_gbp": BANKROLL_GBP, "risk_gbp": RISK_GBP,
           "max_gbp": MAX_GBP, "test_band_gbp": list(TEST_BAND), "kelly_fraction": KELLY_FRACTION, "breaker": br,
           "regime": {m: (regime_doc.get(m) or {}).get("regime") for m in ("US", "UK")},
           "engines": {e: {"verdict": v["verdict"], "kelly": kelly(v), "quarantined": quarantined(v)} for e, v in vs.items()},
           "quarantined": sorted(set(e for e, v in vs.items() if quarantined(v)) | set(scorecard.SILENT_ENGINES)),
           "primary_engines": list(PRIMARY_ENGINES), "disabled_engines": list(scorecard.SILENT_ENGINES),
           "defaults": defaults, "default_reasons": default_reasons, "signals": rows, "by_ticker": by_ticker}
    written = []
    if not dry_run:
        atomic_write_text(d / FILE, json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
        written.append(FILE)
        ot_path = d / scorecard.OPEN_TRADES
        ot = _json(ot_path)
        if ot.get("trades"):   # each open trade carries its recommended size (Section 02's Size column)
            for t in ot["trades"]:
                eng = scorecard.ENGINE_NAME.get(t.get("engine"), t.get("engine"))
                r = next((x for x in rows if x["ticker"] == t.get("ticker") and x["engine"] == eng), None)
                t["size_gbp"] = r["gbp"] if r else defaults["UK" if str(t.get("ticker", "")).endswith(".L") else "US"].get(eng)
                t["size_basis"] = r["basis"] if r else "engine default"
                mk = "UK" if str(t.get("ticker", "")).endswith(".L") else "US"
                t["size_reason"] = r.get("zero_reason") if r else default_reasons[mk].get(eng)   # why £0 (None: a real size)
            atomic_write_text(ot_path, json.dumps(ot, indent=1, ensure_ascii=False) + "\n")
            written.append(scorecard.OPEN_TRADES)
    return {"doc": doc, "written": written}


def report(out: dict) -> str:
    doc, b = out["doc"], out["doc"]["breaker"]
    lines = [f"Position sizes {doc['run_utc']}: {len(doc['signals'])} signal(s) | equity £{b['equity_gbp']:,.0f} "
             f"drawdown {b['drawdown_pct']:+.2f}% | breaker {'ON (0.5x)' if b['active'] else 'off'} | regime US "
             f"{doc['regime']['US']} / UK {doc['regime']['UK']} | quarantined {', '.join(doc['quarantined']) or 'none'}"]
    for r in doc["signals"]:
        g = "—" if r["gbp"] is None else f"£{r['gbp']:,.0f}"
        lines.append(f"  {r['ticker']} ({r['engine']}, {r['verdict']}): {g} | ATR {r['atr_pct']}% | {r['basis']}")
    return "\n".join(lines)
