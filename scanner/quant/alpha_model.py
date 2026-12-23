"""Institutional cross-sectional alpha model: `python -m scanner watch-alpha [--backtest] [--dry-run]`.

Universe: config/qvm_universe.yaml (~494 liquid S&P 500 + FTSE 100 names, 11 GICS sectors). Three
orthogonal factors, each standardised WITHIN its GICS sector (so sector beta is neutralised) and
winsorised at [-3, +3]:

  Z_resid_mom (40%)  idiosyncratic residual momentum. Daily total returns of the stock are regressed
                     (OLS) on its benchmark's over sessions t-252 .. t-21 (the latest month is skipped:
                     short-term reversal). Benchmark: SPY for US listings, ISF.L for London (the iShares
                     FTSE 100 ETF: ^FTSE as a total return, so dividends are not mistaken for alpha).
                     Residual return e_t = r_t - beta * rb_t (alpha + noise: OLS residuals around their
                     own intercept average exactly zero, so the intercept is kept in), and
                     Residual IR = mean(e) / std(e) x sqrt(252). A pure high-beta stock with no alpha
                     scores ~0 however far it moved with the market.
  Z_sue (35%)        standardised unexpected earnings: (actual EPS - consensus EPS) of the latest report
                     / std of the last 8 quarters' surprises (>= 4), announced in the last 120 days.
                     Live only, it is averaged (as z-scores) with 30-day analyst revision breadth
                     (up - down revisions, current quarter + current year); Yahoo keeps no revision
                     history, so the backtest uses the surprise alone.
  Z_accruals (25%)   Sloan cash-flow earnings quality: (operating cash flow - net income) / total assets
                     of the latest annual report published >= 90 days earlier. Cash-backed earnings
                     score high, accrual-heavy earnings low.

Alpha_Score = 0.40 Z_resid_mom + 0.35 Z_sue + 0.25 Z_accruals, re-normalised over the factors a stock
actually has: a missing SUE (no quarterly estimates, common in London) or accruals score (Yahoo's annual
statements reach back ~4 years) drops out of both the sum and the weights instead of counting as a 0
penalty, e.g. momentum + accruals only = (0.40 Z_mom + 0.25 Z_acc) / 0.65. A stock qualifies at
Alpha_Score >= +0.85, or >= +1.05 when Z_sue is missing, so a stock without earnings-surprise data (many
London names) never enters on a lower bar than one that has it (and needs a residual momentum score). A stock with annualised idiosyncratic
volatility above 80% is a price / split glitch: never scored or held. Portfolio construction and weights:
scanner/quant/portfolio_engine.py.

--backtest: a purged walk-forward 2021-2026, quarterly rebalance on the first session of January, April,
July and October (hold buffer: holdings at Alpha >= +0.40 are kept, equal 5% weights),
strictly point-in-time (prices before the rebalance day, the regression window ending 21 sessions
earlier, statements 90 days after fiscal year end, earnings after their announcement date), 15 bps
US / 60 bps London round trip per unit of turnover. Writes data/alpha_backtest.json.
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

W_MOM, W_SUE, W_ACC = 0.40, 0.35, 0.25
ALPHA_MIN = 0.85
ALPHA_MIN_NO_SUE = 1.05                # no earnings-surprise score: a higher bar (no easier entry for London names)
IDIO_VOL_MAX = 0.80                    # annualised idiosyncratic vol above this = a bad tick
REBALANCE_MONTHS = (1, 4, 7, 10)
WIN, SKIP = 252, 21                   # regression window t-252 .. t-21
MIN_OBS = 180
Z_CLIP = 3.0
MIN_SECTOR_N = 5                      # smaller sectors are standardised against the whole universe
SUE_QUARTERS, SUE_MIN, SUE_FRESH_DAYS = 8, 4, 120
PUBLISH_LAG_DAYS = 90
US_BENCH, UK_BENCH = "SPY", "ISF.L"
COST_RT = {"US": 0.0015, "UK": 0.0060}
BT_START = date(2021, 1, 1)
TRAIN_END = date(2023, 12, 31)
BACKTEST = "alpha_backtest.json"


def market(ticker: str) -> str:
    return "UK" if (ticker or "").upper().endswith(".L") else "US"


# ---------------------------------------------------------------- pure factor maths
def ols_residuals(r: np.ndarray, rb: np.ndarray) -> Optional[dict]:
    """Pure: OLS of r on rb (1-D, aligned, finite). {beta, alpha, resid_ret (alpha + noise), resid (noise),
    ir (annualised residual information ratio), idio_var (annualised variance of the noise)}."""
    m = np.isfinite(r) & np.isfinite(rb)
    r, rb = r[m], rb[m]
    if len(r) < MIN_OBS:
        return None
    vb = rb.var()
    if vb <= 0:
        return None
    beta = float(((rb - rb.mean()) * (r - r.mean())).mean() / vb)
    alpha = float(r.mean() - beta * rb.mean())
    resid_ret = r - beta * rb
    noise = resid_ret - alpha
    sd = float(resid_ret.std())
    if sd <= 0:
        return None
    return {"beta": beta, "alpha": alpha, "resid_ret": resid_ret, "resid": noise,
            "ir": float(resid_ret.mean() / sd * math.sqrt(252)), "idio_var": float(noise.var() * 252)}


def sector_z(values: dict, sectors: dict, clip: float = Z_CLIP) -> dict:
    """Pure: {ticker: z} standardised within each sector (pooled for sectors with < 5 values), clipped
    to [-clip, +clip]. Missing values stay missing (None)."""
    vals = {t: v for t, v in values.items() if v is not None and math.isfinite(v)}
    out = {t: None for t in values}
    if len(vals) < 2:
        return out
    allv = np.array(list(vals.values()))
    g_mu, g_sd = float(allv.mean()), float(allv.std())
    groups: dict = {}
    for t in vals:
        groups.setdefault(sectors.get(t) or "Unknown", []).append(t)
    for s, ts in groups.items():
        xs = np.array([vals[t] for t in ts])
        mu, sd = (float(xs.mean()), float(xs.std())) if len(ts) >= MIN_SECTOR_N else (g_mu, g_sd)
        for t in ts:
            out[t] = 0.0 if sd <= 0 else float(np.clip((vals[t] - mu) / sd, -clip, clip))
    return out


def combine(z_mom: Optional[float], z_sue: Optional[float], z_acc: Optional[float]) -> float:
    """Pure: Alpha_Score, the 40 / 35 / 25 weights re-normalised over the non-missing factors (0.0 with none)."""
    live = [(w, z) for w, z in ((W_MOM, z_mom), (W_SUE, z_sue), (W_ACC, z_acc)) if z is not None]
    tot = sum(w for w, _ in live)
    return round(sum(w * z for w, z in live) / tot, 4) if tot else 0.0


def sue_at(rows: list[dict], d: date) -> Optional[float]:
    """Pure, point-in-time: SUE from earnings rows [{date, estimate, actual}] announced before d."""
    past = sorted((x for x in rows or [] if x.get("date") and x["date"] < d
                   and x.get("estimate") is not None and x.get("actual") is not None), key=lambda x: x["date"])
    if not past or (d - past[-1]["date"]).days > SUE_FRESH_DAYS:
        return None
    s = [x["actual"] - x["estimate"] for x in past[-SUE_QUARTERS:]]
    if len(s) < SUE_MIN:
        return None
    sd = float(np.std(s))
    return None if sd <= 0 else round(s[-1] / sd, 4)


def accruals_at(rows: list[dict], d: date) -> Optional[float]:
    """Pure, point-in-time: Sloan (OCF - net income) / total assets of the latest annual report whose
    fiscal year ended >= 90 days before d."""
    pub = [x for x in rows or [] if x.get("fy_end") and x["fy_end"] + timedelta(days=PUBLISH_LAG_DAYS) <= d]
    if not pub:
        return None
    x = max(pub, key=lambda r: r["fy_end"])
    ocf, ni, ta = x.get("ocf"), x.get("net_income"), x.get("total_assets")
    if ocf is None or ni is None or not ta or ta <= 0:
        return None
    return round((ocf - ni) / ta, 6)


# ---------------------------------------------------------------- aligned price panel
class Panel:
    """Adj Close of every ticker (and the two benchmarks) forward-filled onto one trading calendar."""

    def __init__(self, closes: dict, bench: dict, end: Optional[date] = None):
        cal = sorted({x[0] for c in list(closes.values()) + list(bench.values()) for x in c if end is None or x[0] <= end})
        self.cal, self.idx = cal, {d: i for i, d in enumerate(cal)}
        self.tickers = sorted(t for t, c in closes.items() if c)
        self.px = np.full((len(cal), len(self.tickers)), np.nan)
        for j, t in enumerate(self.tickers):
            self.px[:, j] = self._ffill(closes[t], cal)
        self.bpx = {m: self._ffill(bench.get(m) or [], cal) for m in ("US", "UK")}
        with np.errstate(divide="ignore", invalid="ignore"):
            self.ret = self.px[1:] / self.px[:-1] - 1
            self.bret = {m: v[1:] / v[:-1] - 1 for m, v in self.bpx.items()}
        self.mkt = [market(t) for t in self.tickers]

    @staticmethod
    def _ffill(c: list, cal: list) -> np.ndarray:
        out, j, last = np.full(len(cal), np.nan), 0, np.nan
        c = sorted(c)
        for i, d in enumerate(cal):
            while j < len(c) and c[j][0] <= d:
                last = c[j][1] if c[j][1] else last
                j += 1
            out[i] = last
        return out

    def first_session_on_or_after(self, d: date) -> Optional[int]:
        return next((i for i, x in enumerate(self.cal) if x >= d), None)

    def residuals_at(self, i: int) -> dict:
        """{ticker: ols_residuals} with the regression window ending SKIP sessions before session i
        (returns ret[k] = px[k+1] / px[k] - 1, so window rows i-WIN-1 .. i-SKIP-1 use prices before i)."""
        lo, hi = i - WIN - 1, i - SKIP - 1
        if lo < 0:
            return {}
        out = {}
        for j, t in enumerate(self.tickers):
            res = ols_residuals(self.ret[lo:hi, j], self.bret[self.mkt[j]][lo:hi])
            if res:
                out[t] = res
        return out


def _finite(x):
    return x if x is None or (isinstance(x, (int, float)) and math.isfinite(x)) else None


def factor_scores(res: dict, sue_raw: dict, acc_raw: dict, sectors: dict, rev_raw: Optional[dict] = None) -> list[dict]:
    """Pure: one row per ticker with raw factors, sector z-scores and Alpha_Score, best first.
    rev_raw (live only): 30-day revision breadth, averaged with the SUE z inside Z_sue."""
    glitch = {t for t, r in res.items() if r.get("idio_var") is not None and math.sqrt(r["idio_var"]) > IDIO_VOL_MAX}
    res = {t: r for t, r in res.items() if t not in glitch}          # never z-scored: a bad tick distorts its sector
    tick = sorted(set(res) | set(sue_raw) | set(acc_raw) | glitch)
    z_mom = sector_z({t: (res.get(t) or {}).get("ir") for t in tick}, sectors)
    z_s = sector_z({t: sue_raw.get(t) for t in tick}, sectors)
    if rev_raw:
        z_r = sector_z({t: rev_raw.get(t) for t in tick}, sectors)
        mix = {t: (None if z_s[t] is None and z_r[t] is None else
                   float(np.mean([v for v in (z_s[t], z_r[t]) if v is not None]))) for t in tick}
        z_s = sector_z(mix, sectors)
    z_acc = sector_z({t: acc_raw.get(t) for t in tick}, sectors)
    rows = []
    for t in tick:
        r = res.get(t) or {}
        rows.append({"ticker": t, "sector": sectors.get(t), "resid_ir": None if not r else round(r["ir"], 4),
                     "beta": None if not r else round(r["beta"], 3),
                     "idio_vol_pct": None if not r else round(math.sqrt(r["idio_var"]) * 100, 2),
                     "sue": _finite(sue_raw.get(t)), "revision_breadth": _finite((rev_raw or {}).get(t)), "accruals": _finite(acc_raw.get(t)),
                     "z_resid_mom": None if z_mom[t] is None else round(z_mom[t], 3),
                     "z_sue": None if z_s[t] is None else round(z_s[t], 3),
                     "z_accruals": None if z_acc[t] is None else round(z_acc[t], 3),
                     "alpha_score": combine(z_mom[t], z_s[t], z_acc[t])})
    for r in rows:
        r["glitch"] = r["ticker"] in glitch
        bar = ALPHA_MIN_NO_SUE if r["z_sue"] is None else ALPHA_MIN
        r["qualified"] = r["alpha_score"] >= bar and r["resid_ir"] is not None and not r["glitch"]
    return sorted(rows, key=lambda r: (-r["alpha_score"], r["ticker"]))


# ---------------------------------------------------------------- backtest
def _metrics(curve: list[tuple[date, float]]) -> dict:
    if len(curve) < 2:
        return {"cagr_pct": None, "max_drawdown_pct": None, "sortino": None}
    v = np.array([x[1] for x in curve])
    days = (curve[-1][0] - curve[0][0]).days or 1
    r = v[1:] / v[:-1] - 1
    down = math.sqrt(float(np.mean(np.minimum(r, 0) ** 2))) if len(r) else 0
    peak = np.maximum.accumulate(v)
    return {"cagr_pct": round(((v[-1] / v[0]) ** (365.25 / days) - 1) * 100, 2),
            "max_drawdown_pct": round(float((v / peak - 1).min()) * 100, 2),
            "sortino": None if not down else round(float(r.mean()) / down * math.sqrt(252), 3),
            "total_return_pct": round((v[-1] / v[0] - 1) * 100, 2)}


def relative(port: list, bench: list) -> dict:
    """Pure: excess alpha and information ratio of a curve vs a benchmark curve on the same dates."""
    p, b = np.array([x[1] for x in port]), np.array([x[1] for x in bench])
    if len(p) < 3:
        return {"excess_alpha_pct": None, "information_ratio": None, "tracking_error_pct": None}
    ex = (p[1:] / p[:-1] - 1) - (b[1:] / b[:-1] - 1)
    sd = float(ex.std())
    mp, mb = _metrics(port), _metrics(bench)
    return {"excess_alpha_pct": round(mp["cagr_pct"] - mb["cagr_pct"], 2),
            "information_ratio": None if sd <= 0 else round(float(ex.mean()) / sd * math.sqrt(252), 3),
            "tracking_error_pct": round(sd * math.sqrt(252) * 100, 2)}


def backtest(closes: dict, bench: dict, statements: dict, earnings: dict, sectors: dict, end: date,
             start: date = BT_START, cost_rt: Optional[dict] = None) -> dict:
    """Pure: the quarterly walk-forward. closes {t: [(date, adj close)]}, bench {"US": [...], "UK": [...]}."""
    from . import portfolio_engine as pe
    cost_rt = cost_rt or COST_RT
    P = Panel(closes, bench, end)
    rebal = []
    for y in range(start.year, end.year + 1):
        for m in range(1, 13):
            i = P.first_session_on_or_after(date(y, m, 1))
            if m in REBALANCE_MONTHS and i is not None and P.cal[i] >= start and P.cal[i] < end and P.cal[i].month == m and i not in rebal:
                rebal.append(i)
    if not rebal:
        return {"error": "no price history from the start date"}
    col = {t: j for j, t in enumerate(P.tickers)}
    v, bv, ewv = 100.0, 100.0, 100.0
    port, bcurve, ew = [(P.cal[rebal[0]], v)], [(P.cal[rebal[0]], bv)], [(P.cal[rebal[0]], ewv)]
    w_prev: dict = {}
    months, turnovers = [], []
    for k, i in enumerate(rebal):
        d = P.cal[i]
        nxt = rebal[k + 1] if k + 1 < len(rebal) else len(P.cal) - 1
        res = P.residuals_at(i)
        sue = {t: sue_at(earnings.get(t) or [], d) for t in res}
        acc = {t: accruals_at(statements.get(t) or [], d) for t in res}
        rows = factor_scores(res, sue, acc, sectors)
        picks = pe.select(rows, {t: r["resid"] for t, r in res.items()}, sectors, held=[t for t, x in w_prev.items() if x > 0])
        w = pe.equal_weights(picks)
        w_kept = {t for t, x in w_prev.items() if x > 0}
        names = set(w) | set(w_prev)
        trade = {t: abs(w.get(t, 0.0) - w_prev.get(t, 0.0)) for t in names}
        cost = sum(dw * cost_rt[market(t)] / 2 for t, dw in trade.items())   # each leg pays half a round trip
        turnovers.append(0.5 * sum(trade.values()))
        v *= 1 - cost
        invested = {t: wt for t, wt in w.items() if math.isfinite(P.px[i, col[t]])}
        uk = sum(wt for t, wt in invested.items() if market(t) == "UK")
        tot = sum(invested.values())
        mix_uk = uk / tot if tot else 0.0
        units = {t: v * wt / P.px[i, col[t]] for t, wt in invested.items()}
        cash = v * (1 - tot)
        univ = [j for j in range(len(P.tickers)) if math.isfinite(P.px[i, j])]
        b0 = {m: P.bpx[m][i] for m in ("US", "UK")}
        bv0, ewv0, v0 = bv, ewv, v
        for s in range(i + 1, nxt + 1):
            v = cash + sum(u * (P.px[s, col[t]] if math.isfinite(P.px[s, col[t]]) else P.px[i, col[t]]) for t, u in units.items())
            bret = (1 - mix_uk) * (P.bpx["US"][s] / b0["US"] - 1) + mix_uk * (P.bpx["UK"][s] / b0["UK"] - 1) \
                if mix_uk else P.bpx["US"][s] / b0["US"] - 1
            bv = bv0 * (1 + bret)
            rel = P.px[s, univ] / P.px[i, univ]
            ewv = ewv0 * float(np.nanmean(rel)) if univ else ewv0
            port.append((P.cal[s], v))
            bcurve.append((P.cal[s], bv))
            ew.append((P.cal[s], ewv))
        # weights drift to the next rebalance (what the next turnover is measured against)
        val = {t: units[t] * (P.px[nxt, col[t]] if math.isfinite(P.px[nxt, col[t]]) else P.px[i, col[t]]) for t in units}
        w_prev = {t: x / v for t, x in val.items()} if v else {}
        months.append({"date": d.isoformat(), "scored": len(rows), "qualified": sum(r["qualified"] for r in rows),
                       "held": len(w), "kept": len(set(w) & set(w_kept)), "glitches": sum(r.get("glitch", False) for r in rows),
                       "invested_pct": round(tot * 100, 1), "turnover_pct": round(turnovers[-1] * 100, 1),
                       "cost_pct": round(cost * 100, 3), "return_pct": round((v / v0 - 1) * 100, 2) if v0 else None,
                       "benchmark_pct": round((bv / bv0 - 1) * 100, 2), "holdings": sorted(w),
                       "coverage": {"resid_mom": len(res), "sue": sum(x is not None for x in sue.values()),
                                    "accruals": sum(x is not None for x in acc.values())}})
    def window(curve, lo, hi):
        return [x for x in curve if (lo is None or x[0] >= lo) and (hi is None or x[0] <= hi)]
    split = max((x[0] for x in port if x[0] <= TRAIN_END), default=None)
    periods = {}
    for name, lo, hi in (("train_2021_2023", None, TRAIN_END), ("test_2024_2026", split, None)):
        pc, bc = window(port, lo, hi), window(bcurve, lo, hi)
        periods[name] = {**_metrics(pc), **relative(pc, bc), "benchmark": _metrics(bc)}
    q_turn = float(np.mean(turnovers[1:])) * 100 if len(turnovers) > 1 else None
    return {"start": port[0][0].isoformat(), "end": port[-1][0].isoformat(), "rebalance": "quarterly, hold buffer Alpha >= +0.40",
            **_metrics(port), **relative(port, bcurve),
            "turnover_per_rebalance_pct": None if q_turn is None else round(q_turn, 1),
            "monthly_turnover_pct": None if q_turn is None else round(q_turn / 3, 1),   # quarterly turnover spread over 3 months
            "avg_held": round(float(np.mean([m["held"] for m in months])), 1),
            "avg_invested_pct": round(float(np.mean([m["invested_pct"] for m in months])), 1),
            "benchmark": {"name": "SPY / ISF.L blended by the portfolio's US / UK mix", **_metrics(bcurve)},
            "equal_weight_universe": _metrics(ew), "periods": periods, "months": months,
            "curve": [(d.isoformat(), round(x, 3)) for d, x in port[::5]],
            "benchmark_curve": [(d.isoformat(), round(x, 3)) for d, x in bcurve[::5]]}


# ---------------------------------------------------------------- network
def bars(tickers: list[str], start: date) -> dict:
    """{t: [(date, adj close)]}: dividend- and split-adjusted (total return)."""
    from .. import scorecard
    return {t: [(b[0], b[4]) for b in rows] for t, rows in scorecard.fetch_bars(tickers, start, adjusted=True).items()}


def statements(sym: str) -> list[dict]:
    import yfinance as yf
    from .. import limits
    limits.host("yahoo").wait()
    t = yf.Ticker(sym)
    inc, bal, cfs = t.income_stmt, t.balance_sheet, t.cashflow

    def val(df, row, col):
        try:
            x = float(df.loc[row, col])
            return x if math.isfinite(x) else None
        except Exception:
            return None
    out = []
    for c in (inc.columns if inc is not None else []):
        out.append({"fy_end": c.date(), "net_income": val(inc, "Net Income", c), "ocf": val(cfs, "Operating Cash Flow", c),
                    "total_assets": val(bal, "Total Assets", c)})
    return out


def earnings(sym: str) -> list[dict]:
    import yfinance as yf
    from .. import limits
    limits.host("yahoo").wait()
    df = yf.Ticker(sym).get_earnings_dates(limit=40)
    out = []
    if df is None:
        return out
    for ts, r in df.iterrows():
        est, act = r.get("EPS Estimate"), r.get("Reported EPS")
        if est is None or act is None or est != est or act != act:
            continue
        out.append({"date": ts.date(), "estimate": float(est), "actual": float(act)})
    return out


def revision_breadth(sym: str) -> Optional[float]:
    import yfinance as yf
    try:
        df = yf.Ticker(sym).eps_revisions
        up = sum(float(df.loc[p, "upLast30days"]) for p in ("0q", "0y") if p in df.index)
        dn = sum(float(df.loc[p, "downLast30days"]) for p in ("0q", "0y") if p in df.index)
        return up - dn if math.isfinite(up - dn) else None   # Yahoo leaves NaN counts: never write NaN into JSON
    except Exception:
        return None


def fetch_fundamentals(tickers: list[str], statements_fn: Callable = statements, earnings_fn: Callable = earnings,
                       workers: int = 4, retries: int = 3) -> tuple[dict, dict]:
    import concurrent.futures as cf
    import time

    def grab(fn, t):
        for k in range(retries):
            try:
                return fn(t)
            except Exception as exc:
                log.info("%s %s failed (try %d): %s", fn.__name__, t, k + 1, type(exc).__name__)
                if fn in (statements, earnings):
                    time.sleep(4 * (k + 1))
        return []
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        st = dict(zip(tickers, ex.map(lambda t: grab(statements_fn, t), tickers)))
        er = dict(zip(tickers, ex.map(lambda t: grab(earnings_fn, t), tickers)))
    return st, er


def complete(doc: dict) -> bool:
    u, p = doc.get("universe") or 0, doc.get("priced") or 0
    return bool(u and p >= 0.9 * u and (doc.get("with_statements") or 0) >= 0.8 * p and (doc.get("with_earnings") or 0) >= 0.6 * p)


def run_backtest(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, tickers: Optional[list[str]] = None,
                 bars_fn: Callable = bars, statements_fn: Callable = statements, earnings_fn: Callable = earnings,
                 sectors: Optional[dict] = None) -> dict:
    from ..state import atomic_write_text
    from . import universe as qu
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tickers = tickers if tickers is not None else qu.tickers()
    sectors = sectors if sectors is not None else qu.sectors()
    px = bars_fn(sorted(set(tickers) | {US_BENCH, UK_BENCH}), date(BT_START.year - 2, 1, 1))
    bench = {"US": px.pop(US_BENCH, []), "UK": px.pop(UK_BENCH, [])}
    st, er = fetch_fundamentals(sorted(px), statements_fn, earnings_fn)
    res = backtest(px, bench, st, er, sectors, now.date())
    doc = {"run_utc": now.isoformat(timespec="minutes"), "universe": len(tickers), "priced": len(px),
           "with_statements": sum(bool(v) for v in st.values()), "with_earnings": sum(bool(v) for v in er.values()), **res,
           "costs": "15 bps US / 60 bps London round trip per unit of turnover",
           "method": "purged quarterly walk-forward (hold buffer, equal 5% weights): prices before each rebalance, regression window t-252..t-21, "
                     "statements >= 90 days after fiscal year end, earnings after announcement",
           "caveats": ["survivorship bias: today's index members, names delisted since 2021 are missing",
                       "SUE in the backtest has no revision-breadth half (Yahoo keeps no revision history)",
                       "annual statements reach back ~5 fiscal years: early-2021 accruals coverage is partial",
                       "sectors are today's GICS classification, applied to every month"]}
    doc["data_complete"] = complete(doc)
    if not dry_run:
        p = Path(data_dir or DATA_DIR) / BACKTEST
        prev = {}
        try:
            prev = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except ValueError:
            prev = {}
        if doc["data_complete"] or not complete(prev):
            atomic_write_text(p, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
        else:
            log.warning("[WARN] alpha backtest: incomplete data, kept the previous complete run")
    return doc


def backtest_report(doc: dict) -> str:
    if doc.get("error"):
        return f"Alpha backtest: {doc['error']}"
    t = doc["periods"]["test_2024_2026"]
    return (f"Alpha backtest {doc['start']} -> {doc['end']} (quarterly): CAGR {doc['cagr_pct']}% | excess alpha "
            f"{doc['excess_alpha_pct']} pp vs {doc['benchmark']['cagr_pct']}% | IR {doc['information_ratio']} | Sortino "
            f"{doc['sortino']} | max DD {doc['max_drawdown_pct']}% (benchmark {doc['benchmark']['max_drawdown_pct']}%) | "
            f"turnover {doc['monthly_turnover_pct']}%/month ({doc.get('turnover_per_rebalance_pct')}%/quarter) | EW universe "
            f"{doc['equal_weight_universe']['cagr_pct']}% | held {doc['avg_held']} avg, {doc['avg_invested_pct']}% invested\n"
            f"  out of sample 2024-26: CAGR {t['cagr_pct']}% | excess {t['excess_alpha_pct']} pp | IR {t['information_ratio']} | "
            f"max DD {t['max_drawdown_pct']}% | data: {doc.get('priced')} priced, {doc.get('with_statements')} statements, "
            f"{doc.get('with_earnings')} earnings")
