"""Layer B (wholesale-only brands, and DTC brands whose store was unreadable).

1. Google Autocomplete (`complete/search?client=firefox&q=...`) as a ZERO-COST pre-screen:
   does Google already suggest "<brand> restock / sold out / where to buy ..."? It is never a
   buy trigger on its own; it only decides whether to spend a SerpApi credit.
2. SerpApi `engine=google_trends`, `date="now 7-d"`, `geo="GB"` for London `.L` listings and
   `geo="US"` otherwise. Every call goes through sources.serpapi.search, which enforces the
   persisted YYYY-MM counter (<= 3 calls/run, <= 100 calls/month) in data/state.json.
"""
from __future__ import annotations

import logging
import re
from statistics import mean
from typing import Callable, Optional

from .. import http
from ..sources import serpapi

log = logging.getLogger(__name__)

AUTOCOMPLETE = "https://www.google.com/complete/search"
DATA_MISSING, SIGNAL, WEAK, SKIPPED = "DATA_MISSING", "SIGNAL", "WEAK", "SKIPPED"
DEMAND_TERMS = ("restock", "sold out", "back in stock", "in stock", "where to buy", "out of stock",
                "dupe", "viral", "tiktok", "release date", "drop")
# Store-locator / navigational completions ("<brand> near me", "<brand> hours", "<brand> careers")
# are routine traffic, not demand: a suggestion containing any of these is ignored outright.
NAVIGATIONAL_TERMS = ("near me", "store locator", "hours", "locations", "jobs", "careers")
NAVIGATIONAL_RE = re.compile(r"\b(" + "|".join(re.escape(t) for t in NAVIGATIONAL_TERMS) + r")\b", re.I)


def navigational(suggestion: str) -> bool:
    """Pure: True for store-locator / opening-hours / jobs completions."""
    return bool(NAVIGATIONAL_RE.search(suggestion or ""))


def geo_for(ticker: str, configured: str | None = None) -> str:
    """`geo` from universe.yaml when set, else GB for London `.L` listings and US otherwise."""
    return configured or ("GB" if ticker.upper().endswith(".L") else "US")


def terms_for(company: dict) -> list[str]:
    return list(company.get("search_terms") or company.get("brands") or [company["name"]])


def autocomplete(query: str, geo: str, get: Callable = http.get) -> Optional[list[str]]:
    try:
        r = get(AUTOCOMPLETE, params={"client": "firefox", "q": query, "hl": "en", "gl": geo.lower()},
                headers={"User-Agent": http.BROWSER_UA}, timeout=10)
        data = r.json()
        return [str(s) for s in (data[1] if isinstance(data, list) and len(data) > 1 else [])]
    except Exception as exc:
        log.info("autocomplete failed for %r: %s", query, str(exc)[:100])
        return None


def prescreen(term: str, suggestions: Optional[list[str]], demand_terms=DEMAND_TERMS) -> dict:
    """Pure: which suggestions pair the brand with a buying-intent word."""
    if suggestions is None:
        return {"status": DATA_MISSING, "matched": []}
    t = term.lower()
    kept = [s for s in suggestions if not navigational(s)]
    hits = [s for s in kept if t in s.lower() and any(d in s.lower() for d in demand_terms)]
    return {"status": SIGNAL if hits else WEAK, "matched": hits, "ignored": len(suggestions) - len(kept)}


def trends_params(term: str, ticker: str, geo: str | None = None) -> dict:
    return {"engine": "google_trends", "q": term, "date": "now 7-d", "geo": geo_for(ticker, geo),
            "data_type": "TIMESERIES"}


def surge(timeline: list[dict], ratio: float = 2.0, min_recent: float = 30.0) -> dict:
    """Pure: last 24h (hourly points) vs the first three days of the 7-day window."""
    vals = []
    for p in timeline or []:
        v = ((p.get("values") or [{}])[0]).get("extracted_value")
        if isinstance(v, (int, float)):
            vals.append(float(v))
    if len(vals) < 24:
        return {"status": DATA_MISSING, "reason": "too_few_points", "ratio": None}
    n = len(vals)
    recent = mean(vals[-max(1, n // 7):])
    base = mean(vals[: max(1, (3 * n) // 7)])
    r = recent / base if base else (float("inf") if recent else 0.0)
    ok = r >= ratio and recent >= min_recent
    return {"status": SIGNAL if ok else WEAK, "ratio": round(r, 2) if r != float("inf") else "new",
            "recent": round(recent, 1), "base": round(base, 1), "reason": None}


def prescreen_company(company: dict, cfg: dict, get: Callable = http.get) -> dict:
    """Free pass: {"status" (prescreen status), "prescreen", "term", "geo", "trends": None, "reason"}."""
    geo = geo_for(company["ticker"], company.get("geo"))
    pre, term = None, None
    for t in terms_for(company)[:2]:  # brand name, then a second alias
        pre = prescreen(t, autocomplete(f"{t} ", geo, get=get), cfg.get("demand_terms") or DEMAND_TERMS)
        term = t
        if pre["status"] == SIGNAL:
            break
    return {"term": term, "geo": geo, "prescreen": pre, "trends": None, "status": pre["status"],
            "reason": "autocomplete " + pre["status"].lower()}


def trends_check(company: dict, term: str, cfg: dict) -> dict:
    """Paid pass (one SerpApi credit, if the budget allows): {"status", "trends", "reason", "spent"}."""
    ticker = company["ticker"]
    serpapi.set_priority(True)
    try:
        budget_ok = serpapi.can_spend()
        why = None if budget_ok else serpapi.why_not()
        data = serpapi.search(trends_params(term, ticker, company.get("geo")), purpose=f"trends:{ticker}:{term}") if budget_ok else None
    finally:
        serpapi.set_priority(False)
    if data is None:  # SKIPPED = no budget / no key / dry run; DATA_MISSING = the paid call failed
        return {"status": SKIPPED if not budget_ok else DATA_MISSING, "trends": None, "spent": budget_ok,
                "reason": f"serpapi: {why or 'request_failed'}"}
    tl = ((data.get("interest_over_time") or {}).get("timeline_data")) or []
    s = surge(tl, cfg.get("surge_ratio", 2.0), cfg.get("min_recent", 30))
    return {"status": s["status"], "trends": s, "reason": s.get("reason"), "spent": True}


def layer_b(company: dict, cfg: dict, get: Callable = http.get) -> dict:
    """Both passes for one company: status SIGNAL only on a trends surge."""
    out = prescreen_company(company, cfg, get=get)
    if out["status"] != SIGNAL:
        return out
    t = trends_check(company, out["term"], cfg)
    return {**out, "status": t["status"], "trends": t["trends"], "reason": t["reason"]}
