"""Quality-Value-Momentum (QVM) core portfolio: `python -m scanner watch-qvm [--dry-run] [--rebalance] [--mark-only] [--backtest]`.

A standalone, slow portfolio engine (not a signal scanner): it never pushes to the phone, writes
none of the 30-day test ledgers, and runs weekly (clock.yml, Sunday 18:00 UTC, outside market
hours) plus a price-only mark each weekday after the scorecard (scorecard.yml, --mark-only).

Universe: config/qvm_universe.yaml (scanner/quant/universe.py: the S&P 500 + FTSE 100, ~600
large/mid caps across all eleven GICS sectors, each with its sector). The consumer-only
config/universe.yaml stays the commerce scanner's and the other engines' universe.
Data: one batched yfinance daily
download of ~3 years (UK in GBP, scorecard.fetch_bars), plus each stock's yfinance info and
recent earnings dates (marketdata, shared Yahoo rate limiter).

Five scored pillars, each a 0-100 percentile across the stocks that have the number:
  1) Cash quality (20%)  CROCI = free cash flow / invested capital (total debt + book equity -
                         cash); operating cash flow / enterprise value when the balance-sheet
                         fields are partial. Hard gate: >= 75th percentile (top 25%).
  2) Valuation (20%)     mean of the forward-P/E and trailing-P/E percentiles (lower P/E =
                         higher score; P/E <= 0 has no score). Hard gate: 0 < forward P/E <= 28,
                         so the cheapest stock of an expensive sector is still rejected.
  3) Growth (15%)        50 points for a positive latest earnings surprise (reported EPS >
                         estimate) + 50 for forward earnings expansion (forward P/E < trailing
                         P/E, or forward EPS > trailing EPS): 0 / 50 / 100.
  4) Downside risk (15%) 3-year daily Sortino ratio = mean daily return / downside deviation x
                         sqrt(252), target return 0 (no risk-free rate is fetched); needs >= 2
                         years of returns.
  5) Momentum (30%)      12-1 month return (close 21 sessions ago / close 252 sessions ago - 1).
                         Hard gate: last close > its 200-day simple average.
  Stability gate (Task S, hard): 3-year Sortino >= 0.50 AND trailing 1-year max drawdown no worse
                         than -35% (keeps out hyper-volatile momentum flyers such as TSLA / DDOG
                         going into 2022). All prices are Adj Close: every return is a total return.
qvm_score = 0.20 croci + 0.20 valuation + 0.15 growth + 0.15 sortino + 0.30 momentum (a pillar
with no data counts 0).

Check 6, portfolio assembly: the stocks passing every hard gate, best qvm_score first, are
added greedily while their Pearson correlation of daily returns (last 252 common sessions, >= 60
needed) with EVERY holding already picked is < 0.55; if that leaves fewer than 25, a second pass
admits < 0.65. Sector cap: no GICS sector may hold more than 4 of the 25 (16%), in both passes,
so one sector's sell-off cannot sink the book (the 2022 consumer-only portfolio held CROX, ETSY,
FOXF and BBWI together). 25 equal weights of 4.0% (£2,000 each on a £50,000 account); fewer qualifiers
leave the rest in cash.

Rebalance: on the first run, every 91 days (quarterly), or with --rebalance. Between rebalances
the weekly run re-scores and flags each holding: TRIM when its weight has drifted to >= 8.0% (2x
target), REPLACE when it falls out of the top half of qvm_score or closes below its 200-day
average. A rebalance rebuilds the portfolio from scratch; a stock kept keeps its selection date
and price. data/qvm_portfolio.json holds the current portfolio; data/qvm_ledger.csv one row per
holding per rebalance (ADD / KEEP / DROP). The 22:45 UTC digest carries one QVM line only on the
first digest after a rebalance (digest_line).
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

log = logging.getLogger(__name__)

WEIGHTS = {"croci": 0.20, "valuation": 0.20, "growth": 0.15, "sortino": 0.15, "momentum": 0.30}
CROCI_MIN_PCT = 75.0
FPE_MAX = 28.0
SMA_DAYS = 200
MOM_LONG, MOM_SKIP = 252, 21          # 12-1 month momentum, in sessions
SORTINO_DAYS, SORTINO_MIN_OBS = 756, 504
SORTINO_MIN = 0.50                    # hard stability gate (Task S): 3-year Sortino >= 0.50 ...
MAX_DD_1Y_MIN_PCT = -35.0             # ... and the trailing 1-year max drawdown no worse than -35%
DD_DAYS = 252
CORR_DAYS, CORR_MIN_OBS = 252, 60
CORR_MAX, CORR_RELAX = 0.55, 0.65
MAX_PER_SECTOR = 4                    # of 25 holdings: 16% per GICS sector at most
HOLDINGS = 25
TARGET_WEIGHT_PCT = 4.0
ACCOUNT_GBP = 50_000.0
TRIM_WEIGHT_PCT = 8.0                 # 2x target
REPLACE_BELOW_PCT = 50.0              # out of the top half of qvm_score
REBALANCE_DAYS = 91
HISTORY_DAYS = 3 * 366 + 40
PORTFOLIO = "qvm_portfolio.json"
LEDGER = "qvm_ledger.csv"
LEDGER_FIELDS = ["date", "run_utc", "ticker", "action", "qvm_score", "croci_pct", "croci_rank_pct", "forward_pe",
                 "trailing_pe", "growth", "sortino_3y", "momentum_12_1_pct", "max_corr", "weight_pct", "target_gbp",
                 "price", "entry_date", "entry_price", "return_pct", "sector"]


# ---------------------------------------------------------------- pure numbers

def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def percentiles(values: dict, higher_better: bool = True) -> dict:
    """Pure: {key: 0-100 percentile} over the keys with a number (ties share their average rank;
    a lone value scores 100); keys without a number map to None."""
    have = sorted(((v if higher_better else -v), k) for k, v in values.items() if v is not None)
    out = {k: None for k in values}
    n, i = len(have), 0
    while i < n:
        j = i
        while j + 1 < n and have[j + 1][0] == have[i][0]:
            j += 1
        rank = (i + j) / 2
        for _, k in have[i:j + 1]:
            out[k] = 100.0 if n == 1 else round(100 * rank / (n - 1), 2)
        i = j + 1
    return out


def closes_of(bars: list[tuple]) -> list[tuple[date, float]]:
    """[(date, close)] from scorecard.fetch_bars rows (date, open, high, low, close), close > 0."""
    return [(b[0], b[4]) for b in bars if b and b[4] and b[4] > 0]


def sma(closes: list[tuple[date, float]], n: int = SMA_DAYS) -> Optional[float]:
    xs = [c for _, c in closes]
    return sum(xs[-n:]) / n if len(xs) >= n else None


def momentum_12_1(closes: list[tuple[date, float]]) -> Optional[float]:
    """Pure: % return from 252 sessions ago to 21 sessions ago (the latest month skipped)."""
    xs = [c for _, c in closes]
    if len(xs) < MOM_LONG + 1:
        return None
    return round((xs[-1 - MOM_SKIP] / xs[-1 - MOM_LONG] - 1) * 100, 2)


def daily_returns(closes: list[tuple[date, float]]) -> list[tuple[date, float]]:
    return [(closes[i][0], closes[i][1] / closes[i - 1][1] - 1) for i in range(1, len(closes)) if closes[i - 1][1] > 0]


def sortino(closes: list[tuple[date, float]], days: int = SORTINO_DAYS, min_obs: int = SORTINO_MIN_OBS) -> Optional[float]:
    """Pure: annualised Sortino ratio of the last `days` daily returns, target 0."""
    rs = [r for _, r in daily_returns(closes[-(days + 1):])]
    if len(rs) < min_obs:
        return None
    down = math.sqrt(sum(min(r, 0.0) ** 2 for r in rs) / len(rs))
    if down == 0:
        return None
    return round(sum(rs) / len(rs) / down * math.sqrt(252), 3)


def max_drawdown_pct(closes: list[tuple[date, float]], days: int = DD_DAYS) -> Optional[float]:
    """Pure: the worst peak-to-trough fall (%) over the last `days` closes (None under 60 closes)."""
    xs = [x[1] for x in closes[-days:] if x[1]]
    if len(xs) < 60:
        return None
    peak, mdd = xs[0], 0.0
    for v in xs:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return round(mdd * 100, 2)


def stability_fails(sortino_3y: Optional[float], mdd_1y: Optional[float]) -> list[str]:
    """Pure: the hard downside-stability gate (Task S): 3Y Sortino >= 0.50 and 1Y max drawdown >= -35%."""
    out = []
    if sortino_3y is None or sortino_3y < SORTINO_MIN:
        out.append(f"3Y Sortino < {SORTINO_MIN:.2f}" if sortino_3y is not None else "no 3Y Sortino (under 2 years of history)")
    if mdd_1y is None or mdd_1y < MAX_DD_1Y_MIN_PCT:
        out.append(f"1Y max drawdown worse than {MAX_DD_1Y_MIN_PCT:g}%" if mdd_1y is not None else "no 1Y drawdown history")
    return out


def total_return_pct(closes: list[tuple[date, float]], since: Optional[str]) -> Optional[float]:
    """Pure: % change from the adjusted close on/before `since` to the last adjusted close: a total
    return with dividends reinvested (the series is dividend- and split-adjusted, Adj Close)."""
    if not closes or not since:
        return None
    try:
        d0 = date.fromisoformat(str(since)[:10])
    except ValueError:
        return None
    base = None
    for d, c in closes:
        if d > d0:
            break
        base = c
    if base is None:
        base = closes[0][1] if closes[0][0] - d0 <= timedelta(days=7) else None
    return round((closes[-1][1] / base - 1) * 100, 2) if base else None


def correlation(a: list[tuple[date, float]], b: list[tuple[date, float]], days: int = CORR_DAYS,
                min_obs: int = CORR_MIN_OBS) -> Optional[float]:
    """Pure: Pearson correlation of two daily-return series over their last `days` common dates."""
    db = dict(b)
    common = [(r, db[d]) for d, r in a if d in db][-days:]
    if len(common) < min_obs:
        return None
    xs, ys = [x for x, _ in common], [y for _, y in common]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if not sx or not sy:
        return None
    return round(sum((x - mx) * (y - my) for x, y in common) / (sx * sy), 4)


def croci(info: dict) -> tuple[Optional[float], Optional[str]]:
    """Pure: (cash return on capital invested as a fraction, method) from yfinance info."""
    fcf, debt, cash = _num(info.get("freeCashflow")), _num(info.get("totalDebt")), _num(info.get("totalCash"))
    book, shares = _num(info.get("bookValue")), _num(info.get("sharesOutstanding"))
    if fcf is not None and None not in (debt, cash, book, shares):
        ic = debt + book * shares - cash
        if ic > 0:
            return round(fcf / ic, 4), "FCF / invested capital"
    ocf, ev = _num(info.get("operatingCashflow")), _num(info.get("enterpriseValue"))
    if ocf is not None and ev and ev > 0:
        return round(ocf / ev, 4), "OCF / EV"
    return None, None


def growth(info: dict, surprise: Optional[bool]) -> int:
    """Pure: 50 for a positive latest earnings surprise + 50 for forward earnings expansion."""
    fpe, tpe = _num(info.get("forwardPE")), _num(info.get("trailingPE"))
    feps, teps = _num(info.get("forwardEps")), _num(info.get("trailingEps"))
    expanding = bool((fpe and tpe and 0 < fpe < tpe) or (feps is not None and teps is not None and feps > teps))
    return 50 * bool(surprise) + 50 * expanding


def qvm_score(p: dict) -> float:
    """Pure: the weighted score from pillar percentiles (a missing pillar counts 0)."""
    return round(sum(w * (p.get(k) or 0.0) for k, w in WEIGHTS.items()), 2)


def score_universe(data: dict) -> list[dict]:
    """Pure: data = {ticker: {"closes": [(date, close)], "info": {...}, "surprise": bool | None}}
    -> one row per ticker, best qvm_score first, with its hard-gate failures."""
    raw = {}
    for t, d in data.items():
        c, info = d.get("closes") or [], d.get("info") or {}
        cr, how = croci(info)
        fpe, tpe = _num(info.get("forwardPE")), _num(info.get("trailingPE"))
        avg = sma(c)
        raw[t] = {"ticker": t, "croci": cr, "croci_method": how, "forward_pe": fpe, "trailing_pe": tpe,
                  "growth": growth(info, d.get("surprise")), "surprise": d.get("surprise"),
                  "sortino_3y": sortino(c), "max_dd_1y_pct": max_drawdown_pct(c), "momentum_12_1_pct": momentum_12_1(c),
                  "close": c[-1][1] if c else None, "close_date": c[-1][0].isoformat() if c else None,
                  "sma200": round(avg, 4) if avg else None}
    pc = percentiles({t: r["croci"] for t, r in raw.items()})
    pf = percentiles({t: (r["forward_pe"] if r["forward_pe"] and r["forward_pe"] > 0 else None) for t, r in raw.items()}, False)
    pt = percentiles({t: (r["trailing_pe"] if r["trailing_pe"] and r["trailing_pe"] > 0 else None) for t, r in raw.items()}, False)
    ps = percentiles({t: r["sortino_3y"] for t, r in raw.items()})
    pm = percentiles({t: r["momentum_12_1_pct"] for t, r in raw.items()})
    rows = []
    for t, r in raw.items():
        vals = [v for v in (pf[t], pt[t]) if v is not None]
        p = {"croci": pc[t], "valuation": round(sum(vals) / len(vals), 2) if vals else None,
             "growth": float(r["growth"]), "sortino": ps[t], "momentum": pm[t]}
        fails = []
        if p["croci"] is None or p["croci"] < CROCI_MIN_PCT:
            fails.append("CROCI below the top 25%" if p["croci"] is not None else "no CROCI data")
        if not (r["forward_pe"] and 0 < r["forward_pe"] <= FPE_MAX):
            fails.append(f"forward P/E not in (0, {FPE_MAX:g}]")
        if not (r["close"] and r["sma200"] and r["close"] > r["sma200"]):
            fails.append("not above its 200-day average" if r["sma200"] else "under 200 sessions of history")
        fails += stability_fails(r["sortino_3y"], r["max_dd_1y_pct"])
        rows.append({**r, **{f"{k}_pct": v for k, v in p.items()}, "croci_rank_pct": p["croci"],
                     "qvm_score": qvm_score(p), "gates_failed": fails, "qualified": not fails})
    rank = percentiles({r["ticker"]: r["qvm_score"] for r in rows})
    for r in rows:
        r["qvm_rank_pct"] = rank[r["ticker"]]
    return sorted(rows, key=lambda r: (-r["qvm_score"], r["ticker"]))


def build_portfolio(candidates: list[dict], corr_fn: Callable[[str, str], Optional[float]], n: int = HOLDINGS,
                    limits: tuple = (CORR_MAX, CORR_RELAX), sector_fn: Optional[Callable[[str], Optional[str]]] = None,
                    max_per_sector: int = MAX_PER_SECTOR) -> tuple[list[dict], list[dict], float]:
    """Pure over corr_fn: greedy, best score first; a candidate joins only if its sector (its
    `sector` key, else sector_fn(ticker); none = uncapped) holds fewer than max_per_sector picks
    and its correlation with every holding already picked is below the limit (unknown correlation
    = not admitted). Returns (holdings, rejected, limit used for the last admission)."""
    sec = lambda c: c.get("sector") or (sector_fn(c["ticker"]) if sector_fn else None)
    picked, used = [], limits[0]
    rejected: dict = {}
    for lim in limits:
        if len(picked) >= n:
            break
        for c in candidates:
            if len(picked) >= n:
                break
            if any(p["ticker"] == c["ticker"] for p in picked):
                continue
            s = sec(c)
            if s and sum(sec(p) == s for p in picked) >= max_per_sector:
                rejected[c["ticker"]] = {"ticker": c["ticker"], "qvm_score": c["qvm_score"], "with": None, "corr": None,
                                         "sector": s, "reason": f"sector cap: {max_per_sector} {s} already held"}
                continue
            worst, why = None, None
            for p in picked:
                rho = corr_fn(c["ticker"], p["ticker"])
                if rho is None or rho >= lim:
                    worst, why = rho, p["ticker"]
                    break
                worst = rho if worst is None else max(worst, rho)
            if why is None:
                picked.append({**c, "admitted_at": lim, **({"sector": s} if s else {})})
                rejected.pop(c["ticker"], None)
                used = lim
            else:
                rejected[c["ticker"]] = {"ticker": c["ticker"], "qvm_score": c["qvm_score"], "with": why, "corr": worst,
                                         "reason": (f"correlation {worst:.2f} with {why} (limit {lim:.2f})" if worst is not None
                                                    else f"correlation with {why} unknown")}
    for p in picked:  # final: the highest correlation with any other holding
        others = [corr_fn(p["ticker"], q["ticker"]) for q in picked if q is not p]
        known = [x for x in others if x is not None]
        p["max_corr"] = round(max(known), 4) if known else None
    return picked, list(rejected.values()), used


def weights_now(holdings: list[dict], target: float = TARGET_WEIGHT_PCT) -> dict:
    """Pure: current % weights after price moves (equal targets, cash left unchanged)."""
    vals = {h["ticker"]: target * (h["last_price"] / h["entry_price"]) if h.get("entry_price") and h.get("last_price")
            else target for h in holdings}
    cash = max(0.0, 100.0 - target * len(holdings))
    tot = sum(vals.values()) + cash
    return {t: round(100 * v / tot, 2) for t, v in vals.items()} if tot else {}


def review(holdings: list[dict], scored: dict) -> list[dict]:
    """Pure: TRIM / REPLACE flags for the current holdings against this week's scores."""
    w = weights_now(holdings)
    out = []
    for h in holdings:
        s, flags = scored.get(h["ticker"]), []
        if w.get(h["ticker"], 0) >= TRIM_WEIGHT_PCT:
            flags.append(f"TRIM: weight {w[h['ticker']]:.1f}% >= {TRIM_WEIGHT_PCT:g}%")
        if s is None:
            flags.append("REPLACE: no data this week")
        else:
            if (s.get("qvm_rank_pct") or 0) < REPLACE_BELOW_PCT:
                flags.append(f"REPLACE: qvm_score fell out of the top half ({s['qvm_rank_pct']:.0f}th pct)")
            if not (s.get("close") and s.get("sma200") and s["close"] > s["sma200"]):
                flags.append("REPLACE: closed below its 200-day average")
        out.append({**h, "weight_now_pct": w.get(h["ticker"]), "flags": flags})
    return out


