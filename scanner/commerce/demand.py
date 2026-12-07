"""Layer B, free and unbounded: every WHOLESALE_ONLY ticker (and every SHOPIFY ticker whose
store was unreadable) is evaluated on EVERY run from zero-cost sources. Nothing waits for a
paid credit.

  autocomplete  Google Autocomplete (`complete/search?client=firefox`): does Google already
                suggest "<brand> restock / sold out / where to buy ..."?
  news          Google News RSS (`when:7d`, gl=US, or gl=GB for `.L` tickers): ONE query that ORs
                the company name with its brand / product terms and the demand words (sold out,
                selling out, restock, back in stock, flying off shelves, waitlist, shortage,
                viral, trending, record sales). Unique CONSUMER / TRADE publishers (Retail
                Gazette, The Grocer, FashionNetwork, Beauty Independent, FoodBev, TechCrunch,
                lifestyle / viral sites ...) whose headline pairs a term with that language
                confirm demand. Mainstream Wall Street outlets (Bloomberg, Reuters, WSJ, FT, CNBC,
                MarketWatch, Barron's, Yahoo Finance, Motley Fool, Seeking Alpha ...) never count
                as demand: they are reported apart as `finance_stories`, and the 30-day Wall
                Street lag gate (lag.thin_news) rejects the name at >= 2 of their stories.
                Recall / delay headlines from any outlet reject.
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
FINANCE, TRADE, CONSUMER = "finance", "trade", "consumer"
DEMAND_WORDS = ('sold out OR "selling out" OR restock OR "back in stock" OR "flying off shelves" OR waitlist OR '
                'shortage OR viral OR trending OR "record sales"')
NEWS_QUERY = '{terms} (' + DEMAND_WORDS + ')'
NEWS_POSITIVE_RE = re.compile(r"\b(sold[\s-]?out|selling out|sells out|restock(?:ed|s|ing)?|back in stock|"
                              r"shortages?|flying off (?:the )?shelves|viral|going viral|trending|"
                              r"record(?:[\s-]breaking)? sales|sales records?|waitlists?|frenzy|craze|"
                              r"can'?t keep (?:it|them) in stock|hard to find|demand surge)\b", re.I)
MAX_TERMS = 4
# Consumer / trade press: these confirm product demand. Any outlet that is neither this nor Wall
# Street finance press is general consumer / lifestyle press and confirms demand too.
TRADE_PRESS = ["retailgazette.co.uk", "thegrocer.co.uk", "fashionnetwork.com", "beautyindependent.com", "foodbev.com",
               "techcrunch.com", "retaildive.com", "fooddive.com", "modernretail.co", "glossy.co", "wwd.com",
               "businessoffashion.com", "drapersonline.com", "retail-week.com", "talkingretail.com",
               "just-food.com", "bevnet.com", "nosh.com", "cosmeticsbusiness.com", "cosmeticsdesign.com",
               "theindustry.fashion", "toyworldmag.co.uk", "toybook.com", "petfoodindustry.com"]
_LEGAL = re.compile(r"[,.]?\s+(?:inc|incorporated|corp|corporation|co|company|plc|ltd|limited|holdings?|group|"
                    r"s\.?a|n\.?v|ag|se)\.?$", re.I)


def short_name(name: str) -> str:
    """Pure: company name without its legal suffixes ("The Vita Coco Company" -> "The Vita Coco")."""
    s = (name or "").strip()
    while True:
        t = _LEGAL.sub("", s).strip()
        if t == s or not t:
            return s
        s = t


def news_terms(company: dict, term: Optional[str] = None) -> list[str]:
    """Pure: company-specific AND brand / product-specific terms, deduped, at most MAX_TERMS:
    the prescreen's term, the company name (legal suffixes dropped), then search_terms / brands."""
    out: list[str] = []
    for t in [term, short_name(company.get("name") or ""), *(company.get("search_terms") or []),
              *(company.get("brands") or [])]:
        t = (t or "").strip()
        if len(t) >= 3 and t.lower() not in {o.lower() for o in out}:
            out.append(t)
    return out[:MAX_TERMS]


def or_terms(terms: list[str]) -> str:
    """Pure: '"A"' or '("A" OR "B")' for a Google News query."""
    q = " OR ".join(f'"{t}"' for t in terms)
    return f"({q})" if len(terms) > 1 else q


def press_kind(item: dict, finance_outlets: Optional[list[str]] = None, trade_press: Optional[list[str]] = None) -> str:
    """Pure: FINANCE (mainstream Wall Street outlet), TRADE (consumer / trade press list) or CONSUMER."""
    if news_src.is_finance(item, finance_outlets or []):
        return FINANCE
    if news_src.is_outlet(item, trade_press if trade_press is not None else TRADE_PRESS):
        return TRADE
    return CONSUMER


