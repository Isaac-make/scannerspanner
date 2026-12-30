"""Index-inclusion front-running paper engine: `python -m scanner watch-index-inclusion [--dry-run]`.

A company added to a passively tracked equity index must be bought by every tracking fund in the closing
auction around the effective date. This engine reads the addition notices, logs each one to
data/index_inclusion_ledger.csv, pushes `[INDEX ADDITION] TICKER -> INDEX (effective DATE)` and opens a
virtual £1,000 trade at the first close after the notice; scanner/scorecard.py closes it at the closing
price on the effective date and grades it against SPY / ^FTSE over exactly those dates.

Sources (each one that cannot be read is DATA_MISSING with its reason; nothing is worked around):
  sp        S&P Dow Jones Indices press releases: S&P 500 / MidCap 400 / SmallCap 600. Read from press.spglobal.com or,
            when that site refuses the reader (it answers GitHub's servers with 403), from S&P's own distribution of
            the same releases on PR Newswire
  stoxx     STOXX's RSS feed: STOXX Europe 600, EURO STOXX 50, DAX
  russell   LSEG's dated Russell 3000 addition lists (PDF; Russell 1000 + 2000 together are the 3000)
  euronext  Euronext's CAC family review press releases: CAC 40
  nikkei    Nikkei's constituent-change notices (PDF): Nikkei 225
  rns       Investegate's all-company UK RNS feed: issuers announcing their own FTSE / other inclusion
  sec       EDGAR full-text search: 8-K Item 7.01 / 8.01 in which the issuer announces its own inclusion
  news      Google News headlines, a labelled fallback for the providers that refuse automated reading or need
            a login: Nasdaq (Nasdaq-100), MSCI (World / ACWI / Emerging Markets), FTSE UK reviews. An addition counts
            only when two different outlets have reported it as definite

Never a signal: deletions, share-count / weighting changes, bond / commodity / derived (equal-weight, ESG,
growth, ex-something ...) indexes, speculation ("could join", "tipped to", "?"), an announcement of an
inclusion that has already happened, and a demotion (dropped from the S&P 500 into the SmallCap 600: listed
as an "Addition", but the larger index's funds are net sellers).

Timing (zero look-ahead): alert_utc is the notice's own time. A source that gives only a date is taken as
published at the end of that day. If the watcher first sees a notice after that close, alert_utc is the time
it was seen, so the entry is always a close still ahead. trade_mode:
  LIVE      seen within 4 days of the notice: a real forward paper trade
  BACKFILL  found later (the --backfill-days run): priced the same way and shown separately; never counted in
            the Scoreboard Verdict, sizing or CONFLUENCE, because it was not forecast in real time
  WATCH     the first close is already on / after the effective date: logged, no trade
Effective date: as stated in the notice, else +5 trading days (effective_stated = no). effective_timing says
whether the change takes effect at the OPEN (funds trade the close before) or after the CLOSE of that date.
"""
from __future__ import annotations

import concurrent.futures as cf
import html as htmllib
import io
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as dtime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable, Optional
from urllib.parse import quote_plus, urljoin

from .. import csvlog, http, limits, marketdata, scorecard
from . import DATA_MISSING, HIT, INDEX_INCLUSION, NO_SIGNAL, store

log = logging.getLogger(__name__)

US_LARGE, US_MID_SMALL, UK_FTSE, GLOBAL = "US_LARGE", "US_MID_SMALL", "UK_FTSE", "GLOBAL_MSCI_STOXX"
TIERS = (US_LARGE, US_MID_SMALL, UK_FTSE, GLOBAL)
# index -> (tier, family, rank inside the family: 1 = largest). A move down a family is a demotion.
INDEXES = {
    "S&P 500": (US_LARGE, "SP", 1), "S&P MidCap 400": (US_MID_SMALL, "SP", 2), "S&P SmallCap 600": (US_MID_SMALL, "SP", 3),
    "Nasdaq-100": (US_LARGE, "NDX", 1),
    "Russell 1000": (US_LARGE, "RUSSELL", 1), "Russell 2000": (US_MID_SMALL, "RUSSELL", 2),
    "Russell 3000": (US_MID_SMALL, "RUSSELL", 3),
    "FTSE 100": (UK_FTSE, "FTSE", 1), "FTSE 250": (UK_FTSE, "FTSE", 2), "FTSE SmallCap": (UK_FTSE, "FTSE", 3),
    "EURO STOXX 50": (GLOBAL, "STOXX", 1), "STOXX Europe 600": (GLOBAL, "STOXX", 2),
    "DAX": (GLOBAL, "DAX", 1), "CAC 40": (GLOBAL, "CAC", 1),
    "MSCI World": (GLOBAL, "MSCI", 1), "MSCI ACWI": (GLOBAL, "MSCI", 2), "MSCI Emerging Markets": (GLOBAL, "MSCI", 3),
    "Nikkei 225": (GLOBAL, "NIKKEI", 1),
}
PATTERNS = [(re.compile(p, f), n) for p, f, n in (
    (r"S&P\s*500\b", re.I, "S&P 500"), (r"S&P\s*(?:Mid[- ]?Cap\s*)?400\b", re.I, "S&P MidCap 400"),
    (r"S&P\s*(?:Small[- ]?Cap\s*)?600\b", re.I, "S&P SmallCap 600"), (r"Nasdaq[- ]?100\b", re.I, "Nasdaq-100"),
    (r"Russell\s*1000\b", re.I, "Russell 1000"), (r"Russell\s*2000\b", re.I, "Russell 2000"),
    (r"Russell\s*3000\b", re.I, "Russell 3000"), (r"FTSE\s*100\b", re.I, "FTSE 100"), (r"FTSE\s*250\b", re.I, "FTSE 250"),
    (r"FTSE\s*Small[- ]?Cap\b", re.I, "FTSE SmallCap"), (r"EURO\s*STOXX\s*50\b", re.I, "EURO STOXX 50"),
    (r"STOXX\s*(?:Europe\s*)?600\b", re.I, "STOXX Europe 600"), (r"(?<![A-Za-z-])DAX(?:\s*40)?\b", 0, "DAX"),
    (r"CAC\s*40\b", re.I, "CAC 40"), (r"MSCI\s*World\b", re.I, "MSCI World"), (r"MSCI\s*ACWI\b", re.I, "MSCI ACWI"),
    (r"MSCI\s*Emerging\s*Markets?\b", re.I, "MSCI Emerging Markets"),
    (r"(?<!JPX-)Nikkei\s*(?:225|Stock\s*Average)\b", re.I, "Nikkei 225"))]
# a derived index, not the one the big trackers follow: "Russell 2000 Dynamic Index", "FTSE 250 (Ex Investment ...)"
DERIVED = re.compile(r"^(?:\s*index\b)?[\s(,-]*(?:\d+\s+)?(?:ex\b|excluding|women|equal|esg|growth|value|defensive|dynamic|dividend|high\b|low\b|quality|"
                     r"momentum|shareholder|small[- ]?cap|mid[- ]?cap|large[- ]?cap|top\b|buyback|covered|futures|options|"
                     r"bond|corporate|credit|commodit|financials?\b|banks?\b|technology\b|health|energy\b|industrials?\b|"
                     r"real estate|minimum|volatility|sector|paris|climate|screened|islamic|shariah|catholic|leveraged|inverse)", re.I)
NOT_EQUITY = re.compile(r"\b(?:bond|fixed[- ]income|treasury|gilts?|commodit(?:y|ies)|loan|municipal|aggregate index)\b", re.I)
REWEIGHT = re.compile(r"share[- ]count|re-?weight|weighting|free[- ]float|shares? in issue|additional shares|capping factor", re.I)
SPECULATION = re.compile(r"\?|\b(?:could|might|likely|tipped|poised|candidates?|prelimin\w*|indicat\w+|anticipat\w*|predict\w*|"
                         r"seen joining|expected to|expects? to|eligible|hopes?|aims?|if|in line to|on track|potential\w*|"
                         r"dates to watch|analysts?|soon|estimates?|expects?|J\.?\s?P\.?\s?Morgan|would)\b|\bMay\s+(?:join|be|enter)\b|\bmay\s+(?:join|be|enter)\b", re.I)
