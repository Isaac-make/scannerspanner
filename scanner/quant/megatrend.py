"""Megatrend Hyper-Growth Sleeve: `python -m scanner watch-megatrend [--dry-run]` (weekly with qvm.yml,
Sunday 18:00 UTC). A small "moonshot" sleeve of early-stage compounders, deliberately separate from the
conservative QVM value core: no P/E cap, growth and institutional accumulation instead.

Universe: config/qvm_universe.yaml (S&P 500 + FTSE 100) plus config/universe.yaml (consumer), US and
London listings with a market cap of $500M-$50B (London caps converted at GBPUSD 1.27) and >= $2M of
average daily traded value.

Hard gates (all must hold):
  revenue growth   Yahoo revenueGrowth (latest quarter, YoY) >= +25%
  gross margin     >= 50% (software / platform / biotech / category-creator economics)
  trend            Adj Close above its 200-day moving average
  near the high    within 15% of its 52-week high close
  relative strength  6-month (126-session) total return above its market's benchmark
                   (SPY for US, ^FTSE for London): institutions accumulating

Score (0-100) = 40% revenue-growth percentile + 20% gross-margin percentile + 30% 6-month relative-
strength percentile + 10% closeness to the 52-week high, among the stocks that pass.

Sleeve: up to 8 ranked candidates. The top 5 are the funded sleeve at £2,000 each (£10,000 = 20% of
£50k, the cap); places 6-8 are the bench (tracked, £0), promoted when a sleeve name exits.

Multi-year hold rule: a holding is NOT sold for a quick profit. It exits only when
  - revenue growth decelerates below +15% YoY, or
  - it closes decisively below its 200-day MA (> 3% under) on heavy volume (>= 1.5x its 50-day average).
A holding that merely drops out of the top 8 on score stays. Returns since selection are total returns
from dividend- and split-adjusted closes (Adj Close).

Writes data/megatrend.json and appends entries / exits to data/megatrend_ledger.csv. Never alerts,
never trades, never touches the signal ledgers.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

log = logging.getLogger(__name__)

CAP_MIN_USD, CAP_MAX_USD = 5e8, 5e10
ADV_MIN_USD = 2e6
GBPUSD = 1.27
REV_GROWTH_MIN, GROSS_MARGIN_MIN = 25.0, 50.0
NEAR_HIGH_PCT = 15.0
RS_DAYS, SMA_DAYS, HIGH_DAYS, VOL_DAYS = 126, 200, 252, 50
EXIT_REV_GROWTH, EXIT_BELOW_SMA_PCT, EXIT_VOL_MULT = 15.0, 3.0, 1.5
WEIGHTS = {"revenue_growth": 0.40, "gross_margin": 0.20, "rs_6m": 0.30, "near_high": 0.10}
MAX_HOLDINGS, SLEEVE_N, POSITION_GBP, ACCOUNT_GBP = 8, 5, 2000.0, 50_000.0
FILE, LEDGER = "megatrend.json", "megatrend_ledger.csv"
LEDGER_FIELDS = ["date", "run_utc", "ticker", "action", "score", "revenue_growth_pct", "gross_margin_pct",
                 "from_high_pct", "rs_6m_pct", "price", "reason"]


# ---------------------------------------------------------------- pure maths
def price_stats(rows: list[tuple]) -> dict:
    """Pure: rows [(date, close, volume)] (Adj Close) -> close, sma200, 52w high, from-high %, 6m return,
    volume vs its 50-day average. Missing pieces are None."""
    rows = [r for r in rows if r[1]]
    if not rows:
        return {}
    cs = [r[1] for r in rows]
    vs = [r[2] for r in rows if r[2] is not None]
    c = cs[-1]
    sma = sum(cs[-SMA_DAYS:]) / SMA_DAYS if len(cs) >= SMA_DAYS else None
    hi = max(cs[-HIGH_DAYS:])
    ret6 = (c / cs[-1 - RS_DAYS] - 1) * 100 if len(cs) > RS_DAYS else None
    avgv = sum(vs[-VOL_DAYS - 1:-1]) / len(vs[-VOL_DAYS - 1:-1]) if len(vs) > 10 else None
    return {"close": c, "date": rows[-1][0].isoformat() if hasattr(rows[-1][0], "isoformat") else str(rows[-1][0]),
            "sma200": None if sma is None else round(sma, 4), "high_52w": round(hi, 4),
            "from_high_pct": round((c / hi - 1) * 100, 2), "ret_6m_pct": None if ret6 is None else round(ret6, 2),
            "vol_mult": round(vs[-1] / avgv, 2) if avgv and vs else None}


def cap_usd(ticker: str, info: dict) -> Optional[float]:
    v = info.get("marketCap")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if ticker.upper().endswith(".L"):
        cur = str(info.get("currency") or "GBP")
        v = v * GBPUSD / (100 if cur == "GBp" else 1) if cur in ("GBP", "GBp") else v
    return v


def _pct(x) -> Optional[float]:
    try:
        return round(float(x) * 100, 2)
    except (TypeError, ValueError):
        return None


def evaluate(ticker: str, info: dict, ps: dict, bench_ret_6m: Optional[float]) -> dict:
    """Pure: one stock against the gates -> {ticker, ..., fails: [...], passed}."""
    info = info or {}
    rg, gm, cap = _pct(info.get("revenueGrowth")), _pct(info.get("grossMargins")), cap_usd(ticker, info)
    adv = None
    try:
        adv = float(info.get("averageVolume")) * float(ps.get("close") or 0) * (GBPUSD / 100 if ticker.upper().endswith(".L") else 1)
    except (TypeError, ValueError):
        adv = None
    rs = None if ps.get("ret_6m_pct") is None or bench_ret_6m is None else round(ps["ret_6m_pct"] - bench_ret_6m, 2)
    fails = []
    if cap is None or not CAP_MIN_USD <= cap <= CAP_MAX_USD:
        fails.append("market cap outside $500M-$50B" if cap is not None else "no market cap")
    if adv is not None and adv < ADV_MIN_USD:
        fails.append("under $2M a day traded")
    if rg is None or rg < REV_GROWTH_MIN:
        fails.append(f"revenue growth < +{REV_GROWTH_MIN:g}%" if rg is not None else "no revenue growth data")
    if gm is None or gm < GROSS_MARGIN_MIN:
        fails.append(f"gross margin < {GROSS_MARGIN_MIN:g}%" if gm is not None else "no gross margin data")
    if not (ps.get("sma200") and ps["close"] > ps["sma200"]):
        fails.append("not above its 200-day MA" if ps.get("sma200") else "under 200 sessions of history")
    if ps.get("from_high_pct") is None or ps["from_high_pct"] < -NEAR_HIGH_PCT:
        fails.append(f"more than {NEAR_HIGH_PCT:g}% below its 52-week high")
    if rs is None or rs <= 0:
        fails.append("no 6-month outperformance vs its benchmark" if rs is not None else "no 6-month history")
    return {"ticker": ticker, "name": info.get("shortName") or info.get("longName"), "sector": info.get("sector"),
            "market_cap_usd": None if cap is None else round(cap), "revenue_growth_pct": rg, "gross_margin_pct": gm,
            "from_high_pct": ps.get("from_high_pct"), "rs_6m_pct": rs, "ret_6m_pct": ps.get("ret_6m_pct"),
            "close": ps.get("close"), "close_date": ps.get("date"), "sma200": ps.get("sma200"),
            "vol_mult": ps.get("vol_mult"), "fails": fails, "passed": not fails}


def score(rows: list[dict]) -> list[dict]:
    """Pure: percentile-weighted score for the passing rows, best first."""
    from .qvm_portfolio import percentiles
    p = {k: percentiles({r["ticker"]: r[f] for r in rows}) for k, f in
         (("revenue_growth", "revenue_growth_pct"), ("gross_margin", "gross_margin_pct"), ("rs_6m", "rs_6m_pct"),
          ("near_high", "from_high_pct"))}
    out = []
    for r in rows:
        s = sum(WEIGHTS[k] * (p[k][r["ticker"]] or 0) for k in WEIGHTS)
        out.append({**r, "score": round(s, 2)})
    return sorted(out, key=lambda r: (-r["score"], r["ticker"]))


def exit_reason(row: dict) -> Optional[str]:
    """Pure: the multi-year hold rule's exit trigger for a holding, else None (never a profit target)."""
    rg = row.get("revenue_growth_pct")
    if rg is not None and rg < EXIT_REV_GROWTH:
        return f"revenue growth decelerated to {rg:+.1f}% (< +{EXIT_REV_GROWTH:g}%)"
    c, sma, vm = row.get("close"), row.get("sma200"), row.get("vol_mult")
    if c and sma and c < sma * (1 - EXIT_BELOW_SMA_PCT / 100) and vm is not None and vm >= EXIT_VOL_MULT:
        return f"closed {(1 - c / sma) * 100:.1f}% under its 200-day MA on {vm:.1f}x volume"
    return None