def classify_headline(title: str, term) -> Optional[str]:
    """Pure: "pos" / "neg" / None for one headline about `term` (one term or a list of terms)."""
    terms = [term] if isinstance(term, str) else list(term or [])
    if not title or not any(t and t.lower() in title.lower() for t in terms):
        return None
    if social.NEGATIVE_RE.search(title):
        return "neg"
    if NEWS_POSITIVE_RE.search(title):
        return "pos"
    return None


def _story_key(title: str) -> str:
    return re.sub(r"\W+", " ", (title or "").lower().split(" - ")[0]).strip()[:80]


def news_verdict(items: Optional[list[dict]], term, min_outlets: int = 2, neg_share: float = 0.3,
                 finance_outlets: Optional[list[str]] = None, trade_press: Optional[list[str]] = None) -> dict:
    """Pure: unique CONSUMER / TRADE publishers with demand headlines vs recall / delay headlines.
    Demand headlines from mainstream Wall Street outlets never count towards `outlets`: they are
    counted apart as distinct `finance_stories` (syndicated copies once)."""
    if items is None:
        return {"status": DATA_MISSING, "outlets": 0, "negative": 0, "headlines": [], "trade": 0, "consumer": 0,
                "finance_stories": 0, "finance_headlines": []}
    pos: dict[str, str] = {}
    neg, heads, fin, fin_heads = set(), [], set(), []
    for it in items:
        k = classify_headline(it.get("title", ""), term)
        if k is None:
            continue
        who = (it.get("source") or news_src.domain(it.get("source_url", "")) or "?").strip().lower()
        kind = press_kind(it, finance_outlets, trade_press)
        if k == "neg":
            neg.add(who)
        elif kind == FINANCE:  # Wall Street press linking the product to the stock: not demand evidence
            key = _story_key(it.get("title", ""))
            if key not in fin:
                fin.add(key)
                if len(fin_heads) < 3:
                    fin_heads.append(f"{it.get('title', '')[:140]} [{it.get('source') or who}]")
        else:
            pos[who] = kind
            if len(heads) < 3:
                heads.append(it.get("title", "")[:140])
    for w in neg:
        pos.pop(w, None)
    if neg and len(neg) >= max(2, neg_share * (len(pos) + len(neg))):
        status = NEGATIVE
    elif len(pos) >= min_outlets:
        status = SIGNAL
    else:
        status = WEAK
    return {"status": status, "outlets": len(pos), "negative": len(neg), "headlines": heads,
            "trade": sum(1 for k in pos.values() if k == TRADE), "consumer": sum(1 for k in pos.values() if k == CONSUMER),
            "finance_stories": len(fin), "finance_headlines": fin_heads}


def _finance_outlets() -> list[str]:
    try:
        from ..config import settings
        return list((settings().get("information_parity") or {}).get("outlets") or [])
    except Exception:
        return []


def news_demand(company: dict, term: str, geo: str, cfg: dict, search_fn: Callable = news_src.search,
                finance_outlets: Optional[list[str]] = None) -> dict:
    """One Google News RSS query (`when:<news_days>d`, gl=geo) over the company + brand terms."""
    terms = news_terms(company, term)
    items = search_fn(NEWS_QUERY.format(terms=or_terms(terms)), days=int(cfg.get("news_days", 7)), geo=geo)
    out = news_verdict(items, terms, int(cfg.get("news_min_outlets", 2)), float(cfg.get("negative_share", 0.3)),
                       finance_outlets if finance_outlets is not None else _finance_outlets(),
                       cfg.get("trade_press") or TRADE_PRESS)
    return {**out, "terms": terms}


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
    # Pre-jump boost: wide consumer / trade press buzz while Wall Street has written <= 1 story is
    # the information gap itself, so it counts as a second agreeing source (lag + revenue still gate).
    boost = (nw["status"] == SIGNAL and nw.get("outlets", 0) >= int(cfg.get("boost_min_outlets", 3))
             and nw.get("finance_stories", 0) <= int(cfg.get("boost_max_finance_stories", 1)))
    if boost:
        hits.append("news_quiet_wall_street")
    neg = [k for k, s in srcs.items() if s == NEGATIVE]
    answered = [k for k, s in srcs.items() if s != DATA_MISSING]
    need = int(cfg.get("min_sources", 2))
    if neg:
        status, reason = NEGATIVE, f"recall / delay / discontinued chatter in {', '.join(neg)}"
    elif len(hits) >= need:
        real = [h for h in hits if h in srcs]
        status, reason = SIGNAL, (f"{len(real)}/3 free sources agree: {', '.join(real)}"
                                  + (" + consumer / trade buzz with a quiet Wall Street (counts twice)" if boost else ""))
    elif not answered:
        status, reason = DATA_MISSING, "no free source answered"
    else:
        status, reason = WEAK, f"{len(hits)}/3 free sources ({', '.join(hits) or 'none'}); needs {need}"
    return {"layer_b": {**b, "news": nw, "sources": srcs, "hits": hits, "status": status, "reason": reason,
                        "min_sources": need, "youtube_checked": use_yt, "trends": None, "press_boost": boost},
            "layer_c": c}
