"""Marker-first discovery: start from what buyers SAY, not from company names.

1. Collect recent text from free sources already in the repo:
     arctic_shift   newest posts in the shopping subreddits (keyless, one listing per run)
     google_news    Google News RSS, one query per marker per region (US / UK)
     serpapi_reddit Google `site:reddit.com "<marker>"`, only within the SERPAPI_KEY caps
2. Keep documents containing a buying-intent marker ("sold out", "restock", "switched to",
   "worth the hype", "obsessed"), minus known false positives (concert tickets, sports...).
3. Extract product/brand phrases from those documents and keep phrases seen in several
   distinct posts across more than one community.
4. Link phrases to config/universe.yaml with strict matching and a confidence label
   (high / medium / low). Low matches are dropped, never guessed.

Every source reports SIGNAL / WEAK / DATA_MISSING / NOT_CHECKED, so "the source was down"
is never mistaken for "nobody is talking about it".
"""
from __future__ import annotations

import html
import logging
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from .config import settings, universe
from .context import short_company
from .sources import news, reddit, serpapi
from .sources.ratelimit import RateLimited

log = logging.getLogger(__name__)

SIGNAL = "SIGNAL"            # data came back and contains marker posts
WEAK = "WEAK"                # data came back, no marker posts (weak demand chatter)
DATA_MISSING = "DATA_MISSING"  # not configured, failed or rate-limited (NOT weak demand)
NOT_CHECKED = "NOT_CHECKED"  # skipped for the time budget
STATUSES = (SIGNAL, WEAK, DATA_MISSING, NOT_CHECKED)
SOURCES = ("arctic_shift", "google_news", "serpapi_reddit")

HIGH, MEDIUM, LOW = "high", "medium", "low"
RANK = {HIGH: 2, MEDIUM: 1, LOW: 0}

# Marker -> regex. Inflections are deliberate; anything else is not a marker.
MARKER_PATTERNS = {
    "sold out": r"\bsold[\s-]?out\b|\bsells? out\b|\bselling out\b",
    "restock": r"\brestock(?:s|ed|ing)?\b|\bback in stock\b",
    "switched to": r"\bswitch(?:ed|ing)? (?:over )?to\b",
    "worth the hype": r"\bworth the hype\b",
    "obsessed": r"\bobsessed\b",
}
# A marker in these contexts is not a product purchase signal.
FALSE_POSITIVE_RE = re.compile(
    r"\b(tickets?|tour|concerts?|gigs?|stadium|arena|festival|world cup|season tickets?|box office|"
    r"broadway|seats|flights?|hotel|airline|ipo|shares|stock price|stocks|nasdaq|dow|s&p|crypto|bitcoin|"
    r"election|vote|switched to (?:linux|windows|mac|android|iphone|verizon|t-mobile|at&t))\b", re.I)

# Words that are never a product/brand on their own (sentence starters, retailers, chat filler).
STOP = set("""
a an and the or but if so of in on at to for from with by as is are was were be been being it its this that
these those i im i'm ive i've my me we our you your they them their he she his her just finally also still
anyone does do did done has have had any some all every no not new old best worst good great really very
today yesterday tomorrow week weekend month year monday tuesday wednesday thursday friday saturday sunday
january february march april may june july august september october november december
psa update help question til wtf lol omg thanks thank please edit tldr eli5 tip tips haul review reviews
sold out restock restocked restocking back stock switched switch switching worth hype obsessed obsession
anyone else finally got found here there what when where why how who which buy bought buying shop shopping
store stores online deal deals sale price prices cheap cheaper free shipping order ordered amazon target
walmart costco ulta sephora tesco boots argos asda sainsbury's sainsburys kroger cvs walgreens aldi lidl
reddit subreddit post thread comment comments mod mods us uk usa america british christmas holiday holidays
black friday cyber monday gift gifts restocks restocking sells selling
news times daily magazine journal herald tribune post weekly aol yahoo msn independent guardian telegraph
pro max mini plus ultra lite edition version model
""".split())

# Single words that are ordinary English as well as a brand in universe.yaml: an exact match on
# one of these is never "high" confidence (extendable in settings: markers.ambiguous_aliases).
AMBIGUOUS_BASE = {"honest", "fossil", "pop", "ace", "elf", "yeti", "love", "figs", "glow", "halo", "mystery",
                  "power", "grip", "primer", "runa", "osprey"}

TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'&!.\-]*")
INTRO_RE = re.compile(r"\b(?:switched (?:over )?to|obsessed with|restock(?:ed)? (?:of|on)|"
                      r"sold out of|worth the hype[:,]?)\s+((?:the |a |an |my )?[A-Za-z0-9][\w'&!\- ]{1,60})", re.I)  # no "." so it stops at the sentence end


def _cfg() -> dict:
    return settings()["markers"]


# ---------------------------------------------------------------------------
# Pure text helpers (unit-tested)
# ---------------------------------------------------------------------------
def norm(text: str) -> str:
    """Lowercase, punctuation to spaces, collapse whitespace: 'e.l.f.' -> 'e l f', 'Pop! Mystery' -> 'pop mystery'."""
    t = text.lower().replace("’", "'")
    t = re.sub(r"(?<=\w)'s\b", "", t)
    t = t.replace("'", "")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def markers_in(text: str) -> list[str]:
    """Which markers a document contains, after the false-positive filter."""
    if not text or FALSE_POSITIVE_RE.search(text):
        return []
    return [m for m, pat in MARKER_PATTERNS.items() if re.search(pat, text, re.I)]


def _strip_stop(tokens: list[str]) -> list[str]:
    while tokens and norm(tokens[0]) in STOP:
        tokens = tokens[1:]
    while tokens and norm(tokens[-1]) in STOP:
        tokens = tokens[:-1]
    return tokens


def is_candidate(phrase: str) -> bool:
    """False-positive word filter for an extracted phrase."""
    n = norm(phrase)
    if len(n) < 3 or n.isdigit():
        return False
    toks = n.split()
    if len(toks) > 4 or all(t in STOP for t in toks):
        return False
    if re.fullmatch(r"[\d\s]+(?:k|m|st|nd|rd|th)?", n):
        return False
    return True


def extract_phrases(text: str, max_len: int = 4) -> set[str]:
    """Candidate product/brand phrases in one document (normalized).

    * runs of Capitalised / ALL-CAPS / digit-bearing tokens (brands and product names), every
      sub-phrase of 1..max_len tokens, stop words trimmed from both ends;
    * the words right after "switched to", "obsessed with", "restock of", "sold out of"
      (catches lower-case products such as "kefir").
    """
    out: set[str] = set()
    for line in re.split(r"[\n.!?;:|()\[\]\"“”]+", text or ""):
        toks = TOKEN_RE.findall(line)
        run: list[str] = []
        for i, tok in enumerate(toks + [""]):
            brandish = bool(tok) and (tok[0].isupper() or tok.isupper() or any(c.isdigit() for c in tok))
            if brandish:
                run.append(tok.strip(".-'"))
                continue
            run = _strip_stop(run)
            for a in range(len(run)):
                for b in range(a + 1, min(len(run), a + max_len) + 1):
                    sub = _strip_stop(run[a:b])
                    if sub and len(sub) == b - a and is_candidate(" ".join(sub)):
                        out.add(norm(" ".join(sub)))
            run = []
    for m in INTRO_RE.finditer(text or ""):
        words = _strip_stop(TOKEN_RE.findall(m.group(1))[:max_len])
        # stop at the first stop word after the product ("switched to kefir and never looked back")
        cut = []
        for w in words:
            if norm(w) in STOP:
                break
            cut.append(w)
        if cut and is_candidate(" ".join(cut)):
            out.add(norm(" ".join(cut)))
    return out


def repeated_phrases(docs: list[dict], min_posts: int, min_communities: int) -> dict[str, dict]:
    """phrase -> {posts, communities, markers, examples} for phrases in >= min_posts distinct
    marker documents spread over >= min_communities communities (subreddits / outlets)."""
    seen: dict[str, dict] = defaultdict(lambda: {"docs": set(), "communities": set(), "markers": set(),
                                                 "sources": set(), "examples": []})
    for d in docs:
        for p in d["phrases"]:
            s = seen[p]
            if d["id"] in s["docs"]:
                continue
            s["docs"].add(d["id"])
            s["communities"].add(d["community"].lower())
            s["markers"].update(d["markers"])
            s["sources"].add(d["source"])
            if len(s["examples"]) < 3:
                s["examples"].append(d["url"])
    out = {}
    for p, s in seen.items():
        if len(s["docs"]) >= min_posts and len(s["communities"]) >= min_communities:
            out[p] = {"posts": len(s["docs"]), "communities": sorted(s["communities"]),
                      "markers": sorted(s["markers"]), "sources": sorted(s["sources"]), "examples": s["examples"]}
    return out


