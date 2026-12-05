"""Candidate building (universe + discovery + manual) and evaluation."""
from __future__ import annotations

import logging
from typing import Optional

from . import gates, llm
from .config import settings, universe
from .context import Context
from .models import NO_DATA, Candidate, Evaluation, GateResult
from .sources import reddit, trends
from .sources.text import mentions_phrase, normalize

log = logging.getLogger(__name__)


def _from_company(co: dict, prod: dict, origin: str = "watchlist") -> Candidate:
    msrp = prod.get("msrp")
    return Candidate(
        product=prod["name"], ticker=co["ticker"].upper(), company=co.get("name"),
        relationship=co.get("relationship", "owner"), msrp=msrp,
        msrp_source="watchlist" if msrp else "none", retailer_urls=prod.get("retailer_urls", []) or [],
        asin_us=prod.get("asin_us"), asin_uk=prod.get("asin_uk"), origin=origin)


def universe_candidates() -> list[Candidate]:
    return [_from_company(co, p) for co in universe() for p in (co.get("products") or [])]


def match_universe(product: str) -> Optional[Candidate]:
    """Map a product name to a universe company via product or brand names."""
    norm = normalize(product)
    for co in universe():
        for p in co.get("products") or []:
            if normalize(p["name"]) == norm:
                return _from_company(co, p)
    for co in universe():
        for brand in co.get("brands") or []:
            if mentions_phrase(product, brand):
                return Candidate(product=product, ticker=co["ticker"].upper(), company=co.get("name"),
                                 relationship=co.get("relationship", "owner"), origin="watchlist")
    return None


def resolve(product: str, ticker: str | None = None, msrp: float | None = None,
            asin_us: str | None = None, retailer_urls: list[str] | None = None, origin: str = "manual"
            ) -> Candidate:
    """Build a candidate for a manually entered product (lookup / backtest)."""
    cand = match_universe(product) or Candidate(product=product, origin=origin)
    cand.product, cand.origin = product, origin
    if ticker:
        if cand.ticker and cand.ticker != ticker.upper():
            cand.relationship, cand.company = "owner", None
        cand.ticker = ticker.upper()
        if cand.relationship in ("unknown", "private"):
            cand.relationship = "owner"  # user asserted the public owner
    if not cand.ticker and llm.available():
        info = llm.resolve_product(product)
        if info:
            cand.ticker = (info.get("ticker") or "").upper() or None
            cand.company = info.get("parent_company")
            cand.relationship = info.get("relationship", "unknown")
            cand.notes.append(f"parent resolved by Claude: {info.get('parent_company')}")
            if not msrp and info.get("msrp_usd"):
                cand.msrp, cand.msrp_source = float(info["msrp_usd"]), "llm_estimate"
    if msrp:
        cand.msrp, cand.msrp_source = float(msrp), "manual"
    if asin_us:
        cand.asin_us = asin_us
    if retailer_urls:
        cand.retailer_urls = retailer_urls
    return cand


def match_brand_index(text: str, index: list[tuple[str, dict]]) -> Optional[Candidate]:
    for brand, stock in index:
        if mentions_phrase(text, brand):
            return Candidate(product=brand, ticker=stock["ticker"], company=stock.get("name"),
                             relationship="owner", origin="bottomup")
    return None


def discover(stocks: list[dict] | None = None) -> list[Candidate]:
    """Bottom-up (Trends -> Stock): trending shopping posts + rising 'sold out'-type
    queries, mapped onto any company in the full consumer universe."""
    from .market import brand_index
    index = brand_index(stocks or [])
    cfg = settings()["discovery"]
    snippets: list[str] = []
    breakouts: dict[str, set[str]] = {}
    if cfg.get("use_reddit_hot"):
        for sub in cfg["shopping_subreddits"]:
            for p in reddit.top_posts(sub, "week", 25):
                if p["score"] >= 100:
                    snippets.append(f"[r/{sub}] {p['title']}")
    if cfg.get("use_trends_rising"):
        for geo in settings()["velocity"]["geos"]:
            for seed in cfg["rising_seed_terms"]:
                for row in trends.rising_queries(seed, geo):
                    snippets.append(f"[Google rising {geo}] {row['query']}")
                    if row["breakout"]:
                        breakouts.setdefault(normalize(row["query"]), set()).add(geo)
    log.info("discovery: %d snippets", len(snippets))

    found: list[Candidate] = []
    if llm.available():
        for item in llm.extract_products(snippets):
            c = Candidate(product=item["product"], ticker=(item.get("ticker") or "").upper() or None,
                          company=item.get("parent_company"), relationship=item.get("relationship", "unknown"),
                          origin="bottomup")
            m = match_brand_index(f"{item['product']} {item.get('brand', '')}", index)
            if m and not c.ticker:
                c.ticker, c.company, c.relationship = m.ticker, m.company, "owner"
            if item.get("msrp_usd"):
                c.msrp, c.msrp_source = float(item["msrp_usd"]), "llm_estimate"
            found.append(c)
    else:  # no LLM: keep snippets that name a brand of any universe company
        for s in snippets:
            text = s.split("] ", 1)[-1]
            m = match_universe(text) or match_brand_index(text, index)
            if m:
                m.notes.append(f"seen in: {s[:120]}")
                found.append(m)
    for c in found:
        for q, geos in breakouts.items():
            if normalize(c.product) in q:
                c.notes.extend(f"breakout:{g}" for g in geos)
    return found[: cfg["max_dynamic_candidates"]]


def evaluate(cand: Candidate, ctx: Context, stop_early: bool = False) -> Evaluation:
    ev = Evaluation(candidate=cand, as_of=ctx.as_of.isoformat() if ctx.as_of else None)
    ev.metrics["product"] = cand.product
    ev.metrics["ticker"] = cand.ticker
    for gate in gates.ORDER:
        try:
            res = gate(cand, ctx, ev)
        except Exception as exc:  # a crashing data source must never pass a gate
            log.exception("gate %s crashed for %s", gate.__name__, cand.product)
            res = GateResult(gate.__name__, NO_DATA, f"error: {exc.__class__.__name__}: {exc}")
        ev.gates.append(res)
        if stop_early and not res.passed:
            break
    return ev


def dedupe(cands: list[Candidate]) -> list[Candidate]:
    seen, out = set(), []
    for c in cands:
        key = (normalize(c.product), c.ticker)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out