_VERB = r"(?:join|enter|replace|be\s+(?:added|included|promoted|admitted)|move\s+(?:up\s+)?(?:in)?to|gain\s+promotion)"
FUTURE = re.compile(rf"\b(?:to|will(?:\s+now|\s+also)?)\s+{_VERB}\b|\b(?:selected|chosen|approved|confirmed)\s+for\s+inclusion\b"
                    r"|\badds\b|\bwill\s+(?:become|be)\s+a\s+(?:constituent|member)\b", re.I)
DONE = re.compile(r"\b(?:added\s+to|addition\s+to|included\s+in|inclusion\s+in(?:to)?|index\s+inclusion|joins?|joined|joining|enters?|"
                  r"entered|promot(?:ed|ion)\s+to|admitted\s+to)\b", re.I)
REMOVED = re.compile(r"\b(?:remov\w+|delet\w+|relegat\w+|demot\w+|dropp\w+|drops?|exit\w*|leav\w+|exclu\w+|cut|ejected|booted(?:\s+out)?|"
                     r"moves?\s+down)\b", re.I)
LEGAL = {"inc", "incorporated", "corp", "corporation", "plc", "sa", "ag", "se", "nv", "ltd", "limited", "llc", "lp", "co", "company",
         "the", "group", "holding", "holdings", "class", "a", "b", "pbc", "ab", "asa", "as", "spa", "oyj", "kgaa", "gmbh", "and", "of"}

FIELDS = ["date", "run_utc", "alert_utc", "ticker", "type", "company", "index_name", "index_tier", "effective_date",
          "effective_timing", "effective_stated", "announced_utc", "source", "headline", "url", "close", "adv_usd",
          "trade_mode", "alerted"]
UPDATE = "INDEX_INCLUSION_UPDATE"      # a later notice that moved an addition's effective date
DEFAULT_SESSIONS = 5
LIVE_DAYS = 4                          # a notice first seen within this many days (a long weekend) is LIVE
DEDUPE_DAYS = 60
SEEN_DAYS = 150
MAX_TRIES = 3                          # passes an unresolved notice is retried before it is given up
MAX_SINGLE_PUSHES = 15                 # more new additions than this in one pass: one combined push
MIN_PRICE_US, MIN_ADV_US, MIN_ADV_OTHER = 2.0, 2_000_000.0, 500_000.0
MIN_SESSIONS = 5
SLOW_EVERY = 3                         # sources other than S&P / STOXX / RNS are read every 3rd pass (15 minutes)
INTERVAL_S = 300.0
SUFFIX = {"DE": ".DE", "FR": ".PA", "NL": ".AS", "BE": ".BR", "PT": ".LS", "IT": ".MI", "ES": ".MC", "CH": ".SW", "SE": ".ST",
          "FI": ".HE", "DK": ".CO", "NO": ".OL", "AT": ".VI", "PL": ".WA", "GR": ".AT", "IE": ".IR", "GB": ".L"}
USD_PER = {"USD": 1.0, "GBP": 1.27, "EUR": 1.08, "CHF": 1.13, "SEK": 0.095, "DKK": 0.145, "NOK": 0.093, "PLN": 0.25, "JPY": 0.0067,
           "CAD": 0.72, "AUD": 0.65, "HKD": 0.128, "KRW": 0.00072, "INR": 0.0117, "TWD": 0.031}   # approximate: liquidity floor only
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_M = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
DATE_RE = re.compile(rf"\b{_M}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(20\d\d))?|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_M}(?:,?\s+(20\d\d))?", re.I)


# ---------------------------------------------------------------- parsing (pure)

def text_of(page: str) -> str:
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", page or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", t))).strip()