def due(doc: Optional[dict], today: date, force: bool = False) -> bool:
    if force or not doc or not doc.get("holdings") or not doc.get("rebalanced_utc"):
        return True
    return (today - date.fromisoformat(doc["rebalanced_utc"][:10])).days >= REBALANCE_DAYS


def digest_line(doc: Optional[dict], now: datetime) -> Optional[str]:
    """Pure: one line for the 22:45 UTC digest, only on the first weekday digest after a rebalance."""
    if not doc or not doc.get("rebalanced_utc"):
        return None
    prev = now.astimezone(timezone.utc).replace(hour=22, minute=45, second=0, microsecond=0) - timedelta(days=1)
    while prev.weekday() > 4:
        prev -= timedelta(days=1)
    reb = datetime.fromisoformat(doc["rebalanced_utc"]).astimezone(timezone.utc)
    if not (prev < reb <= now):
        return None
    ch = doc.get("changes") or {}
    return (f"QVM core portfolio rebalanced {reb:%Y-%m-%d}: {len(doc['holdings'])} holdings at "
            f"{doc['target_weight_pct']:g}% | added {', '.join(ch.get('added') or []) or 'none'} | "
            f"dropped {', '.join(ch.get('dropped') or []) or 'none'}")


# ---------------------------------------------------------------- data

