"""Point-in-time fundamentals.

* Prices / earnings calendar / profile: yfinance
* Revenue history + shares outstanding: SEC EDGAR XBRL "companyfacts" (free,
  no key). Every SEC fact carries the date it was FILED, so a backtest only
  ever sees numbers that were public on the as-of date (no look-ahead).
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Optional

from .. import http
from ..config import env

log = logging.getLogger(__name__)

US_EXCHANGES = {"NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS", "NYS", "NAS", "NASDAQ", "NYSE"}
REVENUE_TAGS = [
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueGoodsNet",
]
# Matches companies that COLLECT royalties (brand-management / licensing shells),
# not companies that pay royalties to license someone else's IP.
LICENSING_RE = re.compile(r"\b(royalty (revenue|income)|licensing (revenue|income)|brand management company|"
                          r"brand licensing (company|business|platform)|licenses (its|our) brands? to|"
                          r"earns? royalties|receives? royalties)\b", re.I)


def _sec_headers() -> dict:
    ua = env("SEC_USER_AGENT") or "SocialArbitrageScanner/1.0 scanner-bot@example.com"
    return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}


@lru_cache(maxsize=1)
def _cik_map() -> dict[str, int]:
    from ..commerce.sec_revenue import LIMITER  # one process-wide SEC limiter (< 8 requests/s)
    try:
        LIMITER.wait()
        data = http.get("https://www.sec.gov/files/company_tickers.json", headers=_sec_headers()).json()
        return {row["ticker"].upper(): int(row["cik_str"]) for row in data.values()}
    except Exception as exc:
        log.warning("SEC ticker map failed: %s", exc)
        return {}


@lru_cache(maxsize=64)
def _company_facts(ticker: str) -> Optional[dict]:
    cik = _cik_map().get(ticker.upper())
    if not cik:
        return None
    from ..commerce.sec_revenue import LIMITER
    try:
        LIMITER.wait()
        return http.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
                        headers=_sec_headers(), timeout=40).json()
    except Exception as exc:
        log.warning("SEC companyfacts failed for %s: %s", ticker, exc)
        return None


def _d(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def revenue_yoy_sec(ticker: str, as_of: date) -> Optional[dict]:
    """Latest reported period (filed <= as_of) vs. the same period a year earlier."""
    facts = _company_facts(ticker)
    if not facts:
        return None
    gaap = facts.get("facts", {}).get("us-gaap", {})
    best: Optional[dict] = None
    for tag in REVENUE_TAGS:
        units = gaap.get(tag, {}).get("units", {}).get("USD", [])
        rows = []
        for r in units:
            if r.get("form") not in ("10-Q", "10-K", "10-Q/A", "10-K/A") or "start" not in r:
                continue
            filed, start, end = _d(r["filed"]), _d(r["start"]), _d(r["end"])
            if filed > as_of:
                continue
            days = (end - start).days
            kind = "Q" if 80 <= days <= 100 else "FY" if 350 <= days <= 380 else None
            if kind:
                rows.append({"kind": kind, "start": start, "end": end, "filed": filed, "val": float(r["val"])})
        if not rows:
            continue
        latest_end = max(r["end"] for r in rows)
        for kind in ("Q", "FY"):
            cur = [r for r in rows if r["kind"] == kind and r["end"] == latest_end]
            if not cur:
                continue
            c = max(cur, key=lambda r: r["filed"])
            prior = [r for r in rows if r["kind"] == kind and abs((c["end"] - r["end"]).days - 365) <= 20]
            if not prior:
                continue
            p = max(prior, key=lambda r: r["filed"])
            if p["val"] <= 0:
                continue
            cand = {
                "source": f"SEC {tag}",
                "period": f"{kind} ending {c['end']}",
                "revenue": c["val"],
                "prior_revenue": p["val"],
                "yoy_pct": round((c["val"] / p["val"] - 1) * 100, 1),
                "filed": c["filed"].isoformat(),
            }
            if best is None or c["end"] > _d(best["period"].split()[-1]):
                best = cand
            break
    return best


def shares_outstanding_sec(ticker: str, as_of: date) -> Optional[float]:
    facts = _company_facts(ticker)
    if not facts:
        return None
    rows = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {}) \
        .get("units", {}).get("shares", [])
    rows = [r for r in rows if _d(r["filed"]) <= as_of]
    if not rows:
        return None
    # A company with several share classes reports one row per class for the same date.
    latest = max(r["end"] for r in rows)
    total = sum(float(r["val"]) for r in rows if r["end"] == latest
                and r["filed"] == max(x["filed"] for x in rows if x["end"] == latest))
    return total or None


# ---------------------------------------------------------------------------
# yfinance helpers
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _ticker(sym: str):
    import yfinance as yf
    return yf.Ticker(sym)


@lru_cache(maxsize=64)
def profile(sym: str) -> dict:
    try:
        return _ticker(sym).info or {}
    except Exception as exc:
        log.warning("yfinance info failed for %s: %s", sym, exc)
        return {}


def price_history(sym: str, start: date, end: date):
    """Daily OHLC dataframe (index = date) between start and end inclusive."""
    try:
        df = _ticker(sym).history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                                  auto_adjust=False)
        if df is None or df.empty:
            return None
        df.index = [ts.date() for ts in df.index]
        return df
    except Exception as exc:
        log.warning("price history failed for %s: %s", sym, exc)
        return None


def close_on_or_before(sym: str, day: date) -> Optional[tuple[date, float]]:
    df = price_history(sym, day - timedelta(days=10), day)
    if df is None or df.empty:
        return None
    return df.index[-1], float(df["Close"].iloc[-1])


def shares_history_yf(sym: str, as_of: date) -> Optional[float]:
    """Shares outstanding as reported on/before as_of (covers non-SEC filers, e.g. LSE)."""
    try:
        s = _ticker(sym).get_shares_full(start=(as_of - timedelta(days=200)).isoformat(),
                                         end=(as_of + timedelta(days=1)).isoformat())
        if s is None or len(s) == 0:
            return None
        s = s[[ts.date() <= as_of for ts in s.index]]
        return float(s.iloc[-1]) if len(s) else None
    except Exception as exc:
        log.info("share history failed for %s: %s", sym, exc)
        return None


def earnings_dates(sym: str) -> Optional[list[date]]:
    dates: set[date] = set()
    t = _ticker(sym)
    try:
        df = t.get_earnings_dates(limit=60)
        if df is not None and not df.empty:
            dates.update(ts.date() for ts in df.index)
    except Exception as exc:
        log.info("get_earnings_dates failed for %s: %s", sym, exc)
    try:
        cal = t.calendar or {}
        for d in cal.get("Earnings Date", []) or []:
            dates.add(d if isinstance(d, date) else d.date())
    except Exception as exc:
        log.info("calendar failed for %s: %s", sym, exc)
    return sorted(dates) if dates else None


def next_earnings(sym: str, after: date) -> Optional[date]:
    ds = earnings_dates(sym)
    if not ds:
        return None
    future = [d for d in ds if d > after]
    return future[0] if future else None


def usd_rate(currency: str) -> float:
    if not currency or currency.upper() == "USD":
        return 1.0
    try:
        df = _ticker(f"{currency.upper()}USD=X").history(period="5d")
        return float(df["Close"].iloc[-1])
    except Exception as exc:
        log.warning("[WARN] FX rate %sUSD unavailable: %s", currency.upper(), str(exc)[:100])
        return float("nan")


def snapshot(sym: str, as_of: Optional[date] = None) -> dict[str, Any]:
    """Everything the materiality gate needs, as of a date (None = live)."""
    live = as_of is None
    day = as_of or date.today()
    info = profile(sym)
    out: dict[str, Any] = {
        "ticker": sym.upper(),
        "name": info.get("longName") or info.get("shortName"),
        "quote_type": info.get("quoteType"),
        "exchange": info.get("exchange"),
        "currency": info.get("currency") or "USD",
        "industry": info.get("industry"),
        "sector": info.get("sector"),
        "business_summary": (info.get("longBusinessSummary") or "")[:1500],
    }

    px = close_on_or_before(sym, day)
    out["price"] = round(px[1], 2) if px else None
    out["price_date"] = px[0].isoformat() if px else None

    # LSE prices are quoted in pence (GBp); market caps are in pounds.
    pence = out["currency"] in ("GBp", "GBX")
    fx = usd_rate("GBP" if pence else out["currency"])
    px_major = (out["price"] / 100 if pence else out["price"]) if out["price"] else None
    shares = shares_outstanding_sec(sym, day)
    out["shares_source"] = "SEC" if shares else None
    if not shares:
        shares = shares_history_yf(sym, day)
        out["shares_source"] = "yfinance history" if shares else None
    if not shares and live:
        shares = info.get("sharesOutstanding")
        out["shares_source"] = "yfinance" if shares else None
    if live and info.get("marketCap"):
        out["market_cap"] = float(info["marketCap"]) * fx
        out["market_cap_source"] = "yfinance"
    elif shares and px_major:
        out["market_cap"] = shares * px_major * fx
        out["market_cap_source"] = f"price x shares ({out['shares_source']})"
    else:
        out["market_cap"] = None

    rev = revenue_yoy_sec(sym, day)
    if rev:
        out["revenue"] = rev
    elif live and info.get("revenueGrowth") is not None:
        out["revenue"] = {"source": "yfinance revenueGrowth (MRQ YoY)",
                          "yoy_pct": round(float(info["revenueGrowth"]) * 100, 1)}
    else:
        out["revenue"] = None

    out["next_earnings"] = (n.isoformat() if (n := next_earnings(sym, day)) else None)
    out["licensing_flag"] = bool(LICENSING_RE.search(out["business_summary"]))
    return out