# ---------------------------------------------------------------------------
# Universe matching (pure, unit-tested)
# ---------------------------------------------------------------------------
def alias_index(companies: list[dict]) -> list[dict]:
    """Every product, brand and company name in universe.yaml as a normalized alias."""
    idx = []
    for co in companies:
        t = co.get("ticker")
        if not t:
            continue
        rel = co.get("relationship") or "owner"
        for p in co.get("products") or []:
            if p.get("name"):
                idx.append({"alias": norm(p["name"]), "kind": "product", "ticker": t.upper(), "relationship": rel,
                            "label": p["name"]})
        for b in co.get("brands") or []:
            idx.append({"alias": norm(b), "kind": "brand", "ticker": t.upper(), "relationship": rel, "label": b})
        if co.get("name"):
            idx.append({"alias": norm(short_company(co["name"])), "kind": "company", "ticker": t.upper(),
                        "relationship": rel, "label": co["name"]})
    return [a for a in idx if a["alias"]]


def _contains(hay: str, needle: str) -> bool:
    return re.search(rf"(?:^| ){re.escape(needle)}(?: |$)", hay) is not None


def match_confidence(phrase: str, entry: dict, ambiguous: set[str]) -> Optional[str]:
    """Strict rules, no fuzzy matching:
    high    phrase == a product or brand alias that is multi-word, or one distinctive word (>= 4 chars,
            not ordinary English)
    medium  phrase == the company name, or == an ambiguous one-word alias, or the phrase contains a
            multi-word / distinctive alias as whole words ("crocs clogs restock" contains "crocs")
    low     anything looser (an ambiguous alias inside a longer phrase, or the phrase is only part of
            an alias: "funko" vs "funko pop" is fine as its own brand alias, "pop" alone is not)
    None    no whole-word relation at all
    Licensors are capped at medium (royalty income, not product margin)."""
    p, a = norm(phrase), entry["alias"]
    multi = " " in a
    distinctive = multi or (len(a) >= 4 and a not in ambiguous)
    if p == a:
        if entry["kind"] == "company":
            conf = MEDIUM
        elif distinctive:
            conf = HIGH
        else:
            conf = MEDIUM
    elif _contains(p, a):
        conf = MEDIUM if distinctive else LOW
    elif _contains(a, p):
        conf = LOW
    else:
        return None
    if entry["relationship"] != "owner" and conf == HIGH:
        conf = MEDIUM
    return conf


def match_phrase(phrase: str, index: list[dict], ambiguous: set[str]) -> Optional[dict]:
    """Best match for a phrase. Two different tickers tied at the best level = ambiguous -> low."""
    best: dict[str, dict] = {}
    for e in index:
        c = match_confidence(phrase, e, ambiguous)
        if c is None:
            continue
        cur = best.get(e["ticker"])
        if cur is None or RANK[c] > RANK[cur["confidence"]]:
            best[e["ticker"]] = {"ticker": e["ticker"], "confidence": c, "alias": e["label"], "kind": e["kind"]}
    if not best:
        return None
    ranked = sorted(best.values(), key=lambda m: -RANK[m["confidence"]])
    top = ranked[0]
    if len(ranked) > 1 and RANK[ranked[1]["confidence"]] == RANK[top["confidence"]]:
        return {**top, "confidence": LOW, "ambiguous_with": [m["ticker"] for m in ranked[1:]]}
    return top


def keep(match: Optional[dict]) -> bool:
    """Confidence gate: low matches are dropped."""
    return bool(match) and match["confidence"] in (HIGH, MEDIUM)


def tally(statuses: dict[str, dict]) -> dict[str, dict]:
    """Run-state counts per source: {source: {status, docs, marker_docs, reason}}."""
    return {s: {"status": statuses.get(s, {}).get("status", NOT_CHECKED),
                "docs": statuses.get(s, {}).get("docs", 0),
                "marker_docs": statuses.get(s, {}).get("marker_docs", 0),
                "reason": statuses.get(s, {}).get("reason")} for s in SOURCES}


def status_for(docs: Optional[list[dict]], marker_docs: int, reason: Optional[str] = None) -> dict:
    if docs is None:
        return {"status": DATA_MISSING, "docs": 0, "marker_docs": 0, "reason": reason or "request_failed"}
    return {"status": SIGNAL if marker_docs else WEAK, "docs": len(docs), "marker_docs": marker_docs,
            "reason": None}


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
HEADLINE_SOURCE_RE = re.compile(r"\s+[-–—|]\s+[^-–—|\n]{2,60}$")


