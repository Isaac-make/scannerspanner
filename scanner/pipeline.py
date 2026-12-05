"""Candidate building (universe + discovery + manual) and evaluation."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import date, datetime, timezone
from typing import Optional

from . import gates, llm
from .config import DATA_DIR, settings, universe
from .context import Context, short_company
from .models import DATA_UNAVAILABLE_RETRY, FAIL, NO_DATA, PASS, Candidate, Evaluation, GateResult
from .sources import reddit, serpapi, trends
from .sources.ratelimit import RateLimited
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


def evaluate(cand: Candidate, ctx: Context, stop_early: bool = False, enrich: bool = True) -> Evaluation:
    ev = Evaluation(candidate=cand, as_of=ctx.as_of.isoformat() if ctx.as_of else None)
    ev.metrics["product"] = cand.product
    ev.metrics["ticker"] = cand.ticker
    ctx.rate_limited = set()  # per-candidate
    priority_ok = True  # SerpApi credits only after every PRIORITY gate passed
    for gate in gates.ORDER:
        serpapi.set_priority(priority_ok and gate.__name__ not in gates.PRIORITY_NAMES)
        try:
            res = gate(cand, ctx, ev)
        except RateLimited as exc:  # a 429 that escaped a gate: re-check later, never reject
            res = GateResult(gate.__name__, DATA_UNAVAILABLE_RETRY, f"{exc} — queued for re-check.")
        except Exception as exc:  # a crashing data source must never pass a gate
            log.exception("gate %s crashed for %s", gate.__name__, cand.product)
            res = GateResult(gate.__name__, NO_DATA, f"error: {exc.__class__.__name__}: {exc}")
        ev.gates.append(res)
        if gate.__name__ in gates.PRIORITY_NAMES and res.status != PASS:
            priority_ok = False
        # Stop at a proven failure. A rate-limited gate doesn't stop the run: the
        # remaining gates may still reject the candidate outright, which spares a retry.
        if stop_early and res.status in (FAIL, NO_DATA):
            break
    serpapi.set_priority(False)
    if enrich:
        enrich_metrics(cand, ctx, ev)
    ev.metrics["msrp_source"] = cand.msrp_source if cand.msrp else None
    if ev.needs_retry:
        log.info("%s / %s -> DATA_UNAVAILABLE_RETRY (%s)", cand.ticker, cand.product,
                 ", ".join(sorted(ctx.rate_limited)) or "rate-limited")
    return ev


def enrich_metrics(cand: Candidate, ctx: Context, ev: Evaluation) -> None:
    """Fill the card metrics that gates skipped after an early stop, from free sources
    (yfinance/SEC snapshot + Google News RSS). Never changes the verdict."""
    if not cand.ticker:
        return
    m = ev.metrics
    try:
        snap = ctx.snapshot(cand.ticker)
        if m.get("price") is None and snap.get("price") is not None:
            m["price"] = snap["price"]
        if m.get("market_cap_fmt") is None and snap.get("market_cap"):
            m["market_cap"], m["market_cap_fmt"] = snap["market_cap"], gates._fmt_money(snap["market_cap"])
        if m.get("next_earnings") is None and snap.get("next_earnings"):
            m["next_earnings"] = snap["next_earnings"]
        if m.get("revenue_yoy_pct") is None and snap.get("revenue"):
            m["revenue_yoy_pct"] = snap["revenue"].get("yoy_pct")
        if m.get("financial_news_mentions") is None:
            company = short_company(cand.company or snap.get("name"))
            fm = gates.financial_mentions(cand.product, cand.ticker, company, ctx)
            if fm is not None:
                m["financial_news_mentions"] = fm["mainstream_stories"] + len(fm["analyst_notes"])
    except Exception as exc:  # display-only: never let this break a scan
        log.info("metric enrichment for %s failed: %s", cand.ticker, exc)


def run_with_retry_queue(cands: list[Candidate], deadline: float, stop_early: bool = True
                         ) -> tuple[list[Evaluation], list[Candidate], int]:
    """Evaluate candidates; re-check rate-limited ones in smaller, cooled-down passes.

    Returns (final evaluations, candidates still rate-limited, deferred-for-time count).
    """
    import time
    rq = settings()["retry_queue"]
    results: dict[int, Evaluation] = {}
    deferred = 0
    for i, c in enumerate(cands):
        if time.time() > deadline:
            deferred += 1
            continue
        # Card metrics for rejected candidates, while there is time to spare.
        results[i] = evaluate(c, Context(), stop_early, enrich=time.time() < deadline - 240)

    for rnd in range(rq["rounds"]):
        pending = [i for i, ev in results.items() if ev.needs_retry][: rq["max_per_round"]]
        if not pending or time.time() + rq["cooldown_seconds"] > deadline:
            break
        log.info("retry queue round %d: %d candidate(s), cooling down %ss", rnd + 1, len(pending),
                 rq["cooldown_seconds"])
        time.sleep(rq["cooldown_seconds"])
        for i in pending:
            if time.time() > deadline:
                break
            ev = evaluate(cands[i], Context(), stop_early, enrich=False)  # fresh context: no cached failures
            ev.flags.append(f"retry_round_{rnd + 1}")
            results[i] = ev
    still = [cands[i] for i, ev in results.items() if ev.needs_retry]
    return [results[i] for i in sorted(results)], still, deferred


RETRY_QUEUE = DATA_DIR / "cache" / "retry_queue.json"


def load_retry_queue() -> list[Candidate]:
    """Candidates a rate limit blocked on recent runs (re-checked first)."""
    if not RETRY_QUEUE.exists():
        return []
    keep_days = settings()["retry_queue"]["carry_over_days"]
    today = datetime.now(timezone.utc).date()
    out = []
    for item in json.loads(RETRY_QUEUE.read_text(encoding="utf-8")):
        if (today - date.fromisoformat(item["first_queued"])).days <= keep_days:
            c = Candidate(**item["candidate"])
            c.notes.append(f"retry_queue since {item['first_queued']}")
            out.append(c)
    return out


def save_retry_queue(cands: list[Candidate]) -> None:
    prior = {}
    if RETRY_QUEUE.exists():
        prior = {(i["candidate"]["ticker"], i["candidate"]["product"]): i["first_queued"]
                 for i in json.loads(RETRY_QUEUE.read_text(encoding="utf-8"))}
    today = datetime.now(timezone.utc).date().isoformat()
    items = []
    for c in cands:
        d = asdict(c)
        d["notes"] = [n for n in d["notes"] if not n.startswith("retry_queue since")]
        items.append({"first_queued": prior.get((c.ticker, c.product), today), "candidate": d})
    RETRY_QUEUE.parent.mkdir(parents=True, exist_ok=True)
    RETRY_QUEUE.write_text(json.dumps(items, indent=1), encoding="utf-8")


def dedupe(cands: list[Candidate]) -> list[Candidate]:
    seen, out = set(), []
    for c in cands:
        key = (normalize(c.product), c.ticker)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out
