"""Full-market stock universe: every consumer-facing company on NASDAQ, NYSE
(+ NYSE American/Arca) and the London Stock Exchange (Main Market + AIM) with a
market cap in the configured band.

Primary source: Yahoo Finance's equity screener (one paged query per region,
sector + market-cap filtered server-side). US fallback: the NASDAQ.com stock
screener, which returns every NASDAQ/NYSE/AMEX listing with sector + cap.
The result is cached in data/cache/universe.json and refreshed weekly.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import http
from .config import DATA_DIR, settings, universe
from .context import short_company

log = logging.getLogger(__name__)

CACHE = DATA_DIR / "cache" / "universe.json"
US_EXCHANGES = ["NMS", "NGM", "NCM", "NYQ", "ASE", "PCX", "BTS"]
UK_EXCHANGES = ["LSE"]  # Yahoo files both Main Market and AIM under LSE (.L tickers)


def _cfg() -> dict:
    return settings()["universe"]


def _keep_industry(sector: str, industry: str) -> bool:
    cfg = _cfg()
    ind = (industry or "").strip()
    if ind in cfg["exclude_industries"]:
        return False
    if ind in cfg["include_industries"]:
        return True
    return sector in cfg["sectors"] and not cfg.get("industry_allowlist_only", True)


def _fx(currency: str) -> float:
    from .sources.fundamentals import usd_rate
    cur = (currency or "USD")
    if cur in ("GBp", "GBX"):
        cur = "GBP"
    rate = usd_rate(cur)
    return rate if rate == rate else 1.0


def _yahoo_region(region: str, exchanges: list[str]) -> list[dict]:
    import yfinance as yf
    from yfinance import EquityQuery as Q

    cfg, m = _cfg(), settings()["materiality"]
    fx = 1.0 if region == "us" else _fx("GBP")
    # Yahoo filters caps in the listing currency; widen slightly, re-filter in USD below.
    lo, hi = m["min_market_cap"] / fx * 0.9, m["max_market_cap"] / fx * 1.1

    # The screener response carries no sector/industry, so query one industry at a
    # time and tag rows from the query. Yahoo spells some with an em dash
    # ("Beverages—Brewers"); match config names dash-insensitively.
    valid = Q("eq", ["region", region]).valid_values.get("industry", {})
    yahoo_names = {_dashless(ind): (sector, ind) for sector, inds in valid.items() for ind in inds}
    targets = [yahoo_names[_dashless(i)] for i in cfg["include_industries"] if _dashless(i) in yahoo_names]
    missing = [i for i in cfg["include_industries"] if _dashless(i) not in yahoo_names]
    if missing:
        log.warning("unknown Yahoo industries in settings: %s", missing)

    out = []
    for sector, industry in targets:
        clauses = [Q("eq", ["region", region]), Q("is-in", ["exchange", *exchanges]),
                   Q("eq", ["industry", industry])]
        if region == "us":
            # Server-side cap filtering is only reliable in USD; UK lists are small,
            # so they are fetched whole and filtered in USD below.
            clauses.append(Q("btwn", ["intradaymarketcap", lo, hi]))
        query = Q("and", clauses)
        offset = 0
        while True:
            try:
                res = yf.screen(query, offset=offset, size=250, sortField="intradaymarketcap", sortAsc=False)
            except Exception as exc:
                log.warning("Yahoo screener %s/%s offset %d failed: %s", region, industry, offset, exc)
                break
            quotes = res.get("quotes", []) if isinstance(res, dict) else []
            for q in quotes:
                sym, cap = q.get("symbol"), q.get("marketCap")
                if sym and cap:
                    out.append({"ticker": sym, "name": q.get("longName") or q.get("shortName") or sym,
                                "exchange": q.get("exchange"), "region": region.upper(), "sector": sector,
                                "industry": _dashless(industry), "market_cap_usd": float(cap) * fx})
            offset += len(quotes)
            if not quotes or offset >= int(res.get("total", 0)):
                break
            time.sleep(0.7)
        time.sleep(0.5)
    return out


def _dashless(s: str) -> str:
    return " ".join(s.replace("—", " - ").replace("–", " - ").replace("-", " - ").split())


def _nasdaq_us() -> list[dict]:
    """Fallback: NASDAQ.com screener (all NASDAQ/NYSE/AMEX stocks)."""
    try:
        data = http.get("https://api.nasdaq.com/api/screener/stocks",
                        params={"tableonly": "true", "limit": 10000, "download": "true"},
                        headers={"User-Agent": http.BROWSER_UA, "Accept": "application/json"}, timeout=60).json()
    except Exception as exc:
        log.warning("NASDAQ screener failed: %s", exc)
        return []
    # NASDAQ uses GICS-style sectors; map to the Yahoo-style config names.
    sector_map = {"Consumer Discretionary": "Consumer Cyclical", "Consumer Staples": "Consumer Defensive"}
    out = []
    for r in (data.get("data", {}) or {}).get("rows", []) or []:
        try:
            cap = float(str(r.get("marketCap") or "0").replace(",", "") or 0)
        except ValueError:
            continue
        sector = sector_map.get(r.get("sector", ""), r.get("sector", ""))
        if sector not in _cfg()["sectors"] or "^" in r["symbol"] or "/" in r["symbol"]:
            continue
        out.append({"ticker": r["symbol"].strip(), "name": r.get("name", ""), "exchange": "US",
                    "region": "US", "sector": sector, "industry": r.get("industry", ""),
                    "market_cap_usd": cap})
    return out


def build_universe() -> list[dict]:
    m = settings()["materiality"]
    stocks = _yahoo_region("us", US_EXCHANGES)
    if len(stocks) < 100:
        log.warning("Yahoo US screener returned %d rows; using NASDAQ fallback", len(stocks))
        stocks = _nasdaq_us()
    if _cfg().get("include_uk", True):
        stocks += _yahoo_region("gb", UK_EXCHANGES)
    # strict USD band
    stocks = [s for s in stocks if m["min_market_cap"] < s["market_cap_usd"] < m["max_market_cap"]]
    # curated brand map always included (its gates re-check caps live)
    known = {s["ticker"] for s in stocks}
    for co in universe():
        if co["ticker"] not in known:
            stocks.append({"ticker": co["ticker"], "name": co.get("name", co["ticker"]), "exchange": "?",
                           "region": "US", "sector": "", "industry": "", "market_cap_usd": None,
                           "curated_only": True})
    for s in stocks:
        s["brands"] = brand_terms(s)
    return stocks


def _band() -> list:
    m = settings()["materiality"]
    return [m["min_market_cap"], m["max_market_cap"], sorted(_cfg()["include_industries"])]


def load_universe(force: bool = False) -> list[dict]:
    if CACHE.exists() and not force:
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cached["built"])
        # Rebuild early if the cap band or industry list changed in settings.yaml.
        if age < timedelta(days=_cfg()["refresh_days"]) and cached.get("stocks") and cached.get("band") == _band():
            return cached["stocks"]
    stocks = build_universe()
    if stocks:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({"built": datetime.now(timezone.utc).isoformat(), "count": len(stocks),
                                     "band": _band(), "stocks": stocks}, indent=1), encoding="utf-8")
    elif CACHE.exists():  # network failure: fall back to stale cache rather than nothing
        return json.loads(CACHE.read_text(encoding="utf-8"))["stocks"]
    return stocks


# ---------------------------------------------------------------------------
# Brand terms for each company (used by bottom-up matching & top-down trends)
# ---------------------------------------------------------------------------
BRANDS_CACHE = DATA_DIR / "cache" / "brands.json"


def _brand_cache() -> dict[str, list[str]]:
    if BRANDS_CACHE.exists():
        return json.loads(BRANDS_CACHE.read_text(encoding="utf-8"))
    return {}


def brand_terms(stock: dict) -> list[str]:
    terms: list[str] = []
    for co in universe():
        if co["ticker"] == stock["ticker"]:
            terms += co.get("brands") or []
            terms += [p["name"] for p in co.get("products") or []]
    terms += _brand_cache().get(stock["ticker"], [])
    name = short_company(stock.get("name"))
    if name and len(name) >= 3:
        terms.append(name)
    seen, out = set(), []
    for t in terms:
        k = t.lower().strip()
        if k and k not in seen and len(k) >= 3:
            seen.add(k)
            out.append(t.strip())
    return out[:6]


def enrich_brands_with_llm(stocks: list[dict], batch: int = 60) -> int:
    """Optional, monthly: ask Claude for each company's flagship consumer brands."""
    from . import llm
    if not llm.available():
        return 0
    cache = _brand_cache()
    todo = [s for s in stocks if s["ticker"] not in cache]
    added = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        res = llm.flagship_brands([(s["ticker"], s["name"]) for s in chunk])
        for t, brands in res.items():
            cache[t] = brands[:5]
            added += 1
    BRANDS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    BRANDS_CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    return added


def brand_index(stocks: list[dict]) -> list[tuple[str, dict]]:
    """[(brand term, stock)] sorted longest-first so specific brands win."""
    idx = [(b, s) for s in stocks for b in s.get("brands") or brand_terms(s)]
    return sorted(idx, key=lambda x: -len(x[0]))


def summary(stocks: list[dict]) -> dict[str, Any]:
    by_region: dict[str, int] = {}
    for s in stocks:
        by_region[s["region"]] = by_region.get(s["region"], 0) + 1
    return {"total": len(stocks), **by_region}