def clean_text(text: str) -> str:
    """Strip HTML tags/entities (Google News descriptions are HTML: '<font color="#6f6f6f">')."""
    return " ".join(TAG_RE.sub(" ", html.unescape(text or "")).split())


def strip_headline_source(title: str) -> str:
    """'Crocs sold out at Target - The Daily Times' -> 'Crocs sold out at Target'."""
    return HEADLINE_SOURCE_RE.sub("", title or "")


def _doc(id_: str, text: str, source: str, community: str, url: str, created) -> dict:
    return {"id": id_, "text": text, "source": source, "community": community or source, "url": url,
            "created": created}


def from_arctic(days: int, deadline: float) -> tuple[Optional[list[dict]], Optional[str]]:
    subs = list(dict.fromkeys(settings()["discovery"]["shopping_subreddits"] + settings()["discovery"]["uk_subreddits"]))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    docs, ok, limited = [], False, False
    for sub in subs:
        if time.time() > deadline:
            break
        try:
            posts = reddit._arctic_recent(sub)
            ok = True
        except RateLimited:
            limited = True
            continue
        except Exception as exc:
            log.warning("Arctic Shift r/%s failed: %s", sub, str(exc)[:100])
            continue
        for p in posts:
            if p["created"] and p["created"] >= cutoff:
                docs.append(_doc(p["url"] or f"{sub}:{p['title']}", f"{p['title']}\n{p['text']}", "arctic_shift",
                                 f"r/{p['subreddit'] or sub}", p["url"], p["created"]))
    if not ok:
        return None, "rate_limited" if limited else "request_failed"
    return docs, None


def from_news(days: int, deadline: float) -> tuple[Optional[list[dict]], Optional[str]]:
    retailers = settings()["scarcity"]["major_retailers"][:8]
    ctx_terms = " OR ".join(f'"{r}"' if " " in r else r for r in retailers)
    docs, ok = [], False
    for marker in MARKER_PATTERNS:
        for geo in ("US", "GB"):
            if time.time() > deadline:
                break
            items = news.search(f'"{marker}" ({ctx_terms})', days=days, geo=geo)
            if items is None:
                continue
            ok = True
            for it in items:
                docs.append(_doc(it["link"], strip_headline_source(clean_text(it["title"])), "google_news",
                                 it.get("source") or news.domain(it.get("source_url", "")), it["link"],
                                 it.get("published")))
    return (docs, None) if ok else (None, "request_failed")


def from_serpapi(max_queries: int) -> tuple[Optional[list[dict]], Optional[str]]:
    if not serpapi.configured():
        return None, "not_configured (SERPAPI_KEY)"
    docs, ok = [], False
    serpapi.set_priority(True)  # run (3) and month (100) caps are still enforced inside serpapi.search
    try:
        for marker in list(MARKER_PATTERNS)[:max_queries]:
            data = serpapi.search({"engine": "google", "q": f'site:reddit.com "{marker}"', "tbs": "qdr:w",
                                   "num": 100}, purpose=f"markers:{marker}")
            if data is None:
                continue
            ok = True
            for r in data.get("organic_results", []) or []:
                m = reddit.SUB_RE.search(r.get("link", ""))
                docs.append(_doc(r.get("link", ""), clean_text(f"{r.get('title', '')}\n{r.get('snippet', '')}"), "serpapi_reddit",
                                 f"r/{m.group(1)}" if m else "reddit", r.get("link", ""), None))
    finally:
        serpapi.set_priority(False)
    return (docs, None) if ok else (None, serpapi.why_not() if not serpapi.can_spend() else "request_failed")


