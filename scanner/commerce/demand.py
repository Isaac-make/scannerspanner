"""Layer B, free and unbounded: every WHOLESALE_ONLY ticker (and every SHOPIFY ticker whose
store was unreadable) is evaluated on EVERY run from zero-cost sources. Nothing waits for a
paid credit.

  autocomplete  Google Autocomplete (`complete/search?client=firefox`): does Google already
                suggest "<brand> restock / sold out / where to buy ..."?
  news          Google News RSS, last `news_days` days: unique publishers whose headline pairs
                the brand with sold-out / restock / shortage / viral language (and recall /
                delay headlines, which reject).
  social        Bluesky public search (every ticker) + YouTube search (only once another free
                source has hit: YouTube costs 100 quota units a call): unique authors.

A ticker is DISCOVERED when >= `min_sources` of the three agree (SEARCH_SURGE if autocomplete is
one of them, SPILLOVER otherwise). Recall / delay chatter from news or social rejects it. The
discovered name then takes the usual free gates (Wall Street lag, revenue scale) and becomes
WATCH. SerpApi Google Trends is NOT part of this: it only enriches WATCH finalists afterwards.
"""
from __future__ import annotations

import logging
import re
from typing import Callable, Optional

from ..sources import news as news_src
from . import search, social

log = logging.getLogger(__name__)

SIGNAL, WEAK, NEGATIVE, DATA_MISSING = "SIGNAL", "WEAK", "NEGATIVE", "DATA_MISSING"
NEWS_QUERY = '"{term}" (sold out OR "selling out" OR restock OR "back in stock" OR shortage OR viral OR waitlist)'
NEWS_POSITIVE_RE = re.compile(r"\b(sold[\s-]?out|selling out|sells out|restock(?:ed|s|ing)?|back in stock|"
                              r"shortages?|flying off (?:the )?shelves|viral|waitlists?|frenzy|craze|"
                              r"can'?t keep (?:it|them) in stock|hard to find|demand surge)\b", re.I)


def classify_headline(title: str, term: str) -> Optional[str]:
    """Pure: "pos" / "neg" / None for one headline about `term`."""
    if not title or term.lower() not in title.lower():
        return None
    if social.NEGATIVE_RE.search(title):
        return "neg"
    if NEWS_POSITIVE_RE.search(title):
        return "pos"
    return None


def news_verdict(items: Optional[list[dict]], term: str, min_outlets: int = 2, neg_share: float = 0.3) -> dict:
    """Pure: unique publishers with demand headlines vs recall / delay headlines."""
    if items is None:
        return {"status": DATA_MISSING, "outlets": 0, "negative": 0, "headlines": []}
    pos, neg, heads = set(), set(), []
    for it in items:
        k = classify_headline(it.get("title", ""), term)
        who = (it.get("source") or news_src.domain(it.get("source_url", "")) or "?").strip().lower()
        if k == "pos":
            pos.add(who)
            if len(heads) < 3:
                heads.append(it.get("title", "")[:140])
        elif k == "neg":
            neg.add(who)
    pos -= neg
    if neg and len(neg) >= max(2, neg_share * (len(pos) + len(neg))):
        status = NEGATIVE
    elif len(pos) >= min_outlets:
        status = SIGNAL
    else:
        status = WEAK
    return {"status": status, "outlets": len(pos), "negative": len(neg), "headlines": heads}


def news_demand(company: dict, term: str, geo: str, cfg: dict, search_fn: Callable = news_src.search) -> dict:
    items = search_fn(NEWS_QUERY.format(term=term), days=int(cfg.get("news_days", 7)), geo=geo)
    return news_verdict(items, term, int(cfg.get("news_min_outlets", 2)), float(cfg.get("negative_share", 0.3)))


def _social_status(c: dict) -> str:
    return {social.CONFIRMED: SIGNAL, social.NEGATIVE: NEGATIVE, social.DATA_MISSING: DATA_MISSING}.get(c["status"], WEAK)


def evaluate(company: dict, cfg: dict, social_cfg: dict, *, prescreen: Callable = search.prescreen_company,
             news_fn: Callable = news_demand, social_fn: Callable = social.layer_c) -> dict:
    """All free Layer B sources for one company. Returns
    {"layer_b": {...status SIGNAL|WEAK|NEGATIVE|DATA_MISSING, sources, hits...}, "layer_c": social result}."""
    b = prescreen(company, cfg)
    term, geo = b["term"], b["geo"]
    nw = news_fn(company, term, geo, cfg)
    srcs = {"autocomplete": (b.get("prescreen") or {}).get("status") or DATA_MISSING, "news": nw["status"]}
    # YouTube only for names another free source already flagged (quota: 100 units per search).
    use_yt = bool(cfg.get("youtube_all")) or any(s == SIGNAL for s in srcs.values())
    c = social_fn(company, {**social_cfg, "youtube": use_yt})
    srcs["social"] = _social_status(c)
    hits = [k for k, s in srcs.items() if s == SIGNAL]
    neg = [k for k, s in srcs.items() if s == NEGATIVE]
    answered = [k for k, s in srcs.items() if s != DATA_MISSING]
    need = int(cfg.get("min_sources", 2))
    if neg:
        status, reason = NEGATIVE, f"recall / delay / discontinued chatter in {', '.join(neg)}"
    elif len(hits) >= need:
        status, reason = SIGNAL, f"{len(hits)}/3 free sources agree: {', '.join(hits)}"
    elif not answered:
        status, reason = DATA_MISSING, "no free source answered"
    else:
        status, reason = WEAK, f"{len(hits)}/3 free sources ({', '.join(hits) or 'none'}); needs {need}"
    return {"layer_b": {**b, "news": nw, "sources": srcs, "hits": hits, "status": status, "reason": reason,
                        "min_sources": need, "youtube_checked": use_yt, "trends": None},
            "layer_c": c}