def _plain(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[®™©]|\((?:R|TM)\)", "", s or "")).strip()


def index_mentions(text: str) -> list[tuple[int, int, str]]:
    """Pure: [(start, end, index name)] of the covered indexes named in `text`, derived variants left out."""
    out = []
    for rx, name in PATTERNS:
        for m in rx.finditer(text or ""):
            if not DERIVED.search(text[m.end():m.end() + 40]):
                out.append((m.start(), m.end(), name))
    return sorted(out)


def match_index(cell: str) -> Optional[str]:
    """Pure: the covered index a table cell names, or None (derived / other index)."""
    m = index_mentions(_plain(cell))
    return m[0][2] if m else None


def tier_of(index_name: str) -> str:
    return INDEXES[index_name][0]


def is_demotion(index_name: str, removed_from) -> bool:
    """Pure: joining `index_name` because it was dropped from a larger index of the same family."""
    _, fam, rank = INDEXES[index_name]
    return any(INDEXES[r][1] == fam and INDEXES[r][2] < rank for r in removed_from if r in INDEXES)


def add_sessions(d: date, n: int) -> date:
    """Pure: n weekday sessions after d (exchange holidays are not known here)."""
    while n > 0:
        d += timedelta(days=1)
        n -= d.weekday() < 5
    return d


def dates_in(text: str, ref: date) -> list[tuple[int, date]]:
    """Pure: [(position, date)] of month-name dates; one without a year is its next occurrence from ref."""
    out = []
    for m in DATE_RE.finditer(text or ""):
        mon, day, yr = (m[1], m[2], m[3]) if m[1] else (m[5], m[4], m[6])
        try:
            d = date(int(yr) if yr else ref.year, MONTHS[mon[:3].lower()], int(day))
            if not yr and d < ref - timedelta(days=60):
                d = d.replace(year=ref.year + 1)
        except ValueError:
            continue
        out.append((m.start(), d))
    return out


def timing_of(text: str) -> str:
    """Pure: OPEN (effective before / at the open) or CLOSE (after the close) of the effective date."""
    if re.search(r"(?:prior to|before|as of|at|from) the (?:market )?(?:open|start)\w*|effective (?:from|on) (?:Monday|the open)", text or "", re.I):
        return "OPEN"
    return "CLOSE" if re.search(r"(?:after|as of|at)(?: the)?(?: US)?(?: market)? clos\w+|after markets? close", text or "", re.I) else "OPEN"


def effective_in(text: str, announced: date) -> tuple[Optional[date], str]:
    """Pure: (effective date, OPEN / CLOSE) stated in the text; the date after "effective" wins, else the first
    future date. (None, OPEN) when none is stated."""
    ds = [(p, d) for p, d in dates_in(text, announced) if announced < d <= announced + timedelta(days=120)]
    if not ds:
        return None, "OPEN"
    for m in re.finditer(r"\beffective\b|\btakes? effect\b|\btaking effect\b|\bwith effect from\b", text, re.I):
        near = [d for p, d in ds if m.start() < p <= m.end() + 110]
        if near:
            return near[0], timing_of(text[max(0, m.start() - 20):m.end() + 130])
    return ds[0][1], timing_of(text)


def parse_notice(text: str, announced: date) -> dict:
    """Pure: an issuer's own notice or a headline -> {status, reason, additions: [{index_name, effective_date,
    effective_timing, effective_stated}]}. An addition needs the join verb before the index in one clause, and either
    a future form ("will join", "to be added to", "adds X to") or a stated effective date after the notice."""
    text = _plain(text)
    adds, reasons = {}, []
    for s in re.split(r"(?<=[a-z0-9)][.!?;])\s+(?=[A-Z\"'(])|[;|]\s+", text):
        ms = index_mentions(s)
        if not ms:
            continue
        if NOT_EQUITY.search(s):
            reasons.append("bond / commodity index")
            continue
        if REWEIGHT.search(s):
            reasons.append("share-count / weighting change")
            continue
        if SPECULATION.search(s):
            reasons.append("speculative or preliminary wording")
            continue
        removed = {n for a, _, n in ms if REMOVED.search(_before(s, a, ms)) and not _adds(_before(s, a, ms))}
        for a, _, name in ms:
            if name in removed:
                reasons.append(f"deletion from the {name}")
                continue
            pre = s[:a]
            fut, done = list(FUTURE.finditer(pre)), list(DONE.finditer(pre))
            if not fut and not done and not re.search(r"\binclusion\b", s[a:a + 60], re.I):
                reasons.append("no addition stated")
                continue
            if fut or done:
                last = max(m.end() for m in fut + done)
                if a - last > 110 or REMOVED.search(pre[last:]):
                    reasons.append(f"deletion from the {name}" if REMOVED.search(pre[last:]) else "no addition stated")
                    continue
            eff, timing = effective_in(s, announced)
            if eff is None:
                eff, timing = effective_in(text, announced) if re.search(r"\beffective\b|take effect", text, re.I) else (None, "OPEN")
            if eff is None and not fut:
                reasons.append("already included (no future effective date)")
                continue
            if is_demotion(name, removed):
                reasons.append(f"demotion into the {name}")
                continue
            adds.setdefault(name, {"index_name": name, "effective_timing": timing, "effective_stated": eff is not None,
                                   "effective_date": eff or add_sessions(announced, DEFAULT_SESSIONS)})
    if not adds:
        return {"status": NO_SIGNAL, "additions": [], "reason": reasons[0] if reasons else "no covered index named"}
    return {"status": HIT, "additions": list(adds.values()), "reason": None}


def _adds(clause: str) -> bool:
    """Pure: the clause's last add / remove verb is an add."""
    a = [m.start() for rx in (FUTURE, DONE) for m in rx.finditer(clause)]
    r = [m.start() for m in REMOVED.finditer(clause)]
    return bool(a) and (not r or max(a) > max(r))


def _before(s: str, a: int, ms) -> str:
    """Pure: the text between the previous index mention and this one (this mention's own clause)."""
    prev = [e for _, e, _ in ms if e <= a]
    return s[max(prev) if prev else 0:a]


HEAD_CO = re.compile(r"^(?:\W*(?:BRIEF|UPDATE|IN BRIEF|Nasdaq (?:Announces|Says)|FTSE Russell Says)\W+)?(?P<co>[A-Z0-9£].{1,80}?)\s+"
                     r"(?i:(?:(?:stocks?|shares|is|are|plc)\s+)*(?:(?:set|due|confirmed|selected)\s+)?(?:to|will)\s+"
                     r"(?:join|enter|be\s+(?:added|included|promoted)))\b")
NOT_A_NAME = re.compile(r"\b(?:stocks|firms|companies|these|which|who|how|why|when|what|watch|two|three|four|five|six|\d+)\b", re.I)
HEAD_ADDS = re.compile(r"\bMSCI\b.*?\badds\s+(?P<co>.{2,60}?)\s+to\s+(?:its\s+|the\s+)?(?:MSCI\s+)?(?P<ix>World|ACWI|Emerging Markets)\b(?P<rest>.*)")


def parse_headline(title: str, announced: date) -> list[dict]:
    """Pure: a news headline -> [{company, index_name, ...}], definite statements only; "A, B and C to join" is three."""
    t = _plain(re.sub(r"\s+-\s+[^-]{2,60}$", "", htmllib.unescape(title or "")))
    m = HEAD_ADDS.search(t)
    if m:
        name = f"MSCI {m['ix']}"
        if DERIVED.search(m["rest"]) or SPECULATION.search(t) or NOT_A_NAME.search(m["co"]):
            return []
        eff, timing = effective_in(t, announced)
        return [{"company": co, "index_name": name, "effective_date": eff or add_sessions(announced, DEFAULT_SESSIONS),
                 "effective_timing": timing, "effective_stated": eff is not None} for co in _names(m["co"])]
    clause = re.split(r"[;|]\s+", t)[0]
    c = HEAD_CO.search(clause)
    if not c or NOT_A_NAME.search(c["co"]):
        return []
    r = parse_notice(clause, announced)
    return [{"company": co, **a} for a in r["additions"] for co in _names(c["co"])]


def _names(s: str) -> list[str]:
    """Pure: 'GM, Hilton and Medline' -> three names; without a comma "and" belongs to the name (Marks and Spencer)."""
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", s) if "," in s else [s]
    return [p for p in (x.strip(" ,'\"") for x in parts) if name_tokens(p)]


def corroborate(items: list[dict]) -> list[dict]:
    """Pure: headlines [{at, date_only, outlet, link, title, ...}] -> documents. A headline is not the provider's notice, so an
    addition counts only once two different outlets have reported it within a week, timed at the second report. The
    effective date is the one stated by then; a headline that states it later becomes a second document (a date change)."""
    seen: dict[tuple, dict] = {}
    docs = []
    for it in sorted(items, key=lambda x: x["at"]):
        for n in parse_headline(it["title"], it["at"].date()):
            k = (name_tokens(n["company"])[0], n["index_name"])
            g = seen.get(k)
            if g is None or it["at"] - g["last"] > timedelta(days=7):
                g = seen[k] = {"outlets": set(), "stated": None, "sent": False, "dated": False}
            g["outlets"].add(re.sub(r"\W+", "", (it["outlet"] or "").lower()))
            g["last"] = it["at"]
            g["stated"] = g["stated"] or (n if n["effective_stated"] else None)
            if len(g["outlets"]) < 2 or (g["sent"] and (g["dated"] or not g["stated"])):
                continue
            use = {**n, **({x: g["stated"][x] for x in ("effective_date", "effective_timing", "effective_stated")} if g["stated"] else {})}
            g["sent"], g["dated"] = True, bool(g["stated"])
            docs.append({"url": it["link"], "announced": it["at"], "date_only": it["date_only"], "headline": _plain(it["title"]),
                         "source": "news", "notices": [use]})
    return docs


class _Tables(HTMLParser):
    """Every table as rows of cells (a cell's block-level line breaks kept as \\n), plus the text before each table."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._row, self._cell, self._lead, self._depth = [], None, None, [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            self.tables.append({"lead": re.sub(r"\s+", " ", " ".join(self._lead)).strip(), "rows": []})
            self._lead = []
        elif tag == "tr" and self._depth:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag in ("br", "p", "li", "div") and self._cell is not None:
            self._cell.append("\n")

    def handle_endtag(self, tag):
        if tag == "table" and self._depth:
            self._depth -= 1
        elif tag in ("td", "th") and self._cell is not None:
            lines = [re.sub(r"\s+", " ", x).strip() for x in "".join(self._cell).split("\n")]
            self._row.append("\n".join(x for x in lines if x))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self.tables:
                self.tables[-1]["rows"].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        elif not self._depth:
            self._lead.append(data)


def tables(page: str) -> list[dict]:
    p = _Tables()
    p.feed(re.sub(r"<(script|style)\b.*?</\1>", " ", page or "", flags=re.S | re.I))
    return p.tables


ADD_HEAD = re.compile(r"^(?:additions?|inclusions?(?: of)?|added)\s*:?$", re.I)
DEL_HEAD = re.compile(r"^(?:deletions?|exclusions?(?: of)?|deleted|removed)\s*:?$", re.I)


def table_moves(page: str, family: re.Pattern) -> list[dict]:
    """Pure: Addition | Deletion tables -> [{index, action, name}]. The index of a row is its own label cell, else
    the heading right before the table; both in full, so "DAX 50 ESG" is never read as the DAX."""
    out = []
    for t in tables(page):
        lead = re.search(rf"(?:{family.pattern})(?:\s+[\w&+]+)*\W*$", _plain(t["lead"])[-80:])
        current, cols = (_index_label(lead.group(0)) if lead else None), {}
        for row in t["rows"]:
            heads = {i: ("add" if ADD_HEAD.match(_plain(c)) else "del" if DEL_HEAD.match(_plain(c)) else None) for i, c in enumerate(row)}
            if any(heads.values()):
                cols = {i: h for i, h in heads.items() if h}
                continue
            if not cols:
                continue
            label = next((_plain(c) for i, c in enumerate(row) if i not in cols and family.search(_plain(c))), None)
            current = _index_label(label) if label else current
            for i, h in cols.items():
                for name in (row[i].split("\n") if i < len(row) else []):
                    if _plain(name) and _plain(name) not in ("-", "–", "None", "n/a"):
                        out.append({"index": current, "action": h, "name": _plain(name)})
    return out


def _index_label(s: str) -> str:
    return re.sub(r"\s*\bIndex\b\W*$|\W+$", "", s).strip()


TZ = {"EST": -5, "EDT": -4, "ET": -5}


def parse_sp(page: str, announced: Optional[datetime] = None) -> dict:
    """Pure: an S&P DJI release -> {announced, additions: [{ticker, company, index_name, effective_date, ...}],
    skipped: [reason]} from its "Effective Date / Index Name / Action / Company Name / Ticker" table."""
    m = re.search(r"DATE:\s*(\d{4}-\d\d-\d\d \d\d:\d\d):\d\d\s+(EST|EDT|ET)", page or "")
    if m:
        announced = (datetime.fromisoformat(m[1]) - timedelta(hours=TZ[m[2]])).replace(tzinfo=timezone.utc)
    m = re.search(r'<meta name="date" content="(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)Z"', page or "")   # PR Newswire
    if m:
        announced = datetime.fromisoformat(m[1]).replace(tzinfo=timezone.utc)
    rows, cols = [], None
    for t in tables(page):
        for r in t["rows"]:
            cells = [_plain(c.replace("\n", " ")) for c in r]
            low = [c.lower() for c in cells]
            if "action" in low and "ticker" in low:
                cols = {k: next((i for i, c in enumerate(low) if c.startswith(k)), None) for k in ("effective", "index", "action", "company", "ticker")}
                continue
            if cols and None not in cols.values() and len(cells) > max(cols.values()):
                rows.append({k: cells[i] for k, i in cols.items()})
    ref = announced.date() if announced else date.today()
    out, skipped = [], []
    removed: dict[str, set] = {}
    for r in rows:
        ix = match_index(r["index"])
        if ix and r["action"].lower().startswith("delet"):
            removed.setdefault(r["ticker"].upper(), set()).add(ix)
    timing = timing_of(text_of(page))
    for r in rows:
        ix, t = match_index(r["index"]), r["ticker"].upper()
        if not ix or not r["action"].lower().startswith("addit") or not t:
            continue
        if is_demotion(ix, removed.get(t, ())):
            skipped.append(f"{t}: demotion into the {ix}")
            continue
        ds = dates_in(r["effective"], ref)
        eff = ds[0][1] if ds else None
        out.append({"ticker": us_symbol(t), "company": r["company"], "index_name": ix, "effective_timing": timing,
                    "effective_stated": eff is not None, "effective_date": eff or add_sessions(ref, DEFAULT_SESSIONS)})
    return {"announced": announced, "additions": out, "skipped": skipped, "rows": len(rows)}


STOXX_CELL = re.compile(r"^(?P<name>.+?)\s*\((?P<cc>[A-Z]{2}),\s*(?P<sector>.+),\s*(?P<ric>[A-Za-z0-9]+\.[A-Z]+\d?)\)$")
DAX_FAMILY = re.compile(r"\b(?:MDAX|SDAX|TecDAX|DAX)\b")


def parse_stoxx(title: str, body: str, announced: date) -> list[dict]:
    """Pure: one STOXX feed item -> additions to the DAX, EURO STOXX 50 or STOXX Europe 600 only."""
    title, text = _plain(title), text_of(body)
    eff, timing = effective_in(_plain(text), announced)
    base = {"effective_timing": timing, "effective_stated": eff is not None, "effective_date": eff or add_sessions(announced, DEFAULT_SESSIONS)}
    if NOT_EQUITY.search(title) or not re.search(r"composition|adjustment|review", title, re.I):
        return []
    if DAX_FAMILY.search(title):
        return [{**base, "company": m["name"], "index_name": "DAX", "country": "DE"}
                for m in table_moves(body, DAX_FAMILY) if m["action"] == "add" and m["index"] == "DAX"]
    ix = match_index(title)
    if ix not in ("STOXX Europe 600", "EURO STOXX 50"):
        return []
    out = []
    for m in table_moves(body, re.compile("(?!)")):
        c = STOXX_CELL.match(m["name"])
        if m["action"] == "add" and c:
            out.append({**base, "company": c["name"], "index_name": ix, "country": c["cc"], "ric": c["ric"]})
    return out


CAC_FAMILY = re.compile(r"CAC\s+(?:40|Next 20|Large 60|Mid 60|Small|Mid & Small|All-Tradable)|SBF 120")


def parse_euronext(page: str, announced: date) -> list[dict]:
    """Pure: a CAC family review release -> additions to the CAC 40."""
    eff, timing = effective_in(_plain(text_of(page)), announced)
    return [{"company": m["name"], "index_name": "CAC 40", "country": "FR", "effective_timing": timing,
             "effective_stated": eff is not None, "effective_date": eff or add_sessions(announced, DEFAULT_SESSIONS)}
            for m in table_moves(page, CAC_FAMILY) if m["action"] == "add" and m["index"] == "CAC 40"]


def parse_nikkei(text: str, announced: date) -> dict:
    """Pure: the text of a Nikkei 225 constituent-change notice. The two columns run together in PDF text, so a code
    counts as an addition only when the notice's prose says that company "will be added"."""
    t = re.sub(r"\s+", " ", text or "")
    m = re.search(r"A\s?ddition\s+D\s?eletion(?P<rows>.*?)(?:Note\s?\)|In accordance|$)", t)
    if not m:
        return {"additions": [], "reason": "no Addition / Deletion table"}
    listed = re.findall(r"\b(\d{3}[0-9A-Z])\s+([A-Z][A-Z0-9&.,' -]+?)(?=\s*(?:\(\s*[\d.]+\s*\)|\s\d{3}[0-9A-Z]\s|$))", m["rows"])
    prose, added, last = t[m.end():], "", 0
    for v in re.finditer(r"will\s+be\s+(added|deleted)", prose):
        if v[1] == "added":
            added += " " + prose[last:v.start()].upper()
        last = v.end()
    key = lambda n: re.sub(r"[^A-Z0-9 ]", "", n.upper()).split()[0]  # noqa: E731
    d = re.search(r"\(\s*([A-Z][a-z]+)\s*(\d)\s?(\d?)\s*\)", t[:m.start() + 5])
    ds = dates_in(f"{d[1]} {d[2]}{d[3]}", announced) if d else []
    eff = ds[0][1] if ds and ds[0][1] > announced else None
    adds = [{"ticker": f"{c}.T", "company": n.strip(" ,."), "index_name": "Nikkei 225", "effective_timing": "OPEN",
             "effective_stated": eff is not None, "effective_date": eff or add_sessions(announced, DEFAULT_SESSIONS)}
            for c, n in listed if re.search(rf"\b{re.escape(key(n))}\b", added)]
    return {"additions": adds, "reason": None if adds else "no company the notice says will be added"}


RU_INDUSTRY = (r"(?:Industrials|Health Care|Energy|Technology|Financials|Consumer Discretionary|Consumer Staples|Utilities|Real Estate|"
               r"Basic Materials|Telecommunications)")
RU_ROW = re.compile(rf"^(?P<name>\S.*?)\s+(?P<sym>[A-Z][A-Z.]{{0,5}})\s+{RU_INDUSTRY}\s*$")


def parse_russell(text: str) -> list[tuple[str, str]]:
    """Pure: the text of a "Russell 3000 additions" PDF -> [(symbol, company)]."""
    out, seen = [], set()
    for ln in (text or "").splitlines():
        m = RU_ROW.match(ln.strip())
        if m and m["sym"] not in seen:
            seen.add(m["sym"])
            out.append((us_symbol(m["sym"]), m["name"].strip()))
    return out


def russell_schedule(page: str, today: date) -> dict:
    """Pure: LSEG's reconstitution page -> {effective, lists: [dates], base: folder URL of the PDFs}."""
    t = text_of(page)
    ref = today - timedelta(days=100)
    e = re.search(r"take effect after (?:the )?US market close on ([A-Z][a-z]+ \d{1,2})", t)
    b = re.search(r"Beginning on (.{5,160}?)\. ", t)
    links = re.findall(r'href="([^"]*?)ru3000-additions-(\d{8})\.pdf', page or "")
    year = lambda ds: [d for _, d in ds]  # noqa: E731
    lists = set(year(dates_in(b[1], ref)) if b else []) | {datetime.strptime(x, "%Y%m%d").date() for _, x in links}
    eff = year(dates_in(e[1], ref)) if e else []
    return {"effective": eff[0] if eff else None, "lists": sorted(lists), "base": links[0][0] if links else None}


def us_symbol(t: str) -> str:
    """Pure: 'BRK.B' -> Yahoo's 'BRK-B'."""
    return re.sub(r"[./]", "-", t.strip().upper())


def name_tokens(name: str) -> list[str]:
    return [w for w in re.sub(r"[^a-z0-9 ]", " ", re.sub(r"['’.]", "", (name or "").lower())).split() if w not in LEGAL]


def same_company(a: str, b: str) -> bool:
    """Pure: one name's significant words all appear in the other, starting with the same word."""
    x, y = name_tokens(a), name_tokens(b)
    return bool(x and y) and x[0] == y[0] and (set(x) <= set(y) or set(y) <= set(x))


# ---------------------------------------------------------------- ticker + liquidity

def _search(name: str) -> list[dict]:
    import yfinance as yf
    limits.host("yahoo").wait()
    return yf.Search(name, max_results=10, news_count=0).quotes


def resolve(n: dict, search: Callable = _search) -> Optional[str]:
    """The Yahoo symbol of a notice, or None. Official tickers are used as given; a company name must match the
    Yahoo listing's own name on the index's home exchange (never a guess from a similar name)."""
    if n.get("ticker"):
        return n["ticker"]
    tier = tier_of(n["index_name"])
    suffix = ".L" if tier == UK_FTSE else SUFFIX.get(n.get("country") or "")
    words = name_tokens(n["company"])
    for q in dict.fromkeys((n["company"], " ".join(words), words[0] if words else "")):
        if not q:
            continue
        for x in search(q):
            sym, nm = x.get("symbol") or "", x.get("longname") or x.get("shortname") or ""
            if x.get("quoteType") != "EQUITY" or not same_company(n["company"], nm):
                continue
            if suffix and sym.endswith(suffix):
                return sym
            if not suffix and "." not in sym and not re.fullmatch(r"[A-Z]{4}[FY]", sym):
                return sym   # a US listing (OTC foreign shares / ADRs left out)
    return None


def liquidity(sym: str, asof: date, daily: Optional[Callable] = None) -> dict:
    """{ok, reason, close, adv_usd} from the sessions up to the notice (later prices are never looked at).
    ok = None when Yahoo has no usable history (DATA_MISSING)."""
    rows = [r for r in (daily or marketdata.daily)(sym, None) if r[0] <= asof]
    liq = marketdata.liquidity_of(rows)
    if len(rows) < MIN_SESSIONS or not liq["close"]:
        return {"ok": None, "reason": f"only {len(rows)} priced sessions before the notice", "close": None, "adv_usd": None}
    cur = scorecard.currency_of(sym)
    scale = 0.01 if cur == "GBP" else 1.0      # Yahoo quotes London in pence
    adv = (liq["adv"] or 0) * scale * USD_PER.get(cur, 1.0)
    out = {"close": round(liq["close"] * scale, 4), "adv_usd": round(adv)}
    us = cur == "USD"
    if us and liq["close"] < MIN_PRICE_US:
        return {**out, "ok": False, "reason": f"price ${liq['close']:.2f} < ${MIN_PRICE_US:.2f}"}
    floor = MIN_ADV_US if us else MIN_ADV_OTHER
    if adv < floor:
        return {**out, "ok": False, "reason": f"average daily value ${adv:,.0f} < ${floor:,.0f}"}
    return {**out, "ok": True, "reason": None}


# ---------------------------------------------------------------- sources: each returns [{url, announced, date_only, notices}]

SP_RSS = "https://press.spglobal.com/index.php?s=2429&pagetemplate=rss"
SP_PRN = "https://www.prnewswire.com/news/s%26p-dow-jones-indices/?page=1&pagesize={n}"
SP_ARCHIVE = "https://press.spglobal.com/index.php?s=2429&l=100"
STOXX_FEED = "https://stoxx.com/feed/?paged={page}"
RUSSELL_PAGE = "https://www.lseg.com/en/ftse-russell/russell-reconstitution"
EURONEXT_PAGE = "https://www.euronext.com/en/about/media/euronext-press-releases"
NIKKEI_PAGE = "https://indexes.nikkei.co.jp/en/nkave/newsroom?evt%5B%5D=10016&evt%5B%5D=en&idxtag=&year={year}"
EFTS = "https://efts.sec.gov/LATEST/search-index?q={q}&forms=8-K&dateRange=custom&startdt={a}&enddt={b}"
SEC_QUERIES = ('"will be added to" "index"', '"will join the" "Nasdaq-100"', '"to join the" "index"', '"will be included in" "MSCI"',
               '"added to" "Russell"')
NEWS_QUERIES = (('intitle:"Nasdaq-100" intitle:join', "US"), ('intitle:"FTSE 100" intitle:join', "GB"),
                ('intitle:"FTSE 250" (intitle:join OR intitle:added)', "GB"), ('intitle:"FTSE SmallCap" (join OR added)', "GB"),
                ('intitle:MSCI intitle:adds', "US"), ('intitle:"MSCI World" OR intitle:"MSCI ACWI" join', "US"),
                ('intitle:"EURO STOXX 50" (intitle:join OR intitle:added)', "US"))
RNS_HEAD = re.compile(r"\bindex\b|\bFTSE\b|\bMSCI\b|\bSTOXX\b", re.I)


class Source(Exception):
    """A source that answered but could not be read (reported as DATA_MISSING)."""


def _get(url: str):
    if "sec.gov" in url:
        from .insider import _sec_get
        return _sec_get(url)
    host = "investegate" if "investegate" in url else re.sub(r"^https?://([^/]+)/.*", r"\1", url)
    limits.host(host).wait()
    return http.get(url, headers={"User-Agent": http.BOT_UA}, timeout=20)


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader
    return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(content)).pages)


