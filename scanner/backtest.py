"""Point-in-time backtest: would the rules have fired on a past date, and what
happened to the stock afterwards?

No look-ahead: every gate sees only data dated on/before --as-of-date
(Google Trends window ends at as-of, news queries use before:, SEC facts are
filtered by filing date). Forward returns are computed AFTER the verdict.
Sources with no history (live eBay asks, Reddit search, retailer pages) are
reported as "not available historically" instead of being faked.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from .context import Context
from .pipeline import evaluate, resolve
from .sources import fundamentals

SAMPLES = [
    {"label": "Crocs / HEYDUDE (Sep 2026)", "ticker": "CROX", "product": "HEYDUDE", "as_of": "2026-09-25"},
    {"label": "e.l.f. Beauty / Halo Glow (Sep 2022)", "ticker": "ELF", "product": "Halo Glow",
     "as_of": "2022-09-20"},
    {"label": "Lululemon / Everywhere Belt Bag (Jul 2022)", "ticker": "LULU",
     "product": "Everywhere Belt Bag", "as_of": "2022-07-15"},
    {"label": "Funko / Pop! Mystery (Dec 2026)", "ticker": "FNKO", "product": "Pop! Mystery",
     "as_of": "2026-12-05"},
]


def forward_returns(ticker: str, as_of: date, horizons=(30, 60, 90)) -> dict:
    df = fundamentals.price_history(ticker, as_of - timedelta(days=10), as_of + timedelta(days=max(horizons) + 5))
    if df is None or df.empty:
        return {"error": "no price history"}
    before = df[[d <= as_of for d in df.index]]
    if before.empty:
        return {"error": "no price on/before as-of date"}
    base_day, base = before.index[-1], float(before["Close"].iloc[-1])
    last_day = df.index[-1]
    out: dict = {"entry_date": base_day.isoformat(), "entry_price": round(base, 2), "horizons": {}}
    for h in horizons:
        end = as_of + timedelta(days=h)
        window = df[[as_of < d <= end for d in df.index]]
        if last_day < end:
            out["horizons"][f"{h}d"] = {"status": "pending",
                                        "note": f"{end} is in the future; partial data to {last_day}"}
            if window.empty:
                continue
        if window.empty:
            continue
        out["horizons"][f"{h}d"] = {
            **out["horizons"].get(f"{h}d", {}),
            "return_pct": round((float(window["Close"].iloc[-1]) / base - 1) * 100, 1),
            "peak_gain_pct": round((float(window["High"].max()) / base - 1) * 100, 1),
            "max_drawdown_pct": round((float(window["Low"].min()) / base - 1) * 100, 1),
            "through": window.index[-1].isoformat(),
        }
    nxt = fundamentals.next_earnings(ticker, as_of)
    if nxt:
        after = df[[d > nxt for d in df.index]]  # first close after the report = market reaction
        out["next_earnings"] = nxt.isoformat()
        if not after.empty:
            out["return_at_earnings_pct"] = round((float(after["Close"].iloc[0]) / base - 1) * 100, 1)
            out["earnings_reaction_close_date"] = after.index[0].isoformat()
        else:
            out["return_at_earnings_pct"] = None
    return out


def run(ticker: str, product: str, as_of: date, msrp: Optional[float] = None,
        asin_us: Optional[str] = None) -> dict:
    cand = resolve(product, ticker=ticker, msrp=msrp, asin_us=asin_us, origin="backtest")
    ctx = Context(as_of=as_of)
    ev = evaluate(cand, ctx, stop_early=False)
    return {"evaluation": ev, "forward": forward_returns(cand.ticker, as_of)}


def run_samples() -> list[dict]:
    results = []
    for s in SAMPLES:
        r = run(s["ticker"], s["product"], date.fromisoformat(s["as_of"]))
        r["label"] = s["label"]
        results.append(r)
    return results
