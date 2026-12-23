"""Inverse-variance, sector-neutral alpha portfolio (scanner/quant/alpha_model.py scores it).

Selection: the highest Alpha_Score names with Alpha_Score >= +0.85, best first, at most 20, at most 3
per GICS sector (15% of 20), and a pairwise correlation of daily regression residuals < 0.45 with
every name already picked (two stocks with the same idiosyncratic driver count once).

Glitch filter: a stock whose annualised idiosyncratic volatility is above 80% (a bad price or split tick,
e.g. 199%) is never scored or held (alpha_model.IDIO_VOL_MAX).

Weights: equal, 5.0% each (£2,500 on the £50,000 account), 20 holdings = fully invested. Inverse-variance
weighting was dropped: it piled capital into the slowest names (utilities) rather than the best alpha.

Rebalance: quarterly (first session of January, April, July, October) with a hold buffer: a holding is
kept while its Alpha_Score stays >= +0.40 (still inside the sector cap); only the freed slots are refilled
from new names at >= +0.85, which cuts turnover by roughly two thirds against a monthly full rebuild.

Overlays (shown, not traded on): index membership (S&P 500 / FTSE 100, config/qvm_universe.yaml)
and any open catalyst trade on the same ticker from COMMERCE, MATERIAL_8K, PEAD, INSIDER or UK_RNS
(data/open_trades.json), so a factor pick that also has an event behind it is visible.

Live: `python -m scanner watch-alpha` (weekly, alpha.yml, Sunday 18:00 UTC) rescores the universe and
rebalances once a calendar quarter (or with --rebalance); `--mark-only` (after the 22:45 UTC
scorecard) prices the holdings' total return since selection (Adj Close). Writes data/alpha_portfolio.json
and data/alpha_ledger.csv. Paper only: never pushes, never trades.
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

N_HOLDINGS, MAX_PER_SECTOR, CORR_MAX = 20, 3, 0.45
W_EQ = 0.05
HOLD_MIN = 0.40
ACCOUNT_GBP = 50_000.0
CATALYST_ENGINES = ("COMMERCE", "MATERIAL_8K", "PEAD", "INSIDER", "UK_RNS")
PORTFOLIO, LEDGER = "alpha_portfolio.json", "alpha_ledger.csv"
LEDGER_FIELDS = ["date", "run_utc", "ticker", "action", "alpha_score", "z_resid_mom", "z_sue", "z_accruals",
                 "weight_pct", "gbp", "price", "sector"]


def select(rows: list[dict], resid: dict, sectors: dict, n: int = N_HOLDINGS, max_per_sector: int = MAX_PER_SECTOR,
           corr_max: float = CORR_MAX, held=(), hold_min: float = HOLD_MIN) -> list[str]:
    """Pure: the holdings after a rebalance. First the hold buffer: current holdings (`held`) still
    scored at Alpha_Score >= hold_min (and not a volatility glitch) are kept, best first, under the sector
    cap. Then a greedy pick over rows (best first, qualified only) fills the free slots under the sector
    and residual-correlation limits. resid {ticker: 1-D residual array on a common window}."""
    picked, per = [], {}
    by = {r["ticker"]: r for r in rows}
    keep = sorted((t for t in held if t in by and t in resid and not by[t].get("glitch")
                   and (by[t].get("alpha_score") or -9) >= hold_min), key=lambda t: (-by[t]["alpha_score"], t))
    for t in keep:
        s = sectors.get(t) or by[t].get("sector") or "Unknown"
        if len(picked) < n and per.get(s, 0) < max_per_sector:
            picked.append(t)
            per[s] = per.get(s, 0) + 1
    for r in rows:
        if len(picked) >= n:
            break
        t = r["ticker"]
        if not r.get("qualified") or t not in resid or t in picked:
            continue
        s = sectors.get(t) or r.get("sector") or "Unknown"
        if per.get(s, 0) >= max_per_sector:
            continue
        ok = True
        for p in picked:
            a, b = resid[t], resid[p]
            k = min(len(a), len(b))
            if k > 20:
                c = float(np.corrcoef(a[-k:], b[-k:])[0, 1])
                if math.isfinite(c) and c >= corr_max:
                    ok = False
                    break
        if ok:
            picked.append(t)
            per[s] = per.get(s, 0) + 1
    return picked


def equal_weights(picks: list[str], w: float = W_EQ) -> dict:
    """Pure: 5.0% (GBP 2,500 on GBP 50,000) per holding; 20 holdings = fully invested."""
    return {t: w for t in picks}


def catalysts_by_ticker(data_dir=None) -> dict:
    """{ticker: [engines]} with an open / pending trade in data/open_trades.json."""
    p = Path(data_dir or DATA_DIR) / "open_trades.json"
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict = {}
    for t in doc.get("trades") or []:
        if t.get("engine") in CATALYST_ENGINES and t.get("ticker"):
            out.setdefault(t["ticker"], [])
            if t["engine"] not in out[t["ticker"]]:
                out[t["ticker"]].append(t["engine"])
    return out


def total_return_pct(closes: list[tuple[date, float]], since: Optional[str]) -> Optional[float]:
    """Pure: Adj Close on/before `since` -> last Adj Close, % (dividends reinvested)."""
    if not closes or not since:
        return None
    d0 = date.fromisoformat(str(since)[:10])
    base = None
    for d, c in sorted(closes):
        if d > d0:
            break
        base = c
    return round((sorted(closes)[-1][1] / base - 1) * 100, 2) if base else None


def load(data_dir=None) -> dict:
    p = Path(data_dir or DATA_DIR) / PORTFOLIO
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def quarter(d: date) -> tuple[int, int]:
    return d.year, (d.month - 1) // 3


def due(doc: dict, today: date, force: bool = False) -> bool:
    """A rebalance once per calendar quarter."""
    if force or not doc.get("rebalanced_utc"):
        return True
    return quarter(date.fromisoformat(str(doc["rebalanced_utc"])[:10])) != quarter(today)


def next_quarter(today: date) -> date:
    y, q = quarter(today)
    return date(y + (q == 3), 1 + 3 * ((q + 1) % 4), 1)


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, force_rebalance: bool = False,
        tickers: Optional[list[str]] = None, sectors: Optional[dict] = None, bars_fn: Optional[Callable] = None,
        statements_fn: Optional[Callable] = None, earnings_fn: Optional[Callable] = None,
        revisions_fn: Optional[Callable] = None) -> dict:
    import concurrent.futures as cf
    from .. import csvlog
    from ..state import atomic_write_text
    from . import alpha_model as am, universe as qu
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today, d = now.date(), Path(data_dir or DATA_DIR)
    tickers = tickers if tickers is not None else qu.tickers()
    sectors = sectors if sectors is not None else qu.sectors()
    try:
        index = {c["ticker"]: c.get("index") for c in qu.companies()}
    except Exception:
        index = {}
    px = (bars_fn or am.bars)(sorted(set(tickers) | {am.US_BENCH, am.UK_BENCH}), today - timedelta(days=420))
    bench = {"US": px.pop(am.US_BENCH, []), "UK": px.pop(am.UK_BENCH, [])}
    P = am.Panel(px, bench)
    res = P.residuals_at(len(P.cal))           # the window ends 21 sessions before the next session
    st, er = am.fetch_fundamentals(sorted(res), statements_fn or am.statements, earnings_fn or am.earnings)
    rf = revisions_fn or am.revision_breadth
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        rev = dict(zip(sorted(res), ex.map(rf, sorted(res))))
    nxt = today + timedelta(days=1)
    sue = {t: am.sue_at(er.get(t) or [], nxt) for t in res}
    acc = {t: am.accruals_at(st.get(t) or [], nxt) for t in res}
    rows = am.factor_scores(res, sue, acc, sectors, rev)
    prev = load(d)
    cats = catalysts_by_ticker(d)
    by = {r["ticker"]: r for r in rows}
    rebalance = due(prev, today, force_rebalance)
    if rebalance:
        old = {h["ticker"]: h for h in prev.get("holdings") or []}
        picks = select(rows, {t: r["resid"] for t, r in res.items()}, sectors, held=list(old))
        w = equal_weights(picks)
        holdings = []
        for t in sorted(w, key=lambda x: (-by[x]["alpha_score"], x)):
            o = old.get(t) or {}
            holdings.append({**{k: by[t][k] for k in ("ticker", "sector", "alpha_score", "z_resid_mom", "z_sue", "z_accruals",
                                                      "resid_ir", "beta", "idio_vol_pct", "sue", "revision_breadth", "accruals")},
                             "weight_pct": round(w[t] * 100, 2), "gbp": round(w[t] * ACCOUNT_GBP, 2),
                             "entry_date": o.get("entry_date") or (px[t][-1][0].isoformat() if px.get(t) else today.isoformat()),
                             "entry_price": o.get("entry_price") or (px[t][-1][1] if px.get(t) else None)})
        rebalanced_utc = now.isoformat(timespec="minutes")
    else:
        holdings = [{**h, **{k: by[h["ticker"]][k] for k in ("alpha_score", "z_resid_mom", "z_sue", "z_accruals")
                             if h["ticker"] in by}} for h in prev.get("holdings") or []]
        rebalanced_utc = prev.get("rebalanced_utc")
    for h in holdings:
        h["return_pct"] = total_return_pct(px.get(h["ticker"]) or [], h.get("entry_date"))
        h["last_price"] = (px.get(h["ticker"]) or [[None, None]])[-1][1]
        h["index"] = index.get(h["ticker"])
        h["catalysts"] = cats.get(h["ticker"], [])
    doc = {"run_utc": now.isoformat(timespec="minutes"), "rebalanced_utc": rebalanced_utc,
           "next_rebalance": next_quarter(today).isoformat(), "rebalance": "quarterly, hold buffer Alpha >= +0.40",
           "universe": len(tickers), "scored": len(rows), "qualified": sum(r["qualified"] for r in rows),
           "alpha_min": am.ALPHA_MIN, "alpha_min_no_sue": am.ALPHA_MIN_NO_SUE, "weights": {"resid_mom": am.W_MOM, "sue": am.W_SUE, "accruals": am.W_ACC},
           "limits": {"holdings": N_HOLDINGS, "max_per_sector": MAX_PER_SECTOR, "corr_max": CORR_MAX,
                      "weight_pct": W_EQ * 100, "hold_min": HOLD_MIN, "idio_vol_max_pct": am.IDIO_VOL_MAX * 100},
           "glitches": [r["ticker"] for r in rows if r.get("glitch")],
           "invested_pct": round(sum(h["weight_pct"] for h in holdings), 2), "account_gbp": ACCOUNT_GBP,
           "coverage": {"resid_mom": len(res), "sue": sum(v is not None for v in sue.values()),
                        "accruals": sum(v is not None for v in acc.values()),
                        "revisions": sum(v is not None for v in rev.values())},
           "holdings": holdings,
           "top_unheld": [{k: r[k] for k in ("ticker", "sector", "alpha_score", "z_resid_mom", "z_sue", "z_accruals")}
                          for r in rows if r["ticker"] not in {h["ticker"] for h in holdings}][:10]}
    written = []
    if not dry_run:
        atomic_write_text(d / PORTFOLIO, json.dumps(doc, indent=1, ensure_ascii=False, default=str, allow_nan=False) + "\n")
        written.append(PORTFOLIO)
        if rebalance:
            old_t = {h["ticker"] for h in prev.get("holdings") or []}
            new_t = {h["ticker"] for h in holdings}
            led = [{"date": today.isoformat(), "run_utc": doc["run_utc"], "ticker": h["ticker"],
                    "action": "HOLD" if h["ticker"] in old_t else "BUY", "alpha_score": h["alpha_score"],
                    "z_resid_mom": h["z_resid_mom"], "z_sue": h["z_sue"], "z_accruals": h["z_accruals"],
                    "weight_pct": h["weight_pct"], "gbp": h["gbp"], "price": h["last_price"], "sector": h["sector"]}
                   for h in holdings]
            led += [{"date": today.isoformat(), "run_utc": doc["run_utc"], "ticker": t, "action": "SELL"} for t in sorted(old_t - new_t)]
            lp = d / LEDGER
            atomic_write_text(lp, csvlog.append_text(lp.read_text(encoding="utf-8") if lp.exists() else "", led, LEDGER_FIELDS))
            written.append(LEDGER)
    return {"doc": doc, "rebalanced": rebalance, "written": written}


def mark(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, bars_fn: Optional[Callable] = None) -> dict:
    """Total return since selection for every holding (no re-scoring)."""
    from ..state import atomic_write_text
    from . import alpha_model as am
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    doc = load(d)
    hs = doc.get("holdings") or []
    if not hs:
        return {"doc": doc, "written": []}
    first = min(date.fromisoformat(str(h.get("entry_date") or now.date())[:10]) for h in hs)
    px = (bars_fn or am.bars)([h["ticker"] for h in hs], first - timedelta(days=10))
    cats = catalysts_by_ticker(d)
    for h in hs:
        c = px.get(h["ticker"]) or []
        if c:
            h["return_pct"], h["last_price"] = total_return_pct(c, h.get("entry_date")), c[-1][1]
        h["catalysts"] = cats.get(h["ticker"], [])
    doc = {**doc, "marked_utc": now.isoformat(timespec="minutes"), "holdings": hs}
    if not dry_run:
        atomic_write_text(d / PORTFOLIO, json.dumps(doc, indent=1, ensure_ascii=False, default=str) + "\n")
    return {"doc": doc, "written": [] if dry_run else [PORTFOLIO]}


def digest_line(doc: dict, now: datetime) -> Optional[str]:
    """One digest line on the evening of a quarterly rebalance."""
    if not doc or not doc.get("rebalanced_utc") or str(doc["rebalanced_utc"])[:10] != now.date().isoformat():
        return None
    hs = doc.get("holdings") or []
    return (f"Alpha portfolio rebalanced: {len(hs)} names, {doc.get('invested_pct')}% invested; top "
            + ", ".join(f"{h['ticker']} {h['weight_pct']}%" for h in hs[:3]))


def report(out: dict) -> str:
    doc = out["doc"]
    lines = [f"Alpha portfolio {doc['run_utc']}: {doc['qualified']} of {doc['scored']} scored qualify (alpha >= "
             f"{doc['alpha_min']}) | {len(doc['holdings'])} held, {doc['invested_pct']}% invested | "
             f"{'rebalanced' if out['rebalanced'] else 'not due'} | coverage {doc['coverage']}"]
    for h in doc["holdings"]:
        lines.append(f"  {h['ticker']:8} {str(h.get('sector'))[:22]:22} alpha {h['alpha_score']:+.2f} (mom {h['z_resid_mom']}, "
                     f"sue {h['z_sue']}, acc {h['z_accruals']}) | {h['weight_pct']}% £{h['gbp']:,.0f} | idio vol "
                     f"{h.get('idio_vol_pct')}% | {h.get('return_pct')}%" + (f" | catalysts {h['catalysts']}" if h.get("catalysts") else ""))
    return "\n".join(lines)