def _utc(s: str) -> Optional[datetime]:
    try:
        return parsedate_to_datetime(s or "").astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def end_of_day(d: date) -> datetime:
    return datetime.combine(d, dtime(23, 59), timezone.utc)


SP_TITLE = re.compile(r"\bJoin\b|Effective Date|C O R R E C T I O N|S&P (?:500|MidCap|SmallCap)")
PRN_ITEM = re.compile(r'href="(/news-releases/[^"]+-\d+\.html)"[^>]*>\s*<h3[^>]*>\s*<small>([^<]+)</small>\s*(.*?)</h3>', re.S)


def src_sp(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    try:
        return _sp_press(now, days, get, seen)
    except Exception as exc:
        log.info("press.spglobal.com unavailable (%s): reading S&P's releases on PR Newswire", type(exc).__name__)
        return _sp_prn(now, days, get, seen)


def _sp_doc(url: str, title: str, p: dict) -> dict:
    return {"url": url, "announced": p["announced"], "date_only": False, "headline": title, "source": "sp",
            "update": bool(re.search(r"Updated|C O R R E C T I O N", title)), "notices": p["additions"], "skipped": p["skipped"]}


def _sp_prn(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    items = PRN_ITEM.findall(get(SP_PRN.format(n=25 if days <= LIVE_DAYS else 100)).text)
    if not items:
        raise Source("no releases on S&P's PR Newswire page")
    docs = []
    for href, stamp, title in items:
        title = _plain(htmllib.unescape(re.sub(r"<[^>]+>", " ", title)))
        # a correction replaces the release at the same address, so the listed time is part of what has been seen
        u = f"https://www.prnewswire.com{href}#{re.sub(r'[^0-9A-Za-z]+', '-', stamp.strip())}"
        ds = dates_in(stamp, now.date())
        listed = ds[0][1] if ds else now.date()   # "18:50 ET" alone: today
        if (now.date() - listed).days > days or u in seen or not SP_TITLE.search(title):
            continue
        p = parse_sp(get(u.split("#")[0]).text)
        p["announced"] = p["announced"] or end_of_day(listed)
        docs.append(_sp_doc(u, title, p))
    return docs


def _sp_press(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    links: dict[str, Optional[datetime]] = {}
    root = ET.fromstring(get(SP_RSS).content)
    for it in root.iter("item"):
        links[it.findtext("link") or ""] = (_utc(it.findtext("pubDate")), it.findtext("title") or "")
    if days > LIVE_DAYS:
        for u, t in re.findall(r'<a href="(https://press\.spglobal\.com/[^"]+)">([^<]+)</a>', get(SP_ARCHIVE).text):
            links.setdefault(u, (None, htmllib.unescape(t)))
    docs = []
    for u, (when, title) in links.items():
        d = re.search(r"/(\d{4}-\d\d-\d\d)-", u)
        if not d or (now.date() - date.fromisoformat(d[1])).days > days or u in seen:
            continue
        if not SP_TITLE.search(title):
            continue
        p = parse_sp(get(u).text, when)
        if not p["announced"]:
            p["announced"] = end_of_day(date.fromisoformat(d[1]))
        docs.append(_sp_doc(u, _plain(title), p))
    return docs


def src_stoxx(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    docs = []
    enc = "{http://purl.org/rss/1.0/modules/content/}encoded"
    for page in range(1, 2 if days <= LIVE_DAYS else 7):
        items = list(ET.fromstring(get(STOXX_FEED.format(page=page)).content).iter("item"))
        for it in items:
            when, u = _utc(it.findtext("pubDate")), (it.findtext("link") or "").split("?")[0]
            if not when or (now - when).days > days or u in seen:
                continue
            title = it.findtext("title") or ""
            docs.append({"url": u, "announced": when, "date_only": False, "headline": _plain(title), "source": "stoxx",
                         "notices": parse_stoxx(title, it.findtext(enc) or "", when.date())})
        if not items or (_utc(items[-1].findtext("pubDate")) or now) < now - timedelta(days=days):
            break
    return docs


def src_russell(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    s = russell_schedule(get(RUSSELL_PAGE).text, now.date())
    if not s["effective"] or not s["base"]:
        raise Source("no effective date or addition list on LSEG's reconstitution page")
    docs, have = [], set()
    for d in s["lists"]:
        u = urljoin(RUSSELL_PAGE, f"{s['base']}ru3000-additions-{d:%Y%m%d}.pdf")
        when = datetime.combine(d, dtime(23, 0), timezone.utc)   # LSEG posts the Friday lists after the US close
        if when > now or d >= s["effective"] or (now.date() - d).days > days or u in seen:
            continue
        try:
            rows = parse_russell(_pdf_text(get(u).content))
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 404:
                continue   # no list was posted under that date
            raise
        if not rows:
            raise Source(f"no rows read from {u.rsplit('/', 1)[-1]}")
        docs.append({"url": u, "announced": when, "date_only": False, "headline": f"Russell 3000 additions, list of {d:%d %b %Y}", "source": "russell",
                     "notices": [{"ticker": t, "company": c, "index_name": "Russell 3000", "effective_date": s["effective"],
                                  "effective_timing": "CLOSE", "effective_stated": True} for t, c in rows if t not in have]})
        have |= {t for t, _ in rows}
    return docs


def src_euronext(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    docs, page = [], get(EURONEXT_PAGE).text
    for ts, href, title in re.findall(r'<time datetime="([^"]+)".*?<a href="([^"]+)"[^>]*>([^<]*)</a>', page, re.S):
        when, u = datetime.fromisoformat(ts.replace("Z", "+00:00")), urljoin(EURONEXT_PAGE, href)
        if "CAC" not in title or "review" not in title or (now - when).days > days or u in seen:
            continue
        docs.append({"url": u, "announced": when, "date_only": False, "headline": _plain(htmllib.unescape(title)), "source": "euronext",
                     "notices": parse_euronext(get(u).text, when.date())})
    return docs


def src_nikkei(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    docs = []
    years = {now.year, (now - timedelta(days=days)).year}
    for y in sorted(years):
        for href, title in re.findall(r'<a[^>]+href="([^"]+/(?:\d{8})E_\d+\.pdf)"[^>]*>(.*?)</a>', get(NIKKEI_PAGE.format(year=y)).text, re.S):
            title, u = text_of(title), urljoin(NIKKEI_PAGE, href)
            d = datetime.strptime(re.search(r"/(\d{8})E_", href)[1], "%Y%m%d").date()
            if not re.search(r"^Changes? (?:to|in) the Nikkei (?:Stock Average|225)(?: constituents?)?$", title, re.I) \
                    or (now.date() - d).days > days or u in seen:
                continue
            r = get(u)
            when = _utc(getattr(r, "headers", {}).get("last-modified")) or end_of_day(d)
            docs.append({"url": u, "announced": when if when.date() == d else end_of_day(d), "date_only": False, "headline": title,
                         "source": "nikkei", "notices": parse_nikkei(_pdf_text(r.content), d)["additions"]})
    return docs


def src_rns(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    from .uk_rns import TODAY_URL, parse_today
    docs = []
    for page in range(1, 13):
        rows = parse_today(get(TODAY_URL.format(page=page)).text)
        if page == 1 and not rows:
            raise Source("no announcement table on Investegate's page")
        for r in rows:
            if (now - r["released_utc"]).days > days or r["url"] in seen or not RNS_HEAD.search(r["headline"]):
                continue
            if re.search(r"review|index series", r["headline"], re.I) or r["epic"] in ("LSEG", "LSE"):
                continue   # an index-wide notice is not about the company that released it
            p = parse_notice(r["headline"] + ". " + text_of(get(r["url"]).text), r["released_utc"].date())
            docs.append({"url": r["url"], "announced": r["released_utc"], "date_only": False, "headline": r["headline"], "source": "rns",
                         "notices": [{"ticker": f"{r['epic']}.L", "company": r["epic"], **a} for a in p["additions"]]})
        if not rows or rows[-1]["released_utc"].date() < now.date() or rows[-1]["url"] in seen:
            break
    return docs


def src_sec(now: datetime, days: int, get: Callable, seen) -> list[dict]:
    a, b = (now - timedelta(days=min(days, 90))).date().isoformat(), now.date().isoformat()
    docs, urls, failed = [], {}, 0
    for q in SEC_QUERIES:
        try:
            hits = get(EFTS.format(q=quote_plus(q), a=a, b=b)).json()["hits"]["hits"]
        except Exception as exc:
            failed, last = failed + 1, exc
            continue
        for h in hits:
            s = h.get("_source") or {}
            m = re.search(r"\(([A-Z][A-Z.-]{0,6})(?:,[^)]*)?\)\s+\(CIK 0*(\d+)\)", (s.get("display_names") or [""])[0])
            if m and {"7.01", "8.01"} & set(s.get("items") or []):
                acc, doc = h["_id"].split(":", 1)
                urls.setdefault(f"https://www.sec.gov/Archives/edgar/data/{m[2]}/{acc.replace('-', '')}/{doc}", (m[1], s))
    if failed == len(SEC_QUERIES):
        raise last
    for u, (t, s) in [x for x in urls.items() if x[0] not in seen][:40]:
        filed = date.fromisoformat(s["file_date"])
        p = parse_notice(text_of(get(u).text), filed)
        docs.append({"url": u, "announced": end_of_day(filed), "date_only": True, "headline": f"8-K Item {'/'.join(s.get('items') or [])}",
                     "source": "sec", "notices": [{"ticker": us_symbol(t), "company": re.sub(r"\s*\(.*", "", s["display_names"][0]), **x} for x in p["additions"]]})
    return docs


def src_news(now: datetime, days: int, get: Callable, seen, search: Optional[Callable] = None) -> list[dict]:
    from ..sources import news
    found, failed = {}, 0
    for q, geo in NEWS_QUERIES:
        items = (search or news.search)(q, days=max(2, min(days, 90)), geo=geo)
        if items is None:
            failed += 1
            continue
        for it in items:
            when = it.get("published")
            when = datetime.fromisoformat(str(when).replace("Z", "+00:00")) if when and not isinstance(when, datetime) else when
            if not when:
                continue
            when = when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
            day = (when.hour, when.minute, when.second) in ((7, 0, 0), (8, 0, 0))   # Google's date-only stamp
            when = end_of_day(when.date()) if day else when
            found[it["link"]] = {"at": when, "date_only": day, "title": it["title"], "outlet": it.get("source") or "", "link": it["link"]}
    if failed == len(NEWS_QUERIES):
        raise Source("every Google News query failed")
    return [d for d in corroborate(list(found.values())) if d["url"] not in seen]


SOURCES = {"sp": src_sp, "stoxx": src_stoxx, "russell": src_russell, "euronext": src_euronext, "nikkei": src_nikkei,
           "rns": src_rns, "sec": src_sec, "news": src_news}
FAST_SOURCES = ("sp", "stoxx", "rns")
OFFICIAL = ("sp", "stoxx", "russell", "euronext", "nikkei")


def collect(now: datetime, days: int, get: Callable, seen, names=tuple(SOURCES)) -> tuple[list[dict], dict]:
    """([documents], {source: "OK (n)" / "DATA_MISSING: why"}). One source failing never stops another."""
    def one(name):
        try:
            return name, SOURCES[name](now, days, get, seen), None
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return name, [], str(exc) if isinstance(exc, Source) else f"HTTP {code}" if code else type(exc).__name__
    docs, status = [], {}
    with cf.ThreadPoolExecutor(max_workers=len(names), thread_name_prefix="index") as ex:
        for name, ds, err in ex.map(one, names):
            docs += ds
            status[name] = f"{DATA_MISSING}: {err}" if err else f"OK ({len(ds)} new)"
            if err:
                log.warning("[WARN] index source %s: %s", name, err)
    rank = {n: i for i, n in enumerate(SOURCES)}
    return sorted(docs, key=lambda d: (d["announced"], rank[d["source"]])), status


# ---------------------------------------------------------------- the engine

def family_key(ticker: str, index_name: str) -> tuple:
    """Russell 1000 / 2000 / 3000 membership is one event; every other index is its own."""
    return ticker, "RUSSELL" if INDEXES.get(index_name, ("", "", 0))[1] == "RUSSELL" else index_name


def plan(announced: datetime, effective: date, ticker: str, now: datetime) -> tuple[str, datetime]:
    """Pure: (trade_mode, alert_utc) of an addition (see the module docstring)."""
    live = now - announced <= timedelta(days=LIVE_DAYS)
    first = scorecard.next_close_utc(announced, ticker)
    alert = now if live and first and now >= first else announced
    entry = scorecard.next_close_utc(alert, ticker)
    if entry is None or entry.date() >= effective:
        return scorecard.WATCH, alert
    return ("LIVE" if live else scorecard.BACKFILL), alert


def alert_text(r: dict) -> tuple[str, str]:
    """Pure: (title, body) of the push."""
    stated = "stated in the notice" if r["effective_stated"] == "yes" else f"not stated: +{DEFAULT_SESSIONS} trading days assumed"
    lines = [f"{r['company']} joins the {r['index_name']} ({r['index_tier']})",
             f"Effective {r['effective_date']} ({r['effective_timing'].lower()}; {stated})",
             "Too late to trade: the first close is not before the effective date" if r["trade_mode"] == scorecard.WATCH
             else f"Paper trade: £{scorecard.STAKE_GBP:,.0f} at the next close, sold at the {r['effective_date']} close",
             f"Price {r['close']} {scorecard.currency_of(r['ticker'])} | average daily value ${r['adv_usd']:,.0f}"]
    if r["source"] == "news":
        lines.append("Source: news headline (the index provider's own notice cannot be read automatically): check it")
    return f"[INDEX ADDITION] {r['ticker']} -> {r['index_name']} (effective {r['effective_date']})", "\n".join(lines + [r["url"]])


def _default_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body, urgent=True)


def push(rows: list[dict], send: Callable) -> int:
    """One push per ticker (a second index it joins in the same notice goes in the body); a reconstitution list longer
    than MAX_SINGLE_PUSHES goes out as one combined push. Marks each row's `alerted`."""
    from ..notify import push_signal
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["ticker"], []).append(r)
    msgs = []
    if len(by) > MAX_SINGLE_PUSHES:
        names = ", ".join(f"{t} ({'/'.join(x['index_name'] for x in rs)}, eff {rs[0]['effective_date']})" for t, rs in by.items())
        msgs.append((rows, f"[INDEX ADDITION] {len(by)} new additions", names[:3500]))
    else:
        for rs in by.values():
            title, body = alert_text(rs[0])
            msgs.append((rs, title, body + ("\nAlso joins: " + ", ".join(x["index_name"] for x in rs[1:]) if rs[1:] else "")))
    sent = 0
    for rs, title, body in msgs:
        try:
            n = push_signal(send, {"type": INDEX_INCLUSION}, title, body, set())
        except Exception as exc:
            log.error("push failed for %s: %s", rs[0]["ticker"], type(exc).__name__)
            n = 0
        sent += n
        for r in rs:
            r["alerted"] = bool(n)
    return sent


def process(docs: list[dict], ledger_rows: list[dict], now: datetime, resolve_fn: Callable = resolve,
            liquidity_fn: Callable = liquidity) -> dict:
    """Turn documents into ledger rows. {rows, updates, rejected: [{ticker, company, index_name, reason}], done: [url], retry: [url]}"""
    known: dict[tuple, dict] = {}
    for r in ledger_rows:
        known[family_key(r.get("ticker") or "", r.get("index_name") or "")] = r
    out = {"rows": [], "updates": [], "rejected": [], "done": [], "retry": [], "duplicates": 0}
    jobs = [(d, n) for d in docs for n in d["notices"]]

    def look(job):
        d, n = job
        try:
            t = resolve_fn(n)
            return (t, liquidity_fn(t, d["announced"].date()), None) if t else (None, None, "no matching Yahoo listing")
        except Exception as exc:
            return None, None, f"{DATA_MISSING}: Yahoo {type(exc).__name__}"
    with cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="index-px") as ex:
        looked = list(ex.map(look, jobs))
    retry = set()
    for (d, n), (t, liq, err) in zip(jobs, looked):
        base = {"ticker": t or n.get("ticker") or "", "company": n["company"], "index_name": n["index_name"], "source": d["source"]}
        if err or liq["ok"] is None:
            out["rejected"].append({**base, "reason": err or f"{DATA_MISSING}: {liq['reason']}"})
            if DATA_MISSING in (err or DATA_MISSING):
                retry.add(d["url"])
            continue
        announced = min(d["announced"], now)
        k, eff = family_key(t, n["index_name"]), n["effective_date"]
        old = known.get(k)
        if old and abs((date.fromisoformat(old["date"][:10]) - announced.date()).days) <= DEDUPE_DAYS:
            out["duplicates"] += 1
            if (d.get("update") or old.get("effective_stated") == "no") and n["effective_stated"] and old["effective_date"] != eff.isoformat():
                u = {**{f: old.get(f) for f in FIELDS}, "type": UPDATE, "trade_mode": scorecard.WATCH, "effective_date": eff.isoformat(),
                     "effective_timing": n["effective_timing"], "effective_stated": "yes", "date": announced.date().isoformat(),
                     "alert_utc": announced.isoformat(timespec="minutes"), "announced_utc": announced.isoformat(timespec="minutes"),
                     "run_utc": now.isoformat(timespec="minutes"), "source": d["source"], "headline": d["headline"][:160], "url": d["url"], "alerted": False}
                out["updates"].append(u)
                known[k] = {**old, "effective_date": eff.isoformat()}
            continue
        if not liq["ok"]:
            out["rejected"].append({**base, "reason": f"illiquid: {liq['reason']}"})
            continue
        if eff < announced.date():
            out["rejected"].append({**base, "reason": f"already effective {eff}"})
            continue
        mode, alert = plan(announced, eff, t, now)
        row = {"date": alert.date().isoformat(), "run_utc": now.isoformat(timespec="minutes"), "alert_utc": alert.isoformat(timespec="minutes"),
               "ticker": t, "type": INDEX_INCLUSION, "company": n["company"], "index_name": n["index_name"], "index_tier": tier_of(n["index_name"]),
               "effective_date": eff.isoformat(), "effective_timing": n["effective_timing"], "effective_stated": "yes" if n["effective_stated"] else "no",
               "announced_utc": d["announced"].date().isoformat() if d["date_only"] else announced.isoformat(timespec="minutes"),
               "source": d["source"], "headline": d["headline"][:160], "url": d["url"], "close": liq["close"], "adv_usd": liq["adv_usd"],
               "trade_mode": mode, "alerted": False}
        known[k] = row
        out["rows"].append(row)
    out["retry"] = sorted(retry)
    out["done"] = [d["url"] for d in docs if d["url"] not in retry]
    return out


def state_path(data_dir=None):
    return store.state_path("index_inclusion", data_dir)


def ledger_path(data_dir=None):
    return store.ledger_path("index_inclusion", data_dir)


def scan(dry_run: bool = False, now: Optional[datetime] = None, backfill_days: int = 0, data_dir=None, get: Callable = _get,
         send: Callable = _default_send, names=tuple(SOURCES), resolve_fn: Callable = resolve, liquidity_fn: Callable = liquidity,
         tries: Optional[dict] = None, collect_fn: Callable = collect) -> dict:
    """One pass over the sources. A dry run prints the pushes and writes and sends nothing."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sp, lp = state_path(data_dir), ledger_path(data_dir)
    st = store.load(sp)
    st["seen"] = {u: d for u, d in (st.get("seen") or {}).items() if (now.date() - date.fromisoformat(d)).days <= SEEN_DAYS}
    tries = tries if tries is not None else {}
    docs, status = collect_fn(now, max(backfill_days, LIVE_DAYS), get, set() if backfill_days else set(st["seen"]), names)
    res = process(docs, store.read_ledger(lp), now, resolve_fn, liquidity_fn)
    fresh = [r for r in res["rows"] if r["trade_mode"] != scorecard.BACKFILL and
             now - datetime.fromisoformat(r["alert_utc"]) <= timedelta(days=LIVE_DAYS)]
    sent = 0
    if dry_run:
        for r in fresh:
            title, body = alert_text(r)
            print(f"[dry-run] would push (urgent): {title}\n  " + body.replace("\n", "\n  "))
    elif fresh:
        sent = push(fresh, send)
    for u in res["retry"]:
        tries[u] = tries.get(u, 0) + 1
    summary = {"run_utc": now.isoformat(timespec="minutes"), "dry_run": dry_run, "backfill_days": backfill_days, "sources": status,
               "tickers": sum(len(d["notices"]) for d in docs), "documents": len(docs),
               "hits": [f"{r['ticker']}:{r['index_name']}" for r in res["rows"]], "updates": len(res["updates"]),
               "live": sum(r["trade_mode"] == "LIVE" for r in res["rows"]), "backfilled": sum(r["trade_mode"] == scorecard.BACKFILL for r in res["rows"]),
               "too_late": sum(r["trade_mode"] == scorecard.WATCH for r in res["rows"]), "duplicates_suppressed": res["duplicates"],
               "data_missing": sorted(k for k, v in status.items() if v.startswith(DATA_MISSING)), "rejected": len(res["rejected"]), "pushes_sent": sent}
    if not dry_run:
        rows = res["rows"] + res["updates"]
        if rows:
            store.append_ledger(rows, lp, FIELDS)
        today = now.date().isoformat()
        for u in res["done"] + [u for u in res["retry"] if tries[u] >= MAX_TRIES]:
            st["seen"][u] = today
        for r in res["rows"]:
            st["alerted"][f"{INDEX_INCLUSION}:{r['ticker']}"] = r["date"]
        st["last_run"] = summary
        store.save(st, sp)
    return {"summary": summary, "rows": res["rows"], "updates": res["updates"], "rejected": res["rejected"], "docs": docs}


def watch(*, duration_minutes: float = 0, interval_seconds: float = INTERVAL_S, max_iterations: Optional[int] = None,
          until_utc: Optional[str] = None, dry_run: bool = False, backfill_days: int = 0, now_fn: Optional[Callable] = None,
          clock: Callable = time.monotonic, sleep: Callable = time.sleep, scan_fn: Callable = scan, **kw) -> dict:
    """Warm loop: a pass every 5 minutes (one pass without --duration-minutes). S&P, STOXX and RNS are read on every pass,
    the slower-moving sources on every 3rd."""
    from .fast_watch import _duration, run_loop
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    if dry_run or not duration_minutes:
        max_iterations = 1
    outs, tries, last_status = [], {}, {}

    def step(i: int) -> bool:
        try:
            o = scan_fn(dry_run=dry_run, now=now_fn(), backfill_days=backfill_days if i == 0 else 0, tries=tries,
                        names=tuple(SOURCES) if i % SLOW_EVERY == 0 else FAST_SOURCES, **kw)
        except Exception:
            log.exception("index-inclusion pass failed")
            return False
        last_status.update(o["summary"]["sources"])
        outs.append(o)
        return False
    n = run_loop(step, _duration(duration_minutes, until_utc, now_fn()), interval_seconds, max_iterations, clock, sleep)
    rows, rejected = [r for o in outs for r in o["rows"]], [r for o in outs for r in o["rejected"]]
    return {"iterations": n, "failed": n - len(outs), "rows": rows, "updates": [r for o in outs for r in o["updates"]], "rejected": rejected,
            "sources": last_status, "run_utc": now_fn().astimezone(timezone.utc).isoformat(timespec="minutes"), "dry_run": dry_run,
            "documents": sum(o["summary"]["documents"] for o in outs), "pushes_sent": sum(o["summary"]["pushes_sent"] for o in outs)}


def near_misses(rejected: list[dict]) -> list[dict]:
    """Pure: additions held only by the liquidity floor, for the dashboard's near-miss list."""
    out = {}
    for r in rejected:
        if r["reason"].startswith("illiquid"):
            out[r["ticker"]] = {"ticker": r["ticker"], "score": 0.9, "detail": f"joins the {r['index_name']}; held: {r['reason']}"}
    return list(out.values())[:5]


def report(out: dict) -> str:
    lines = [f"Index inclusion {out['run_utc']}{' (dry run: nothing written or sent)' if out['dry_run'] else ''}: {out['iterations']} pass(es), "
             f"{out['documents']} new document(s), {len(out['rows'])} addition(s), {len(out['updates'])} date change(s), {out['pushes_sent']} push(es)"]
    lines += [f"  source {k:9} {v}" for k, v in out["sources"].items()]
    for r in out["rows"]:
        lines.append(f"  {r['ticker']:9} -> {r['index_name']:22} eff {r['effective_date']} {r['effective_timing']:5} "
                     f"{'' if r['effective_stated'] == 'yes' else '(assumed) '}{r['trade_mode']:8} {r['announced_utc']} [{r['source']}] {r['company']}")
    why: dict[str, int] = {}
    for r in out["rejected"]:
        k = re.sub(r"[\d$.,]+", "#", r["reason"])
        why[k] = why.get(k, 0) + 1
    lines += [f"  rejected {n:4} x {k}" for k, n in sorted(why.items(), key=lambda x: -x[1])]
    return "\n".join(lines)