def assemble(prev: list[dict], cands: list[dict], evals: dict, today: date) -> tuple[list[dict], list[dict]]:
    """Pure: (holdings, exits). Kept holdings first (multi-year hold), then the best new candidates
    until 8. Each holding: its latest evaluation plus entry_date / entry_price."""
    holdings, exits = [], []
    for h in prev:
        e = evals.get(h["ticker"]) or {}
        why = exit_reason(e) if e else None
        if why:
            exits.append({**h, **e, "reason": why})
        else:
            holdings.append({**h, **{k: v for k, v in e.items() if k not in ("entry_date", "entry_price")}})
    held = {h["ticker"] for h in holdings}
    for c in cands:
        if len(holdings) >= MAX_HOLDINGS:
            break
        if c["ticker"] not in held:
            holdings.append({**c, "entry_date": c.get("close_date") or today.isoformat(), "entry_price": c.get("close")})
            held.add(c["ticker"])
    for i, h in enumerate(holdings):
        h["role"] = "sleeve" if i < SLEEVE_N else "bench"
        h["target_gbp"] = POSITION_GBP if i < SLEEVE_N else 0.0
    return holdings, exits


# ---------------------------------------------------------------- network
def _rows(tickers: list[str], start: date) -> dict:
    """Adj Close + volume per ticker: {t: [(date, close, volume)]} (one batched yfinance download)."""
    import yfinance as yf
    out = {}
    try:
        df = yf.download(tickers, start=start.isoformat(), interval="1d", auto_adjust=True, group_by="ticker",
                         progress=False, threads=True)
    except Exception as exc:
        log.warning("[WARN] megatrend download failed: %s", type(exc).__name__)
        return out
    for t in tickers:
        try:
            sub = (df[t] if len(tickers) > 1 else df).dropna(subset=["Close"])
            out[t] = [(ts.date(), float(c), float(v) if v == v else None) for ts, c, v in zip(sub.index, sub["Close"], sub["Volume"])]
        except Exception:
            continue
    return out