def dedupe(docs: Iterable[dict]) -> list[dict]:
    seen, out = set(), []
    for d in docs:
        key = d["url"] or norm(d["text"])[:120]
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
def scan(deadline: float) -> dict:
    cfg = _cfg()
    days = cfg["window_days"]
    statuses: dict[str, dict] = {}
    all_docs: list[dict] = []
    fetchers = [("arctic_shift", lambda: from_arctic(days, deadline)),
                ("google_news", lambda: from_news(days, deadline)),
                ("serpapi_reddit", lambda: from_serpapi(cfg["serpapi_queries"]))]
    for name, fn in fetchers:
        if time.time() > deadline:
            statuses[name] = {"status": NOT_CHECKED, "reason": "time_budget"}
            continue
        try:
            docs, reason = fn()
        except Exception as exc:
            log.exception("%s failed", name)
            docs, reason = None, f"error: {str(exc)[:60]}"
        marked = 0
        for d in docs or []:
            d["markers"] = markers_in(d["text"])
            if d["markers"]:
                marked += 1
                d["phrases"] = extract_phrases(d["text"])
                all_docs.append(d)
        statuses[name] = status_for(docs, marked, reason)

    docs = dedupe(all_docs)
    phrases = repeated_phrases(docs, cfg["min_posts"], cfg["min_communities"])
    index = alias_index(universe())
    ambiguous = AMBIGUOUS_BASE | {norm(a) for a in cfg.get("ambiguous_aliases", [])}
    hits, dropped, unmatched = [], [], []
    # deterministic order (phrases come from sets, whose order changes per process)
    for phrase, info in sorted(phrases.items(), key=lambda kv: (-kv[1]["posts"], -len(kv[0].split()), kv[0])):
        m = match_phrase(phrase, index, ambiguous)
        if m is None:
            unmatched.append({"phrase": phrase, "posts": info["posts"]})
        elif keep(m):
            hits.append({"phrase": phrase, **m, **info})
        else:
            dropped.append({"phrase": phrase, **m, "posts": info["posts"]})
    # one hit per ticker: the most confident, then most-posted, then most specific (longest) phrase
    best: dict[str, dict] = {}
    key = lambda h: (RANK[h["confidence"]], h["posts"], len(h["phrase"].split()))
    for h in hits:  # hits are already in a deterministic order, so ties keep the first
        cur = best.get(h["ticker"])
        if cur is None or key(h) > key(cur):
            best[h["ticker"]] = h
    return {"hits": sorted(best.values(), key=lambda h: (-RANK[h["confidence"]], -h["posts"], h["ticker"])),
            "dropped_low": dropped[:25], "unmatched_top": unmatched[:25],
            "source_status": tally(statuses), "docs_with_markers": len(docs), "repeated_phrases": len(phrases)}


# ---------------------------------------------------------------------------
# Prices, flags and alert gating
# ---------------------------------------------------------------------------
NO_PRICE = "NO_PRICE_DATA"


def pct_move(closes: list, today, days: int = 30) -> Optional[float]:
    """% change from the last close on/before today-`days` to the last close on/before today."""
    pts = sorted((d, v) for d, v in closes if d <= today and v and v > 0)
    then = [v for d, v in pts if d <= today - timedelta(days=days)]
    if not pts or not then:
        return None
    return round((pts[-1][1] / then[-1] - 1) * 100, 1)


def prices(tickers: list[str], today) -> dict[str, dict]:
    """{ticker: {"price": last close, "move_30d_pct": ...}} from one batched yfinance download."""
    out = {t: {"price": None, "move_30d_pct": None} for t in tickers}
    if not tickers:
        return out
    try:
        import yfinance as yf
        df = yf.download(tickers, period="3mo", interval="1d", group_by="ticker", progress=False,
                         auto_adjust=False, threads=True, timeout=20)
    except Exception as exc:
        log.warning("price download failed: %s", exc)
        return out
    for t in tickers:
        try:
            try:
                s = df[t]["Close"].dropna()
            except KeyError:
                s = df["Close"].dropna()
            closes = [(ts.date(), float(v)) for ts, v in s.items()]
            if closes:
                out[t] = {"price": round(closes[-1][1], 4), "move_30d_pct": pct_move(closes, today)}
        except Exception:
            continue
    return out


def attach_prices(hits: list[dict], px: dict[str, dict]) -> list[dict]:
    """Pure: entry price, 30-day move and NO_PRICE_DATA flag on each hit."""
    out = []
    for h in hits:
        p = px.get(h["ticker"]) or {}
        flags = [] if p.get("price") else [NO_PRICE]
        out.append({**h, "entry_price": p.get("price"), "move_30d_pct": p.get("move_30d_pct"), "flags": flags})
    return out


def to_alert(hits: list[dict]) -> list[dict]:
    """Pure: ntfy only for high-confidence hits with price data."""
    return [h for h in hits if h["confidence"] == HIGH and NO_PRICE not in (h.get("flags") or [])]
