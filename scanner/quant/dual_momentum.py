"""Dual momentum macro core: `python -m scanner watch-dual-momentum [--backtest] [--dry-run]`.

RETIRED from the schedule and the dashboard (Task Z, 2026-12-23): the 2018-2026 backtest returned 7.69% a
year vs SPY's 13.51% (-5.82 pp), so only engines with positive excess alpha are shown. Kept for manual reruns.

Antonacci-style dual momentum with Clenow-style volatility parity, on liquid ETFs only (low turnover,
no single-stock risk). Evaluated once a month, on the first session, from closes before it:

  Risk assets  SPY QQQ XLK XLV XLF XLI XLE XLY XLP (US) | ISF.L EWU EFA EEM (UK / global) | GLD (gold)
  Cash         SHV (short Treasuries; BIL when SHV has no price)

  1. Relative momentum: rank risk assets by the composite 1m + 3m + 6m total return (21 / 63 / 126
     sessions) in excess of cash over the same windows.
  2. Absolute momentum (crash protection): of the top 3, only those whose 6-month return beats cash
     are held; the rest of their slot goes to cash. When none beats cash (e.g. 2022), 100% cash.
  3. Volatility parity: the held assets are weighted 1 / 20-day realised volatility, then scaled so
     the portfolio's 20-day realised volatility is at most 12% a year (never levered; the unused
     part is cash).

Backtest (--backtest): monthly walk-forward 2018-2026 on dividend-adjusted closes, 10 bps round trip
per unit of turnover, daily marks, against SPY buy-and-hold. Writes data/dual_momentum_backtest.json;
the live allocation is data/dual_momentum.json (weekly, alpha.yml). Paper only: never pushes or trades.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from ..config import DATA_DIR

log = logging.getLogger(__name__)

RISK = ("SPY", "QQQ", "XLK", "XLV", "XLF", "XLI", "XLE", "XLY", "XLP", "ISF.L", "EWU", "EFA", "EEM", "GLD")
CASH, CASH_FALLBACK = "SHV", "BIL"
BENCH = "SPY"
LOOKBACKS = (21, 63, 126)
ABS_LOOKBACK = 126
VOL_DAYS = 20
TOP_N = 3
TARGET_VOL = 0.12
COST_RT = 0.0010
BT_START = date(2018, 1, 1)
FILE, BACKTEST = "dual_momentum.json", "dual_momentum_backtest.json"


def _ret(px: np.ndarray, i: int, n: int) -> Optional[float]:
    """Pure: total return from close i-1-n to close i-1 (prices strictly before session i)."""
    if i - 1 - n < 0 or i - 1 >= len(px) or not (math.isfinite(px[i - 1]) and math.isfinite(px[i - 1 - n])) or px[i - 1 - n] <= 0:
        return None
    return float(px[i - 1] / px[i - 1 - n] - 1)


def momentum(px: dict, cash: np.ndarray, i: int) -> list[dict]:
    """Pure: [{ticker, score, excess_6m, r1m, r3m, r6m}] for every risk asset priced over 126 sessions
    before session i, best composite excess score first."""
    c = [_ret(cash, i, n) for n in LOOKBACKS]
    if any(x is None for x in c):
        c = [0.0, 0.0, 0.0]
    out = []
    for t, p in px.items():
        r = [_ret(p, i, n) for n in LOOKBACKS]
        if any(x is None for x in r):
            continue
        out.append({"ticker": t, "score": round(sum(r) - sum(c), 6), "excess_6m": round(r[2] - c[2], 6),
                    "r1m": round(r[0] * 100, 2), "r3m": round(r[1] * 100, 2), "r6m": round(r[2] * 100, 2)})
    return sorted(out, key=lambda x: (-x["score"], x["ticker"]))


def realised_vol(p: np.ndarray, i: int, n: int = VOL_DAYS) -> Optional[float]:
    """Pure: annualised stdev of the n daily returns before session i."""
    w = p[max(0, i - n - 1):i]
    if len(w) < n + 1 or not np.all(np.isfinite(w)):
        return None
    r = w[1:] / w[:-1] - 1
    sd = float(r.std(ddof=1))
    return sd * math.sqrt(252) if sd > 0 else None


def inverse_vol_weights(vols: dict) -> dict:
    """Pure: {ticker: w} proportional to 1 / vol, summing to 1."""
    inv = {t: 1.0 / v for t, v in vols.items() if v and v > 0}
    s = sum(inv.values())
    return {t: x / s for t, x in inv.items()} if s else {}


def portfolio_vol(px: dict, w: dict, i: int, n: int = VOL_DAYS) -> Optional[float]:
    """Pure: annualised realised volatility of the weighted basket over the n sessions before i."""
    if not w:
        return 0.0
    rs = []
    for t in w:
        seg = px[t][max(0, i - n - 1):i]
        if len(seg) < n + 1 or not np.all(np.isfinite(seg)):
            return None
        rs.append(seg[1:] / seg[:-1] - 1)
    port = np.sum([w[t] * r for t, r in zip(w, rs)], axis=0)
    return float(port.std(ddof=1) * math.sqrt(252))


def allocate(px: dict, cash: np.ndarray, i: int, top_n: int = TOP_N, target_vol: float = TARGET_VOL) -> dict:
    """Pure: the allocation for session i. {weights {ticker or CASH: w}, ranking, held, gate, scale, ...}."""
    rank = momentum(px, cash, i)
    top = rank[:top_n]
    held = [r["ticker"] for r in top if r["excess_6m"] > 0]
    gate = "RISK_ON" if len(held) == len(top) and top else "PARTIAL" if held else "CASH"
    if not held:
        return {"weights": {CASH: 1.0}, "ranking": rank, "held": [], "gate": "CASH", "scale": 0.0,
                "est_vol_pct": 0.0, "slots_to_cash": len(top)}
    vols = {t: realised_vol(px[t], i) for t in held}
    vols = {t: v for t, v in vols.items() if v}
    base = inverse_vol_weights(vols)
    slot = len(held) / len(top)                      # a failed absolute-momentum slot stays in cash
    base = {t: w * slot for t, w in base.items()}
    pv = portfolio_vol(px, base, i)
    scale = 1.0 if not pv else min(1.0, target_vol / pv)
    w = {t: x * scale for t, x in base.items()}
    w[CASH] = max(0.0, 1.0 - sum(w.values()))
    return {"weights": w, "ranking": rank, "held": held, "gate": gate, "scale": round(scale, 4),
            "est_vol_pct": None if pv is None else round(pv * scale * 100, 2), "slots_to_cash": len(top) - len(held),
            "vols_pct": {t: round(v * 100, 2) for t, v in vols.items()}}


def _ffill(c: list, cal: list) -> np.ndarray:
    out, j, last = np.full(len(cal), np.nan), 0, np.nan
    c = sorted(c)
    for k, d in enumerate(cal):
        while j < len(c) and c[j][0] <= d:
            last = c[j][1] if c[j][1] else last
            j += 1
        out[k] = last
    return out


def _metrics(curve: list) -> dict:
    v = np.array([x[1] for x in curve])
    if len(v) < 2:
        return {"cagr_pct": None, "max_drawdown_pct": None, "sortino": None, "vol_pct": None}
    days = (curve[-1][0] - curve[0][0]).days or 1
    r = v[1:] / v[:-1] - 1
    down = math.sqrt(float(np.mean(np.minimum(r, 0) ** 2)))
    return {"cagr_pct": round(((v[-1] / v[0]) ** (365.25 / days) - 1) * 100, 2),
            "max_drawdown_pct": round(float((v / np.maximum.accumulate(v) - 1).min()) * 100, 2),
            "sortino": None if not down else round(float(r.mean()) / down * math.sqrt(252), 3),
            "vol_pct": round(float(r.std()) * math.sqrt(252) * 100, 2),
            "total_return_pct": round((v[-1] / v[0] - 1) * 100, 2)}


def backtest(closes: dict, end: date, start: date = BT_START, cost_rt: float = COST_RT) -> dict:
    """Pure: the monthly walk-forward. closes {ticker: [(date, adj close)]} incl. CASH (or CASH_FALLBACK) and BENCH."""
    cash_key = CASH if closes.get(CASH) else CASH_FALLBACK
    cal = sorted({d for t, c in closes.items() for d, _ in c if d <= end and (t in RISK or t == cash_key)})
    P = {t: _ffill(closes[t], cal) for t in RISK if closes.get(t)}
    cash = _ffill(closes.get(cash_key) or [], cal)
    bench = P.get(BENCH) if BENCH in P else _ffill(closes.get(BENCH) or [], cal)
    rebal, seen = [], set()
    for k, d in enumerate(cal):
        if d >= start and (d.year, d.month) not in seen:
            seen.add((d.year, d.month))
            rebal.append(k)
    if not rebal:
        return {"error": "no history from the start date"}
    allp = {**P, CASH: cash}
    v, w_prev, curve, bcurve, months, turns = 100.0, {}, [], [], [], []
    b0, i0 = bench[rebal[0]], rebal[0]
    curve.append((cal[i0], v))
    bcurve.append((cal[i0], 100.0))
    for n, i in enumerate(rebal):
        nxt = rebal[n + 1] if n + 1 < len(rebal) else len(cal) - 1
        a = allocate(P, cash, i)
        w = a["weights"]
        names = set(w) | set(w_prev)
        turn = sum(abs(w.get(t, 0) - w_prev.get(t, 0)) for t in names)
        cost = turn * cost_rt / 2
        turns.append(turn / 2)
        v *= 1 - cost
        v0 = v
        units = {t: v * x / allp[t][i] for t, x in w.items() if x > 0 and math.isfinite(allp[t][i]) and allp[t][i] > 0}
        for s in range(i + 1, nxt + 1):
            v = sum(u * allp[t][s] for t, u in units.items())
            curve.append((cal[s], v))
            bcurve.append((cal[s], 100.0 * bench[s] / b0))
        w_prev = {t: units[t] * allp[t][nxt] / v for t in units} if v else {}
        months.append({"date": cal[i].isoformat(), "gate": a["gate"], "held": a["held"],
                       "weights": {t: round(x * 100, 1) for t, x in w.items() if x > 0.0005},
                       "turnover_pct": round(turn / 2 * 100, 1), "return_pct": round((v / v0 - 1) * 100, 2),
                       "spy_pct": round(float(bench[nxt] / bench[i] - 1) * 100, 2)})
    m, b = _metrics(curve), _metrics(bcurve)
    pr = np.array([x[1] for x in curve])
    br = np.array([x[1] for x in bcurve])
    ex = (pr[1:] / pr[:-1] - 1) - (br[1:] / br[:-1] - 1)
    def calendar(c):
        out, last = {}, {}
        for d, x in c:
            last[d.year] = x
        prev = c[0][1]
        for y in sorted(last):
            out[str(y)] = round(float(last[y] / prev - 1) * 100, 2)
            prev = last[y]
        return out
    def window(c, lo, hi):
        return [x for x in c if lo <= x[0] <= hi]
    stress = {}
    for name, lo, hi in (("covid_2020", date(2020, 2, 19), date(2020, 3, 23)), ("bear_2022", date(2022, 1, 3), date(2022, 10, 12))):
        pc, bc = window(curve, lo, hi), window(bcurve, lo, hi)
        if len(pc) > 1:
            stress[name] = {"from": pc[0][0].isoformat(), "to": pc[-1][0].isoformat(),
                            "portfolio_pct": round(float(pc[-1][1] / pc[0][1] - 1) * 100, 2),
                            "spy_pct": round(float(bc[-1][1] / bc[0][1] - 1) * 100, 2)}
    return {"start": curve[0][0].isoformat(), "end": curve[-1][0].isoformat(), "rebalance": "monthly",
            "cash": cash_key, **m, "alpha_vs_spy_pct": round(m["cagr_pct"] - b["cagr_pct"], 2),
            "information_ratio": round(float(ex.mean()) / float(ex.std()) * math.sqrt(252), 3) if ex.std() > 0 else None,
            "monthly_turnover_pct": round(float(np.mean(turns[1:])) * 100, 1) if len(turns) > 1 else None,
            "months_in_cash": sum(x["gate"] == "CASH" for x in months), "months": months,
            "benchmark": {"name": "SPY buy and hold (total return)", **b},
            "calendar_years": {"portfolio": calendar(curve), "spy": calendar(bcurve)}, "stress": stress,
            "curve": [(d.isoformat(), round(x, 3)) for d, x in curve[::5]],
            "benchmark_curve": [(d.isoformat(), round(x, 3)) for d, x in bcurve[::5]]}


def bars(tickers: list[str], start: date) -> dict:
    from . import alpha_model
    return alpha_model.bars(tickers, start)


def _write(p: Path, doc: dict) -> None:
    from ..state import atomic_write_text
    atomic_write_text(p, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")


def run_backtest(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Callable = bars) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    closes = bars_fn(list(RISK) + [CASH, CASH_FALLBACK], date(BT_START.year - 1, 1, 1))
    doc = {"run_utc": now.isoformat(timespec="minutes"), "universe": list(RISK), **backtest(closes, now.date()),
           "costs": "10 bps round trip per unit of turnover", "rules": {"lookbacks": LOOKBACKS, "absolute": ABS_LOOKBACK,
           "top_n": TOP_N, "vol_days": VOL_DAYS, "target_vol_pct": TARGET_VOL * 100},
           "caveats": ["ISF.L returns are in GBP, the others in USD (no currency hedge modelled)",
                       "closes on the rebalance day: no intraday slippage beyond the 10 bps"]}
    if not dry_run and not doc.get("error"):
        _write(Path(data_dir or DATA_DIR) / BACKTEST, doc)
    return doc


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Callable = bars) -> dict:
    """The allocation held this month (set on its first session) and today's signal for the next one."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    closes = bars_fn(list(RISK) + [CASH, CASH_FALLBACK], now.date() - timedelta(days=400))
    cash_key = CASH if closes.get(CASH) else CASH_FALLBACK
    cal = sorted({d for t, c in closes.items() for d, _ in c if t in RISK or t == cash_key})
    P = {t: _ffill(closes[t], cal) for t in RISK if closes.get(t)}
    cash = _ffill(closes.get(cash_key) or [], cal)
    first = next(k for k, d in enumerate(cal) if (d.year, d.month) == (cal[-1].year, cal[-1].month))
    held, sig = allocate(P, cash, first), allocate(P, cash, len(cal))
    def view(a, d):
        return {"as_of": d, "gate": a["gate"], "held": a["held"], "scale": a["scale"], "est_vol_pct": a["est_vol_pct"],
                "weights_pct": {t: round(x * 100, 1) for t, x in a["weights"].items() if x > 0.0005},
                "ranking": a["ranking"][:8]}
    doc = {"run_utc": now.isoformat(timespec="minutes"), "cash": cash_key,
           "allocation": view(held, cal[first].isoformat()), "signal": view(sig, cal[-1].isoformat()),
           "rebalance": "first session of each month", "target_vol_pct": TARGET_VOL * 100}
    if not dry_run:
        _write(Path(data_dir or DATA_DIR) / FILE, doc)
    return {"doc": doc, "written": [] if dry_run else [FILE]}