def _info(sym: str) -> dict:
    from .. import marketdata
    return marketdata.info(sym)


def universe() -> list[str]:
    from .. import config
    from . import universe as qu
    return sorted({c["ticker"] for c in config.universe()} | set(qu.tickers()))


def load(data_dir=None) -> dict:
    p = Path(data_dir or DATA_DIR) / FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, tickers: Optional[list[str]] = None,
        rows_fn: Callable = _rows, info_fn: Callable = _info, workers: int = 4) -> dict:
    import concurrent.futures as cf
    from .. import csvlog
    from ..state import atomic_write_text
    from . import regime as rg
    from .qvm_portfolio import total_return_pct
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    prev_doc = load(d)
    prev = prev_doc.get("holdings") or []
    tickers = tickers if tickers is not None else universe()
    first = min([date.fromisoformat(str(h["entry_date"])[:10]) for h in prev if h.get("entry_date")] + [now.date() - timedelta(days=400)])
    rows = rows_fn(sorted(set(tickers) | {h["ticker"] for h in prev} | {rg.US_BENCH, rg.UK_BENCH}), first - timedelta(days=5))
    bench = {m: price_stats(rows.get(s) or []).get("ret_6m_pct") for m, s in (("US", rg.US_BENCH), ("UK", rg.UK_BENCH))}
    stats = {t: price_stats(r[-HIGH_DAYS - 10:]) for t, r in rows.items() if t not in (rg.US_BENCH, rg.UK_BENCH)}
    # price gates first (one download), fundamentals only for the survivors and the holdings
    price_ok = [t for t, s in stats.items() if s.get("sma200") and s["close"] > s["sma200"]
                and s.get("from_high_pct") is not None and s["from_high_pct"] >= -NEAR_HIGH_PCT]   # 0.0 = at the high
    need = sorted(set(price_ok) | {h["ticker"] for h in prev})

    def one(t):
        try:
            return t, info_fn(t) or {}
        except Exception:
            return t, {}
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        infos = dict(ex.map(one, need))
    evals = {t: evaluate(t, infos.get(t) or {}, stats.get(t) or {}, bench["UK" if t.upper().endswith(".L") else "US"])
             for t in need}
    cands = score([e for e in evals.values() if e["passed"]])
    holdings, exits = assemble(prev, cands, evals, now.date())
    for h in holdings:
        h["return_pct"] = total_return_pct([(r[0], r[1]) for r in rows.get(h["ticker"]) or []], h.get("entry_date"))
        h["last_price"], h["last_date"] = h.get("close"), h.get("close_date")
    near = sorted((e for e in evals.values() if not e["passed"] and len(e["fails"]) == 1),
                  key=lambda e: -(e.get("revenue_growth_pct") or 0))[:5]
    doc = {"run_utc": now.isoformat(timespec="minutes"), "universe": len(tickers), "priced": len(stats),
           "price_gate_passed": len(price_ok), "passed": len(cands), "benchmark_6m_pct": bench,
           "rules": {"market_cap_usd": [CAP_MIN_USD, CAP_MAX_USD], "revenue_growth_min_pct": REV_GROWTH_MIN,
                     "gross_margin_min_pct": GROSS_MARGIN_MIN, "near_high_pct": NEAR_HIGH_PCT, "rs_days": RS_DAYS,
                     "exit": f"revenue growth < +{EXIT_REV_GROWTH:g}% or a close > {EXIT_BELOW_SMA_PCT:g}% under the "
                             f"200-day MA on >= {EXIT_VOL_MULT:g}x volume; no profit target",
                     "sleeve": f"top {SLEEVE_N} x £{POSITION_GBP:,.0f} = £{SLEEVE_N * POSITION_GBP:,.0f} (20% of £50k); "
                               f"places {SLEEVE_N + 1}-{MAX_HOLDINGS} are the bench"},
           "prices": "total return (Adj Close: dividends and splits adjusted)",
           "holdings": holdings, "exits": exits, "near_misses": near}
    written = []
    if not dry_run:
        atomic_write_text(d / FILE, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
        written.append(FILE)
        old = {h["ticker"] for h in prev}
        new_rows = [{"date": now.date().isoformat(), "run_utc": doc["run_utc"], "ticker": h["ticker"], "action": "ENTER",
                     "score": h.get("score"), "revenue_growth_pct": h.get("revenue_growth_pct"),
                     "gross_margin_pct": h.get("gross_margin_pct"), "from_high_pct": h.get("from_high_pct"),
                     "rs_6m_pct": h.get("rs_6m_pct"), "price": h.get("close"), "reason": h["role"]}
                    for h in holdings if h["ticker"] not in old]
        new_rows += [{"date": now.date().isoformat(), "run_utc": doc["run_utc"], "ticker": x["ticker"], "action": "EXIT",
                      "score": x.get("score"), "revenue_growth_pct": x.get("revenue_growth_pct"),
                      "gross_margin_pct": x.get("gross_margin_pct"), "from_high_pct": x.get("from_high_pct"),
                      "rs_6m_pct": x.get("rs_6m_pct"), "price": x.get("close"), "reason": x["reason"]} for x in exits]
        if new_rows:
            lp = d / LEDGER
            atomic_write_text(lp, csvlog.append_text(lp.read_text(encoding="utf-8") if lp.exists() else "", new_rows, LEDGER_FIELDS))
            written.append(LEDGER)
    return {"doc": doc, "written": written}


def report(out: dict) -> str:
    doc = out["doc"]
    lines = [f"Megatrend sleeve {doc['run_utc']}: {doc['passed']} of {doc['universe']} pass "
             f"({doc['price_gate_passed']} past the price gates) | benchmark 6m {doc['benchmark_6m_pct']}"]
    for h in doc["holdings"]:
        lines.append(f"  {h['ticker']} [{h['role']}] score {h.get('score')} | rev {h.get('revenue_growth_pct')}% | GM "
                     f"{h.get('gross_margin_pct')}% | {h.get('from_high_pct')}% from high | RS {h.get('rs_6m_pct')} pp | "
                     f"since {h.get('entry_date')}: {h.get('return_pct')}%")
    for x in doc["exits"]:
        lines.append(f"  EXIT {x['ticker']}: {x['reason']}")
    return "\n".join(lines)