def _surprise(sym: str) -> Optional[bool]:
    from .. import marketdata
    df = marketdata.earnings_dates(sym, 8)
    if df is None or df.empty:
        return None
    for _, row in df.iterrows():
        rep, est = _num(row.get("Reported EPS")), _num(row.get("EPS Estimate"))
        if rep is not None and est is not None:
            return rep > est
    return None


def _info(sym: str) -> dict:
    from .. import marketdata
    return marketdata.info(sym)


def _bars(tickers: list[str], start: date) -> dict:
    """Dividend- and split-adjusted bars (Adj Close): every QVM return is a total return."""
    from .. import scorecard
    return scorecard.fetch_bars(tickers, start, adjusted=True)


def load(data_dir=None) -> Optional[dict]:
    p = Path(data_dir or DATA_DIR) / PORTFOLIO
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def adopted_holdings(data_dir=None) -> int:
    """25, or 15 when the walk-forward refinement adopted the top-15 configuration out of sample."""
    p = Path(data_dir or DATA_DIR) / BACKTEST
    try:
        return 15 if json.loads(p.read_text(encoding="utf-8")).get("adopted") == "top15" else HOLDINGS
    except (OSError, ValueError):
        return HOLDINGS


def _holding(r: dict, prev: Optional[dict], today: date) -> dict:
    entry_date = prev["entry_date"] if prev else (r["close_date"] or today.isoformat())
    entry_price = prev["entry_price"] if prev else r["close"]
    return {"ticker": r["ticker"], "sector": r.get("sector"), "qvm_score": r["qvm_score"], "qvm_rank_pct": r["qvm_rank_pct"],
            "croci_pct": round(r["croci"] * 100, 2) if r["croci"] is not None else None,
            "croci_method": r["croci_method"], "croci_rank_pct": r["croci_rank_pct"], "forward_pe": r["forward_pe"],
            "trailing_pe": r["trailing_pe"], "growth": r["growth"], "sortino_3y": r["sortino_3y"], "max_dd_1y_pct": r.get("max_dd_1y_pct"),
            "momentum_12_1_pct": r["momentum_12_1_pct"], "max_corr": r.get("max_corr"),
            "target_weight_pct": TARGET_WEIGHT_PCT, "target_gbp": round(ACCOUNT_GBP * TARGET_WEIGHT_PCT / 100, 2),
            "entry_date": entry_date, "entry_price": entry_price, "last_price": r["close"], "last_date": r["close_date"],
            "return_pct": total_return_pct(r.get("closes") or [], entry_date) if r.get("closes")
            else (round((r["close"] / entry_price - 1) * 100, 2) if entry_price and r["close"] else None),
            "return_basis": "total return (dividends included)"}


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, universe: Optional[list[str]] = None,
        bars_fn: Callable = _bars, info_fn: Callable = _info, surprise_fn: Callable = _surprise,
        force_rebalance: bool = False, workers: int = 8, sectors: Optional[dict] = None) -> dict:
    """Score the universe, rebalance if due, flag drift, and write the two files (not on a dry run)."""
    from .. import csvlog
    from ..state import atomic_write_text
    from . import universe as qu
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today, run_utc = now.date(), now.isoformat(timespec="minutes")
    d = Path(data_dir or DATA_DIR)
    if sectors is None:
        sectors = qu.sectors() if universe is None else {}
    tickers = universe if universe is not None else qu.tickers()
    prev = load(d)
    bars = bars_fn(tickers, today - timedelta(days=HISTORY_DAYS))
    closes = {t: closes_of(b) for t, b in bars.items()}
    closes = {t: c for t, c in closes.items() if len(c) >= 60}

    def fund(t):
        try:
            info = info_fn(t) or {}
        except Exception as exc:
            log.info("info for %s failed: %s", t, type(exc).__name__)
            info = {}
        try:
            sup = surprise_fn(t)
        except Exception as exc:
            log.info("earnings dates for %s failed: %s", t, type(exc).__name__)
            sup = None
        return t, info, sup

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        funds = list(ex.map(fund, sorted(closes)))
    data = {t: {"closes": closes[t], "info": info, "surprise": sup} for t, info, sup in funds}
    rows = score_universe(data)
    for r in rows:
        r["sector"] = sectors.get(r["ticker"])
    by = {r["ticker"]: r for r in rows}
    rets = {t: daily_returns(c) for t, c in closes.items()}
    memo: dict = {}

    def corr_fn(a, b):
        k = tuple(sorted((a, b)))
        if k not in memo:
            memo[k] = correlation(rets.get(a, []), rets.get(b, []))
        return memo[k]

    qualified = [r for r in rows if r["qualified"]]
    rebalance = due(prev, today, force_rebalance)
    old = {h["ticker"]: h for h in (prev or {}).get("holdings") or []}
    ledger_rows, changes = [], None
    if rebalance:
        picked, rejected, used = build_portfolio(qualified, corr_fn, adopted_holdings(data_dir))
        holdings = [_holding({**r, "closes": closes.get(r["ticker"])}, old.get(r["ticker"]), today) for r in picked]
        holdings = review(holdings, by)
        new = {h["ticker"] for h in holdings}
        changes = {"added": sorted(new - set(old)), "kept": sorted(new & set(old)), "dropped": sorted(set(old) - new)}
        for h in holdings:
            ledger_rows.append({"date": today.isoformat(), "run_utc": run_utc, "action": "KEEP" if h["ticker"] in old else "ADD",
                                "price": h["last_price"], "weight_pct": TARGET_WEIGHT_PCT, **h})
        for t in changes["dropped"]:
            o, s = old[t], by.get(t) or {}
            price = s.get("close") or o.get("last_price")
            ledger_rows.append({"date": today.isoformat(), "run_utc": run_utc, "ticker": t, "action": "DROP",
                                "qvm_score": s.get("qvm_score"), "price": price, "weight_pct": 0.0,
                                "entry_date": o.get("entry_date"), "entry_price": o.get("entry_price"),
                                "return_pct": round((price / o["entry_price"] - 1) * 100, 2)
                                if price and o.get("entry_price") else None})
        rebalanced_utc, corr_limit = run_utc, used
    else:
        holdings = []
        for t, h in old.items():
            s = by.get(t)
            if s:
                h = {**h, **{k: v for k, v in _holding({**s, "closes": closes.get(s["ticker"])}, h, today).items()
                             if k not in ("entry_date", "entry_price")}}
                h["max_corr"] = old[t].get("max_corr")
            holdings.append(h)
        holdings = review(holdings, by)
        rejected = (prev or {}).get("rejected_corr") or []
        rebalanced_utc, corr_limit = prev["rebalanced_utc"], prev.get("corr_limit_used")
        changes = prev.get("changes")
    doc = {"as_of": today.isoformat(), "run_utc": run_utc, "rebalanced_utc": rebalanced_utc,
           "rebalanced_this_run": rebalance,
           "next_rebalance": (date.fromisoformat(rebalanced_utc[:10]) + timedelta(days=REBALANCE_DAYS)).isoformat(),
           "account_gbp": ACCOUNT_GBP, "target_weight_pct": TARGET_WEIGHT_PCT,
           "position_gbp": round(ACCOUNT_GBP * TARGET_WEIGHT_PCT / 100, 2), "target_holdings": HOLDINGS,
           "cash_pct": round(100 - TARGET_WEIGHT_PCT * len(holdings), 2), "weights": WEIGHTS,
           "universe": len(tickers), "priced": len(closes), "qualified": len(qualified), "corr_limit_used": corr_limit,
           "universe_file": "config/qvm_universe.yaml" if universe is None else None, "max_per_sector": MAX_PER_SECTOR,
           "sector_counts": {s: sum((h.get("sector") or "Unknown") == s for h in holdings)
                             for s in sorted({h.get("sector") or "Unknown" for h in holdings})},
           "changes": changes, "holdings": holdings,
           "flags": {"trim": [h["ticker"] for h in holdings if any(f.startswith("TRIM") for f in h["flags"])],
                     "replace": [h["ticker"] for h in holdings if any(f.startswith("REPLACE") for f in h["flags"])]},
           "rejected_corr": rejected[:15],
           "next_best": [{"ticker": r["ticker"], "qvm_score": r["qvm_score"], "gates_failed": r["gates_failed"]}
                         for r in rows if r["ticker"] not in {h["ticker"] for h in holdings}][:10]}
    written = []
    if not dry_run:
        atomic_write_text(d / PORTFOLIO, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
        written.append(PORTFOLIO)
        if ledger_rows:
            lp = d / LEDGER
            old_text = lp.read_text(encoding="utf-8") if lp.exists() else ""
            atomic_write_text(lp, csvlog.append_text(old_text, ledger_rows, LEDGER_FIELDS))
            written.append(LEDGER)
    return {"doc": doc, "rows": rows, "written": written}


def mark(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Callable = _bars) -> dict:
    """Latest close, return since selection and current weight of each holding (no re-scoring)."""
    from ..state import atomic_write_text
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    doc = load(d)
    if not doc or not doc.get("holdings"):
        return {"doc": doc, "written": []}
    first = min((str(h.get("entry_date") or now.date().isoformat())[:10] for h in doc["holdings"]))
    bars = bars_fn([h["ticker"] for h in doc["holdings"]], min(date.fromisoformat(first), now.date()) - timedelta(days=10))
    hs = []
    for h in doc["holdings"]:
        c = closes_of(bars.get(h["ticker"]) or [])
        if c:   # Adj Close from the entry date: the return includes reinvested dividends
            h = {**h, "last_price": c[-1][1], "last_date": c[-1][0].isoformat(),
                 "return_pct": total_return_pct(c, h.get("entry_date")), "return_basis": "total return (dividends included)"}
        hs.append(h)
    w = weights_now(hs)
    doc = {**doc, "marked_utc": now.isoformat(timespec="minutes"),
           "holdings": [{**h, "weight_now_pct": w.get(h["ticker"])} for h in hs]}
    if not dry_run:
        atomic_write_text(d / PORTFOLIO, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
    return {"doc": doc, "written": [] if dry_run else [PORTFOLIO]}


def report(out: dict) -> str:
    doc = out["doc"] or {}
    hs = doc.get("holdings") or []
    lines = [f"QVM {doc.get('run_utc')}: universe {doc.get('universe')} | priced {doc.get('priced')} | "
             f"qualified {doc.get('qualified')} | holdings {len(hs)}/{doc.get('target_holdings')} at "
             f"{doc.get('target_weight_pct')}% | corr limit {doc.get('corr_limit_used')} | "
             f"rebalanced {'this run' if doc.get('rebalanced_this_run') else doc.get('rebalanced_utc')}"]
    for h in hs:
        lines.append(f"  {h['ticker']:8} QVM {h['qvm_score']:6.1f} CROCI {h.get('croci_pct')}% fwdPE {h.get('forward_pe')} "
                     f"Sortino {h.get('sortino_3y')} 12-1m {h.get('momentum_12_1_pct')}% max corr {h.get('max_corr')} "
                     f"ret {h.get('return_pct')}% {' '.join(h.get('flags') or [])}")
    for r in doc.get("rejected_corr") or []:
        lines.append(f"  rejected {r['ticker']}: {r['reason']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 2021-2026 walk-forward backtest (--backtest)
# Annual rebalance on the first session of each year from 2021. At each rebalance date D only data
# dated strictly before D is used (prices for momentum / Sortino / 200-day gate / correlation;
# annual statements only once published, taken as fiscal year end + 90 days), the portfolio is
# bought at D's close and held to the next rebalance. Point-in-time limits, stated in the output:
#   - Yahoo keeps no history of analyst forward P/E or earnings estimates, so the backtest values
#     on trailing P/E (price x ordinary shares / net income) with the same 0 < P/E <= 28 gate, and
#     scores growth as 50 (net income up on the prior year) + 50 (free cash flow up);
#   - Yahoo's annual statements reach back about four fiscal years, so a fundamental gate is
#     applied in a year only when >= 50% of the priced universe has that number then; years
#     without it run on the price gates alone (each year's `gates` says which);
#   - the universe is today's list (survivorship bias: names delisted since 2021 are missing).
# Costs: the scorecard's round-trip friction (0.15% US / 0.60% UK) on every stock bought at a
# rebalance. Benchmark: every priced universe stock, equal weight, rebalanced on the same dates.
BT_START_YEAR = 2021
PUBLISH_LAG_DAYS = 90
GATE_COVERAGE = 0.5
BACKTEST = "qvm_backtest.json"


def funds_at(rows: list[dict], d: date) -> tuple[Optional[dict], Optional[dict]]:
    """Pure: (latest, prior) annual statement rows published (fiscal year end + 90 days) before d."""
    pub = sorted((r for r in rows if r["fy_end"] + timedelta(days=PUBLISH_LAG_DAYS) < d), key=lambda r: r["fy_end"])
    return (pub[-1] if pub else None), (pub[-2] if len(pub) > 1 else None)


def pit_metrics(rows: list[dict], d: date, price: Optional[float], fx: float = 1.0) -> dict:
    """Pure: point-in-time CROCI, trailing P/E and growth at d (fx converts statement money to the
    price's currency)."""
    cur, prev = funds_at(rows, d)
    out = {"croci": None, "pe": None, "growth": 0}
    if not cur:
        return out
    fcf, debt, eq, cash = (_num(cur.get(k)) for k in ("fcf", "debt", "equity", "cash"))
    if fcf is not None and None not in (debt, eq, cash) and debt + eq - cash > 0:
        out["croci"] = round(fcf / (debt + eq - cash), 4)
    ni, sh = _num(cur.get("net_income")), _num(cur.get("shares"))
    if price and ni and sh and ni > 0:
        out["pe"] = round(price * sh / (ni * fx), 2)
    if prev:
        up = lambda k: _num(cur.get(k)) is not None and _num(prev.get(k)) is not None and cur[k] > prev[k]
        out["growth"] = 50 * up("net_income") + 50 * up("fcf")
    return out


def select_at(d: date, closes: dict, funds: dict, fx: Optional[dict] = None, n: int = HOLDINGS,
              sectors: Optional[dict] = None) -> dict:
    """Pure: the portfolio a rebalance on d would have picked, from data dated before d only."""
    fx = fx or {}
    past = {t: [x for x in c if x[0] < d] for t, c in closes.items()}
    past = {t: c for t, c in past.items() if len(c) >= MOM_LONG + 1}
    m = {t: pit_metrics(funds.get(t) or [], d, c[-1][1], fx.get(t, 1.0)) for t, c in past.items()}
    raw = {t: {"croci": m[t]["croci"], "pe": m[t]["pe"] if m[t]["pe"] and m[t]["pe"] > 0 else None,
               "growth": m[t]["growth"], "sortino": sortino(c), "mdd": max_drawdown_pct(c), "mom": momentum_12_1(c),
               "close": c[-1][1], "sma": sma(c)}
           for t, c in past.items()}
    pc, pv = percentiles({t: r["croci"] for t, r in raw.items()}), percentiles({t: r["pe"] for t, r in raw.items()}, False)
    ps, pm = percentiles({t: r["sortino"] for t, r in raw.items()}), percentiles({t: r["mom"] for t, r in raw.items()})
    cover = lambda k: sum(r[k] is not None for r in raw.values()) / len(raw) if raw else 0.0
    gates = {"croci_top25": cover("croci") >= GATE_COVERAGE, "pe_le_28": cover("pe") >= GATE_COVERAGE, "above_200d": True,
             "sortino_ge_0_5_and_dd_1y_ge_minus_35": True}
    rows = []
    for t, r in raw.items():
        ok = bool(r["sma"] and r["close"] > r["sma"]) and not stability_fails(r["sortino"], r["mdd"])
        if gates["croci_top25"]:
            ok = ok and pc[t] is not None and pc[t] >= CROCI_MIN_PCT
        if gates["pe_le_28"]:
            ok = ok and r["pe"] is not None and r["pe"] <= FPE_MAX
        p = {"croci": pc[t], "valuation": pv[t], "growth": float(r["growth"]), "sortino": ps[t], "momentum": pm[t]}
        rows.append({"ticker": t, "qvm_score": qvm_score(p), "qualified": ok})
    rows.sort(key=lambda r: (-r["qvm_score"], r["ticker"]))
    rets = {t: daily_returns(c[-(CORR_DAYS + 1):]) for t, c in past.items()}
    sectors = sectors or {}
    picked, _, used = build_portfolio([r for r in rows if r["qualified"]],
                                      lambda a, b: correlation(rets[a], rets[b]), n, sector_fn=sectors.get)
    by_sector: dict = {}
    for p in picked:
        by_sector[sectors.get(p["ticker"]) or "Unknown"] = by_sector.get(sectors.get(p["ticker"]) or "Unknown", 0) + 1
    return {"date": d.isoformat(), "universe": sorted(past), "picked": [p["ticker"] for p in picked], "sectors": by_sector,
            "qualified": sum(r["qualified"] for r in rows), "corr_limit": used, "gates": gates,
            "coverage": {"croci": round(cover("croci"), 2), "pe": round(cover("pe"), 2)}}


def _price_on(c: list[tuple[date, float]], d: date) -> Optional[float]:
    best = None
    for x in c:
        if x[0] > d:
            break
        best = x[1]
    return best


def _metrics(curve: list[tuple[date, float]]) -> dict:
    if len(curve) < 2:
        return {"cagr_pct": None, "max_drawdown_pct": None, "sortino": None, "total_return_pct": None}
    days = (curve[-1][0] - curve[0][0]).days or 1
    tot = curve[-1][1] / curve[0][1]
    peak, mdd = curve[0][1], 0.0
    for _, v in curve:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return {"cagr_pct": round((tot ** (365.25 / days) - 1) * 100, 2), "max_drawdown_pct": round(mdd * 100, 2),
            "sortino": sortino(curve, days=len(curve), min_obs=20), "total_return_pct": round((tot - 1) * 100, 2)}


def _aligned(c: list[tuple[date, float]], cal: list[date]) -> list[Optional[float]]:
    """Closes forward-filled onto the calendar (None before the first print)."""
    out, j, last = [], 0, None
    for d in cal:
        while j < len(c) and c[j][0] <= d:
            last = c[j][1]
            j += 1
        out.append(last)
    return out


def backtest(closes: dict, funds: dict, end: date, fx: Optional[dict] = None, start_year: int = BT_START_YEAR,
             friction: Optional[Callable[[str], float]] = None, sectors: Optional[dict] = None,
             rebalance: str = "annual", n: int = HOLDINGS) -> dict:
    """Pure: the walk-forward simulation over closes {t: [(date, close)]} (dividend- and split-adjusted,
    so every return is a total return) and funds {t: [{fy_end, fcf, debt, equity, cash, net_income, shares}]}.
    rebalance: "annual" (first session of each year) or "quarterly" (first session of Jan / Apr / Jul / Oct).
    n: holdings, 1/n of the portfolio each. Always fully invested in the picks between rebalances: no
    market-timing switch (Task S removed the SPY / ^FTSE 200-day guard, which cost ~6 pp CAGR here by
    selling after the 2022 falls and buying back into the Aug-Sep 2022 rally)."""
    if friction is None:
        from ..scorecard import friction as fr
        friction = fr
    closes = {t: sorted(c) for t, c in closes.items() if c}
    cal = sorted({x[0] for c in closes.values() for x in c if x[0] <= end})
    months = (1, 4, 7, 10) if rebalance == "quarterly" else (1,)
    rebal = []
    for y in range(start_year, end.year + 1):
        for mth in months:
            first = next((x for x in cal if x >= date(y, mth, 2 if mth == 1 else 1)), None)
            if first and first not in rebal and first < end and first.year == y and first.month == mth:
                rebal.append(first)
    if not rebal:
        return {"error": "no price history from the start year"}
    idx = {d: i for i, d in enumerate(cal)}
    px = {t: _aligned(c, cal) for t, c in closes.items()}
    w = 1.0 / n
    port, bench_curve, years = [(rebal[0], 100.0)], [(rebal[0], 100.0)], []
    held_prev: set = set()
    for k, d in enumerate(rebal):
        nxt = rebal[k + 1] if k + 1 < len(rebal) else cal[-1]
        sel = select_at(d, closes, funds, fx, n=n, sectors=sectors)
        i0 = idx[d]
        picks = [t for t in sel["picked"] if px[t][i0]]
        univ = [t for t in sel["universe"] if px[t][i0]]
        cost = sum(w * friction(t) / 100 for t in picks if t not in held_prev)
        v0p, v0b = port[-1][1] * (1 - cost), bench_curve[-1][1]
        free = v0p * (1 - w * len(picks))
        units = {t: v0p * w / px[t][i0] for t in picks}
        for i in range(i0 + 1, idx[nxt] + 1):
            port.append((cal[i], free + sum(u * (px[t][i] or px[t][i0]) for t, u in units.items())))
            bench_curve.append((cal[i], v0b * (sum((px[t][i] or px[t][i0]) / px[t][i0] for t in univ) / len(univ) if univ else 1.0)))
        years.append({**{k2: sel[k2] for k2 in ("date", "qualified", "corr_limit", "gates", "coverage", "sectors")},
                      "holdings": picks, "until": nxt.isoformat(), "universe": len(univ),
                      "return_pct": round((port[-1][1] / v0p - 1) * 100, 2) if v0p else None,
                      "benchmark_pct": round((bench_curve[-1][1] / v0b - 1) * 100, 2) if v0b else None,
                      "cost_pct": round(cost * 100, 3)})
        held_prev = set(picks)
    p, b = _metrics(port), _metrics(bench_curve)
    vs = round(p["cagr_pct"] - b["cagr_pct"], 2) if p["cagr_pct"] is not None and b["cagr_pct"] is not None else None
    return {"start": rebal[0].isoformat(), "end": port[-1][0].isoformat(), "rebalance": rebalance, "holdings_n": n,
            "regime_guard": False, "prices": "total return (Adj Close: dividends and splits adjusted)",
            "cagr_pct": p["cagr_pct"], "max_drawdown_pct": p["max_drawdown_pct"], "sortino": p["sortino"],
            "total_return_pct": p["total_return_pct"], "vs_equal_weight_pct": vs, "benchmark": b, "years": years,
            "periods": periods(port, bench_curve),
            "curve": [(d.isoformat(), round(v, 3)) for d, v in port[::5]],
            "benchmark_curve": [(d.isoformat(), round(v, 3)) for d, v in bench_curve[::5]],
            "_port": port, "_bench": bench_curve}


TRAIN_END = date(2023, 12, 31)          # select on 2021-2023, validate untouched on 2024-2026
OLD_CONSUMER_CAGR = 2.29                # the consumer-only run of Task O (2.29% CAGR / -56.82% max DD)
TARGET_CAGR, TARGET_MAX_DD = 12.0, -25.0


def periods(port: list, bench: list, split: date = TRAIN_END) -> dict:
    """Pure: metrics of the train (start..split) and out-of-sample (split..end) halves of a curve."""
    def cut(c, lo, hi):
        return [x for x in c if (lo is None or x[0] >= lo) and (hi is None or x[0] <= hi)]
    test_start = max((x[0] for x in port if x[0] <= split), default=None)
    out = {}
    for name, lo, hi in (("train_2021_2023", None, split), ("test_2024_2026", test_start, None)):
        out[name] = {"portfolio": _metrics(cut(port, lo, hi)), "benchmark": _metrics(cut(bench, lo, hi))}
    return out


def momentum_decay(res: dict, split: date = TRAIN_END) -> dict:
    """Pure diagnosis on the TRAIN years only: the portfolio's excess return over the benchmark in the
    first quarter after each annual rebalance vs the average of the later three quarters. A first
    quarter that beats the rest = the momentum signal fades within the year -> test quarterly rebalancing;
    otherwise the excess is spread thin across too many names -> test the top 15."""
    port, bench = res["_port"], res["_bench"]
    q1, rest = [], []
    for y in res["years"]:
        d0 = date.fromisoformat(y["date"])
        if d0 > split:
            continue
        seg = [i for i, x in enumerate(port) if d0 <= x[0] <= date.fromisoformat(y["until"])]
        if len(seg) < 8:
            continue
        cuts = [seg[0] + (seg[-1] - seg[0]) * q // 4 for q in range(5)]
        ex = [(port[cuts[q + 1]][1] / port[cuts[q]][1]) - (bench[cuts[q + 1]][1] / bench[cuts[q]][1]) for q in range(4)]
        q1.append(ex[0])
        rest.append(sum(ex[1:]) / 3)
    a = sum(q1) / len(q1) * 100 if q1 else None
    b = sum(rest) / len(rest) * 100 if rest else None
    decays = a is not None and b is not None and a > b
    return {"q1_excess_pct": None if a is None else round(a, 2), "q2_q4_excess_pct": None if b is None else round(b, 2),
            "years": len(q1), "momentum_decays": decays, "candidate": "quarterly" if decays else "top15"}


def refine(baseline: dict, run_fn: Callable[[str, int], dict]) -> dict:
    """The one-shot, anti-overfit refinement (Task P+Q step 5). Only when the baseline misses 12% CAGR or
    -25% max drawdown: diagnose on 2021-2023, test ONE structural change (quarterly rebalancing OR the
    top 15), and keep it only if it beat the baseline on 2021-2023 AND, on the untouched 2024-2026, beats
    both the old consumer run's 2.29% CAGR and the equal-weight multi-sector benchmark."""
    out = {"triggered": False, "adopted": "baseline", "rule": refine.__doc__.split("(Task P+Q step 5). ")[1].replace("\n", " ")}
    if (baseline["cagr_pct"] or 0) >= TARGET_CAGR and (baseline["max_drawdown_pct"] or -100) >= TARGET_MAX_DD:
        return out
    diag = momentum_decay(baseline)
    cand = run_fn("quarterly", HOLDINGS) if diag["candidate"] == "quarterly" else run_fn("annual", 15)
    tr = lambda r: r["periods"]["train_2021_2023"]["portfolio"]["cagr_pct"]
    te = lambda r: r["periods"]["test_2024_2026"]["portfolio"]["cagr_pct"]
    te_bench = baseline["periods"]["test_2024_2026"]["benchmark"]["cagr_pct"]
    checks = {"beat_baseline_in_train": tr(cand) is not None and tr(baseline) is not None and tr(cand) > tr(baseline),
              "beat_2_29_pct_out_of_sample": te(cand) is not None and te(cand) > OLD_CONSUMER_CAGR,
              "beat_equal_weight_out_of_sample": te(cand) is not None and te_bench is not None and te(cand) > te_bench}
    keep = all(checks.values())
    out.update({"triggered": True, "diagnosis": diag, "candidate": diag["candidate"], "checks": checks,
                "adopted": diag["candidate"] if keep else "baseline", "candidate_result": cand})
    return out


def _statements(sym: str) -> list[dict]:
    """Annual statements from yfinance: [{fy_end, fcf, debt, equity, cash, net_income, shares}]."""
    import yfinance as yf
    from .. import limits
    limits.host("yahoo").wait()
    t = yf.Ticker(sym)
    inc, bal, cfs = t.income_stmt, t.balance_sheet, t.cashflow
    val = lambda df, row, col: _num(df.loc[row, col]) if df is not None and row in df.index and col in df.columns else None
    out = []
    for col in (inc.columns if inc is not None else []):
        out.append({"fy_end": col.date(), "net_income": val(inc, "Net Income", col), "fcf": val(cfs, "Free Cash Flow", col),
                    "debt": val(bal, "Total Debt", col), "equity": val(bal, "Stockholders Equity", col),
                    "cash": val(bal, "Cash And Cash Equivalents", col), "shares": val(bal, "Ordinary Shares Number", col)})
    return out


def run_backtest(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None,
                 universe: Optional[list[str]] = None, bars_fn: Callable = _bars, statements_fn: Callable = _statements,
                 info_fn: Callable = _info, workers: int = 4, sectors: Optional[dict] = None) -> dict:
    """Download prices from 2017 and annual statements, run backtest(), write data/qvm_backtest.json."""
    from ..state import atomic_write_text
    from . import universe as qu
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if sectors is None:
        sectors = qu.sectors() if universe is None else {}
    tickers = universe if universe is not None else qu.tickers()
    closes = {t: closes_of(b) for t, b in bars_fn(tickers, date(BT_START_YEAR - 4, 1, 1)).items()}

    def one(t):
        rows = []
        for attempt in range(3):   # Yahoo throttles bursts (a CI run once got 0 of 413): back off and retry
            try:
                rows = statements_fn(t)
                break
            except Exception as exc:
                log.info("statements for %s failed (try %d): %s", t, attempt + 1, type(exc).__name__)
                if statements_fn is _statements:
                    import time
                    time.sleep(5 * (attempt + 1))
        fx = 1.0
        if t.upper().endswith(".L"):  # London prices are GBP; some report in USD / EUR (approximate rates)
            try:
                cur = (info_fn(t) or {}).get("financialCurrency")
            except Exception:
                cur = None
            fx = {"USD": 1.27, "EUR": 1.17}.get(cur or "GBP", 1.0)
        return t, rows, fx

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        got = list(ex.map(one, sorted(closes)))
    funds, fx = {t: r for t, r, _ in got}, {t: f for t, _, f in got}
    runner = lambda reb, n: backtest(closes, funds, now.date(), fx, sectors=sectors, rebalance=reb, n=n)
    base = runner("annual", HOLDINGS)
    ref = refine(base, runner)
    res = ref.pop("candidate_result") if ref["adopted"] != "baseline" else base
    slim = lambda r: {k: r[k] for k in ("rebalance", "holdings_n", "regime_guard", "cagr_pct", "max_drawdown_pct",
                                        "sortino", "total_return_pct", "vs_equal_weight_pct", "periods")}
    configs = [{"name": "baseline: annual, 25 holdings, no regime guard, stability gate, total return", **slim(base)}]
    if ref.get("candidate_result"):
        configs.append({"name": f"candidate: {ref['candidate']}", **slim(ref.pop("candidate_result"))})
    elif ref["adopted"] != "baseline":
        configs.append({"name": f"candidate: {ref['candidate']}", **slim(res)})
    res = {k: v for k, v in res.items() if not k.startswith("_")}
    doc = {"run_utc": now.isoformat(timespec="minutes"), "universe": len(tickers), "priced": len(closes),
           "configs": configs, "refinement": ref, "adopted": ref["adopted"],
           "comparison": {"old_consumer_only": {"cagr_pct": 2.29, "max_drawdown_pct": -56.82, "sortino": 0.345,
                                                "vs_equal_weight_pct": -1.72, "benchmark_cagr_pct": 4.01,
                                                "benchmark_max_drawdown_pct": -38.43},
                          "task_pqr_multi_sector_guarded": {"cagr_pct": 1.47, "max_drawdown_pct": -40.68, "sortino": 0.247,
                                                            "note": "quoted closes, 200d regime guard, no stability gate"},
                          "task_pqr_multi_sector_unguarded": {"cagr_pct": 7.69, "max_drawdown_pct": -34.58, "sortino": 0.726,
                                                              "note": "quoted closes, no guard, no stability gate"}},
           "universe_file": "config/qvm_universe.yaml" if universe is None else None, "max_per_sector": MAX_PER_SECTOR,
           "with_statements": sum(bool(r) for r in funds.values()), **res,
           "method": f"{res['rebalance']} walk-forward from 2021, point-in-time (data dated before each rebalance only); "
                     "total-return prices (Adj Close); hard gates CROCI top 25%, 0 < P/E <= 28, close > 200d MA, "
                     "3Y Sortino >= 0.50, 1Y max drawdown >= -35%; fully invested (no regime guard); "
                     "train 2021-2023, test 2024-2026",
           "caveats": ["no point-in-time forward P/E or earnings estimates: trailing P/E and statement growth stand in",
                       "annual statements reach back ~4 fiscal years: fundamental gates only in years with >= 50% coverage",
                       "survivorship bias: today's universe, names delisted since 2021 are missing",
                       "sectors are today's GICS classification, applied to every year",
                       "London statements in USD / EUR converted at fixed approximate rates"]}
    doc["data_complete"] = complete(doc)
    if not doc["data_complete"]:
        doc["caveats"].insert(0, f"INCOMPLETE DATA: {doc['priced']} of {doc['universe']} priced, {doc['with_statements']} with "
                                 "statements: the fundamental gates could not run; not a valid QVM result")
    p = Path(data_dir or DATA_DIR) / BACKTEST
    prev = {}
    try:
        prev = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except ValueError:
        prev = {}
    if not dry_run and not doc["data_complete"] and complete(prev):
        log.warning("[WARN] QVM backtest: incomplete data (%s priced, %s with statements): kept the previous complete run",
                    doc["priced"], doc["with_statements"])
        doc["written"] = False
        return doc
    if not dry_run:
        atomic_write_text(p, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
    return doc


def complete(doc: Optional[dict]) -> bool:
    """Pure: >= 90% of the universe priced and >= 80% of the priced names with statements."""
    d = doc or {}
    u, pr, st = d.get("universe") or 0, d.get("priced") or 0, d.get("with_statements") or 0
    return bool(u and pr >= 0.9 * u and st >= 0.8 * pr)


def backtest_report(doc: dict) -> str:
    lines = [f"QVM backtest {doc.get('start')} -> {doc.get('end')}: CAGR {doc.get('cagr_pct')}% | max drawdown "
             f"{doc.get('max_drawdown_pct')}% | Sortino {doc.get('sortino')} | vs equal weight {doc.get('vs_equal_weight_pct')} pp "
             f"(benchmark CAGR {(doc.get('benchmark') or {}).get('cagr_pct')}%)"]
    for y in doc.get("years") or []:
        lines.append(f"  {y['date']}: {len(y['holdings'])} held of {y['qualified']} qualified, return {y['return_pct']}% vs "
                     f"{y['benchmark_pct']}% | gates {', '.join(k for k, v in y['gates'].items() if v)}")
    for c in doc.get("configs") or []:
        tr, te = c["periods"]["train_2021_2023"], c["periods"]["test_2024_2026"]
        lines.append(f"  [{c['name']}] CAGR {c['cagr_pct']}% maxDD {c['max_drawdown_pct']}% | train {tr['portfolio']['cagr_pct']}% "
                     f"(EW {tr['benchmark']['cagr_pct']}%) | out-of-sample 2024-26 {te['portfolio']['cagr_pct']}% "
                     f"(EW {te['benchmark']['cagr_pct']}%, maxDD {te['portfolio']['max_drawdown_pct']}%)")
    ref = doc.get("refinement") or {}
    if ref.get("triggered"):
        lines.append(f"  refinement: diagnosis {ref['diagnosis']} -> tested {ref['candidate']} | checks {ref['checks']} | adopted {ref['adopted']}")
    elif ref:
        lines.append("  refinement: not triggered (baseline met 12% CAGR and -25% max drawdown)")
    return "\n".join(lines)