def load(data_dir=None, name: str = FILE) -> dict:
    p = Path(data_dir or DATA_DIR) / name
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def report(out: dict) -> str:
    a, s = out["doc"]["allocation"], out["doc"]["signal"]
    return (f"Dual momentum: held since {a['as_of']} {a['gate']} {a['weights_pct']} | signal {s['as_of']} {s['gate']} "
            f"{s['weights_pct']} | top ranks " + ", ".join(f"{r['ticker']} {r['score']*100:+.1f}" for r in s["ranking"][:5]))


def backtest_report(doc: dict) -> str:
    if doc.get("error"):
        return f"Dual momentum backtest: {doc['error']}"
    b = doc["benchmark"]
    return (f"Dual momentum backtest {doc['start']} -> {doc['end']}: CAGR {doc['cagr_pct']}% vs SPY {b['cagr_pct']}% "
            f"(alpha {doc['alpha_vs_spy_pct']:+} pp) | max DD {doc['max_drawdown_pct']}% vs {b['max_drawdown_pct']}% | "
            f"Sortino {doc['sortino']} vs {b['sortino']} | vol {doc['vol_pct']}% | IR {doc['information_ratio']} | "
            f"turnover {doc['monthly_turnover_pct']}%/month | {doc['months_in_cash']} months in cash\n"
            f"  stress {doc['stress']}\n  years {doc['calendar_years']['portfolio']}\n  spy   {doc['calendar_years']['spy']}")
