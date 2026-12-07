"""UK RNS wire checker, 07:05 and 12:30 UTC: `python -m scanner watch-rns [--dry-run]`.

For the London `.L` tickers in config/universe.yaml, reads today's announcements from Investegate's
public company pages (https://www.investegate.co.uk/company/<EPIC>: date, London time, headline,
link) and the text of each of today's announcements. A browser User-Agent and a 20 s timeout are
used and requests are spaced 1 s apart. If Investegate refuses the page (non-200, timeout) or
shows no announcement table, the ticker falls back to Yahoo Finance's public RSS headline feed
(https://feeds.finance.yahoo.com/rss/2.0/headline?s=<TICKER>.L): today's items are checked for
upgrade language in their headline + summary. That feed is news *about* the company, not the RNS
text, so a PDMR purchase can only be valued from Investegate (fallback PDMR = DATA_MISSING), and a
fallback alert says where it came from. Both sources failing = DATA_MISSING (never retried,
worked around or crashed on).

  [PRE-JUMP | UK_RNS_UPGRADE]  a sentence says the business is "ahead of (market / board / ...)
                               expectations", has "raised guidance", is "trading ahead", has
                               "profit(s) ... ahead", is "stronger than expected", or is ahead of /
                               above / beating / raising "full year expectations"; that sentence
                               does not say "in line" / "below" / "unchanged", and no sentence says
                               "in line with / below ... expectations / guidance" (mixed
                               statements are not upgrades)
  [PRE-JUMP | UK_RNS_COMMERCIAL] a major commercial announcement with no upgrade language: a
                               sentence names a "contract win" / "wins a major contract" / "major
                               contract", a "distribution agreement", a "strategic partnership",
                               "record revenue(s) / sales" or "strong trading", and that sentence
                               does not say "in line" / "below" / "unchanged"; the whole text has
                               no "in line with / below ... expectations", no unchanged guidance /
                               expectations / outlook and no profit warning
                               ("profit warning", "lower than expected", "challenging trading",
                               "reduced guidance" ...). An announcement that is an upgrade alerts
                               once, as UK_RNS_UPGRADE.
  [PRE-JUMP | UK_PDMR_BUY]     a "Director/PDMR Shareholding"-type notice whose MAR transaction
                               block is an open-market purchase (awards, options, share plans,
                               remuneration-policy purchases, sales ... excluded) worth >= £50,000
                               in total (sum of price x volume). Prices in £, GBP or pence; a value
                               that cannot be parsed cleanly is DATA_MISSING.

Files: data/uk_rns_state.json (30-day dedupe) and data/uk_rns_ledger.csv, written atomically.
Push first, record second. --dry-run reads everything and writes / sends nothing.
"""
from __future__ import annotations

import html as htmllib
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .. import config, http, timing
from . import DATA_MISSING, HIT, NO_SIGNAL, squeeze, store

log = logging.getLogger(__name__)

LONDON = ZoneInfo("Europe/London")
LIST_URL = "https://www.investegate.co.uk/company/{epic}"
RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=GB&lang=en-GB"
HEADERS = {"User-Agent": http.BROWSER_UA, "Accept": "text/html,application/xhtml+xml",
           "Accept-Language": "en-GB,en;q=0.9"}
UPGRADE, PDMR_BUY, COMMERCIAL = timing.UK_RNS_UPGRADE, timing.UK_PDMR_BUY, timing.UK_RNS_COMMERCIAL
DEDUP_DAYS = 30
MIN_PDMR_GBP = 50_000
LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "released_utc", "headline", "evidence", "value_gbp", "url",
                 "squeeze", "reason", "alerted", "source"]  # source: investegate / yahoo_rss (fallback)

ROW_RE = re.compile(r"<td>(\d\d \w{3} \d{4})</td>\s*<td>([^<]+)</td>.*?class=\"announcement-link\"\s+href=\"([^\"]+)\">"
                    r"([^<]*)</a>", re.S)
POSITIVE_RE = re.compile(r"\bahead of (?:[\w'’]+\s+){0,3}?expectations\b|\braised? (?:(?:its|our|the|full[- ]year|fy\d*)\s+)*"
                         r"guidance\b|\bguidance (?:has been |is )?raised\b"
                         r"|\btrading (?:\w+\s+){0,3}?ahead\b"          # "trading ahead", "trading is now ahead"
                         r"|\bprofits? (?:[\w-]+\s+){0,3}?ahead\b"      # "profit ahead", "profit before tax ahead"
                         r"|\bstronger than (?:expected|anticipated)\b"
                         r"|\b(?:ahead of|above|exceed\w*|beat\w*|upgrad\w*|rais\w*|increas\w*)\s+(?:\S+\s+){0,4}?"
                         r"full[- ]year expectations\b", re.I)
NEGATIVE_RE = re.compile(r"\b(?:in line with|below)\s+(?:[\w'’]+\s+){0,4}?(?:expectations|guidance)\b", re.I)
IN_LINE_OR_BELOW = re.compile(r"\bin line\b|\bbelow\b|\bunchanged\b", re.I)
COMMERCIAL_RE = re.compile(r"\bcontract wins?\b|\bwins? (?:(?:a|an|its|the)\s+)?(?:\w+\s+){0,3}?contracts?\b"
                           r"|\b(?:major|significant|landmark|multi[- ]year|multi[- ]million)\s+(?:\S+\s+){0,2}?contracts?\b"
                           r"|\b(?:exclusive\s+|new\s+|global\s+|national\s+)*distribution (?:agreement|deal|partnership)\b"
                           r"|\bstrategic (?:partnership|alliance)\b"
                           r"|\bmaterial contracts?\b|\bframework agreement\b"
                           r"|\b(?:new\s+|exclusive\s+|long[- ]term\s+|multi[- ]year\s+)*supply (?:agreement|deal|contract)\b"
                           r"|\blicen[cs]ing (?:agreement|deal)\b"
                           r"|\b(?:selected|appointed|chosen) as (?:the\s+)?(?:preferred|exclusive|sole|lead) (?:supplier|partner)\b"
                           r"|\brecord (?:\w+\s+){0,2}?(?:revenues?|sales|turnover)\b"
                           r"|\bstrong (?:\w+\s+){0,2}?trading\b|\btrading (?:\w+\s+){0,2}?(?:remains |has been |was )?strong\b",
                           re.I)
UNCHANGED_RE = re.compile(r"\b(?:guidance|expectations|outlook|forecasts?)\s+(?:\w+\s+){0,3}?unchanged\b"
                          r"|\bunchanged\s+(?:\w+\s+){0,2}?(?:guidance|expectations|outlook|forecasts?)\b", re.I)
PROFIT_WARNING_RE = re.compile(r"\bprofit warning\b|\b(?:lower|weaker|worse) than (?:expected|anticipated)\b"
                               r"|\bchallenging (?:trading|market|consumer)\b|\b(?:reduc|lower|cut)\w* (?:\w+\s+){0,2}?"
                               r"(?:guidance|expectations|outlook|forecast)\b|\bshort of (?:\w+\s+){0,3}?expectations\b",
                               re.I)
PDMR_TITLE_RE = re.compile(r"PDMR|Director(?:/PDMR)?\s+Shareholding|Director(?:ate)?s?'?\s+Dealing|Director\s+Purchase",
                           re.I)
PURCHASE_RE = re.compile(r"\b(purchase|purchased|acquisition|acquired|bought|buy)\b", re.I)
EXCLUDE_RE = re.compile(r"award|option|LTIP|vest|exercis|grant|\bSIP\b|share incentive|partnership|matching|"
                        r"remuneration|dividend|DRIP|reinvest|scrip|transfer|gift|\bsale\b|\bsold\b|\bsell|dispos|"
                        r"bonus|deferred|in lieu|salary|\bfees?\b|saye|sharesave", re.I)
PAIR_RE = re.compile(r"(?:^|\s)(?:\d{1,2}\.\s+)?(?P<price>(?:£|GBP\s*)?\d[\d,]*(?:\.\d+)?\s*(?:p\b|pence\b)?|Nil\b)\s+"
                     r"(?P<vol>\d{1,3}(?:,\d{3})+|\d+)(?=\s|$)", re.I)


def _default_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body)


def _get(url: str):
    return http.get(url, headers=HEADERS, timeout=20)


# ---------------------------------------------------------------- parsing (pure)

def text_of(page: str) -> str:
    """Pure: visible text of an HTML page, whitespace collapsed."""
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", page or "", flags=re.S | re.I)
    t = htmllib.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"\s+", " ", t).strip()


def parse_list(page: str) -> list[dict]:
    """Pure: Investegate company page -> [{released_utc, headline, url}] (London time -> UTC)."""
    out = []
    for d, t, url, headline in ROW_RE.findall(page or ""):
        try:
            local = datetime.strptime(f"{d} {t.strip()}", "%d %b %Y %I:%M %p").replace(tzinfo=LONDON)
        except ValueError:
            continue
        out.append({"released_utc": local.astimezone(timezone.utc), "headline": htmllib.unescape(headline).strip(),
                    "url": url})
    return out


def upgrade(text: str) -> dict:
    """Pure: positive guidance language, with "in line" / "below" statements excluded."""
    sentences = re.split(r"(?<=[.!?;])\s+", text or "")
    pos = [s for s in sentences if POSITIVE_RE.search(s)]
    clean = [s for s in pos if not IN_LINE_OR_BELOW.search(s)]
    if not pos:
        return {"status": NO_SIGNAL, "reason": "no upgrade language"}
    if not clean:
        return {"status": NO_SIGNAL, "reason": "upgrade phrase qualified by 'in line' / 'below'"}
    neg = NEGATIVE_RE.search(text)
    if neg:
        return {"status": NO_SIGNAL, "reason": f"mixed: also says '{neg.group(0)}'"}
    s = clean[0]
    return {"status": HIT, "evidence": s[:200], "phrase": POSITIVE_RE.search(s).group(0)}


def commercial(text: str) -> dict:
    """Pure: a major commercial announcement (contract win, distribution agreement, strategic
    partnership, record revenue, strong trading), with "in line" / "unchanged" / "below" statements
    and profit warnings excluded."""
    sentences = re.split(r"(?<=[.!?;])\s+", text or "")
    pos = [s for s in sentences if COMMERCIAL_RE.search(s)]
    clean = [s for s in pos if not IN_LINE_OR_BELOW.search(s)]
    if not pos:
        return {"status": NO_SIGNAL, "reason": "no commercial-win language"}
    if not clean:
        return {"status": NO_SIGNAL, "reason": "commercial phrase qualified by 'in line' / 'below' / 'unchanged'"}
    bad = NEGATIVE_RE.search(text) or UNCHANGED_RE.search(text) or PROFIT_WARNING_RE.search(text)
    if bad:
        return {"status": NO_SIGNAL, "reason": f"mixed: also says '{bad.group(0)}'"}
    s = clean[0]
    return {"status": HIT, "evidence": s[:200], "phrase": COMMERCIAL_RE.search(s).group(0)}


def news_signals(base: dict, text: str) -> tuple[list[dict], dict]:
    """Pure: the UPGRADE or (failing that) COMMERCIAL signal of one announcement, plus the verdict
    to record for it. One announcement never alerts twice."""
    u = upgrade(text)
    if u["status"] == HIT:
        return [{**base, "type": UPGRADE, "status": HIT, "evidence": u["evidence"]}], u
    c = commercial(text)
    if c["status"] == HIT:
        return [{**base, "type": COMMERCIAL, "status": HIT, "evidence": c["evidence"]}], c
    return [], {"status": NO_SIGNAL, "reason": f"{u['reason']}; {c['reason']}"}


def _gbp(token: str, default_unit: Optional[str]) -> Optional[float]:
    t = token.strip()
    if t.lower() == "nil":
        return 0.0
    num = float(re.sub(r"[^\d.]", "", t.replace(",", "")) or "nan")
    if "£" in t or t.upper().startswith("GBP"):
        return num
    if re.search(r"(p|pence)$", t, re.I):
        return num / 100
    if default_unit == "GBP":
        return num
    if default_unit == "p":
        return num / 100
    return None  # a bare number with no unit anywhere: do not guess


def pdmr_buy(text: str, min_gbp: float = MIN_PDMR_GBP) -> dict:
    """Pure: MAR notification text -> open-market purchase value in £ (>= min_gbp = HIT)."""
    blocks = re.findall(r"Nature of the transaction(.*?)(?=Nature of the transaction|Date of the transaction|$)",
                        text or "", re.S | re.I)
    if not blocks:
        return {"status": DATA_MISSING, "reason": "no MAR transaction details found"}
    total, purchases, unparsed, kinds = 0.0, 0, 0, []
    for b in blocks:
        m = re.search(r"Price\s*\(", b, re.I) or re.search(r"\bPrice", b, re.I)
        nature = b[:m.start()] if m else b
        kinds.append(re.sub(r"^\W+|\b[a-e]\)\s*$", "", nature).strip()[:80])
        if not PURCHASE_RE.search(nature) or EXCLUDE_RE.search(nature):
            continue
        purchases += 1
        section = b[m.start():] if m else ""
        section = re.split(r"\bd\)\s*Aggregated|Aggregated information", section, maxsplit=1, flags=re.I)[0]
        if re.search(r"\$|€|\bUSD\b|\bEUR\b", section):
            unparsed += 1
            continue
        header = section[:60]
        unit = "GBP" if re.search(r"\(\s*(GBP|£)", header, re.I) else "p" if re.search(r"\(\s*(pence|p|GBX)\s*\)", header, re.I) \
            else None
        body = re.sub(r"Price\s*\([^)]*\)|Price\(s\)|Volume\(s\)|Volume|Price", " ", section, flags=re.I)
        pairs = [(_gbp(x.group("price"), unit), int(x.group("vol").replace(",", ""))) for x in PAIR_RE.finditer(body)]
        if not pairs or any(p is None for p, _ in pairs):
            unparsed += 1
            continue
        total += sum(p * v for p, v in pairs)
    total = round(total, 2)
    if not purchases:
        return {"status": NO_SIGNAL, "value_gbp": 0.0, "reason": "not an open-market purchase: " + "; ".join(kinds)}
    if total >= min_gbp:
        return {"status": HIT, "value_gbp": total, "evidence": "; ".join(kinds)}
    if unparsed:
        return {"status": DATA_MISSING, "value_gbp": total or None,
                "reason": f"{unparsed} purchase block(s) with no clean £ price x volume"}
    return {"status": NO_SIGNAL, "value_gbp": total, "reason": f"£{total:,.0f} bought (< £{min_gbp:,.0f})"}


# ---------------------------------------------------------------- one ticker

def parse_rss(xml_text) -> list[dict]:
    """Pure: Yahoo Finance RSS -> [{released_utc, headline, summary, url}]."""
    out = []
    for it in ET.fromstring(xml_text).findall("channel/item"):
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "").astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        out.append({"released_utc": when, "headline": htmllib.unescape(it.findtext("title") or "").strip(),
                    "summary": text_of(it.findtext("description") or ""), "url": it.findtext("link") or ""})
    return out


def fallback(company: dict, now: datetime, get: Callable, why: str) -> dict:
    """Investegate unavailable: today's Yahoo Finance RSS items, upgrade language only. Never raises."""
    t = company["ticker"]
    today = now.astimezone(LONDON).date()
    try:
        items = parse_rss(get(RSS_URL.format(ticker=t)).content)
    except Exception as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        return {"ticker": t, "status": DATA_MISSING, "signals": [], "checked": [], "source": "yahoo_rss",
                "reason": f"{why}; Yahoo RSS " + (f"HTTP {code}" if code else type(exc).__name__)}
    todays = [i for i in items if i["released_utc"].astimezone(LONDON).date() == today and i["released_utc"] <= now]
    signals, checked = [], []
    for i in todays:
        base = {"ticker": t, "released_utc": i["released_utc"].isoformat(timespec="minutes"), "headline": i["headline"],
                "url": i["url"], "source": "yahoo_rss"}
        sig, u = news_signals(base, i["headline"] + ". " + i["summary"])
        signals += sig
        if PDMR_TITLE_RE.search(i["headline"]):
            checked.append({**i, "status": DATA_MISSING, "reason": "PDMR via news fallback: no MAR text to value"})
        else:
            checked.append({**i, "status": u["status"], "reason": u.get("reason")})
    return {"ticker": t, "status": "OK", "signals": signals, "checked": checked, "today": len(todays),
            "source": "yahoo_rss", "reason": f"fallback: {why}"}


def check(company: dict, now: datetime, get: Callable = _get, sleep: Callable = time.sleep, pause: float = 1.0) -> dict:
    """Never raises. {"ticker", "status": OK/DATA_MISSING, "signals", "checked", "source"}."""
    t = company["ticker"]
    epic = t[:-2] if t.upper().endswith(".L") else t
    today = now.astimezone(LONDON).date()
    try:
        rows = parse_list(get(LIST_URL.format(epic=epic)).text)
    except Exception as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        return fallback(company, now, get, f"Investegate HTTP {code}" if code else f"Investegate {type(exc).__name__}")
    if not rows:
        return fallback(company, now, get, "Investegate: no announcement table")
    todays = [r for r in rows if r["released_utc"].astimezone(LONDON).date() == today and r["released_utc"] <= now]
    signals, checked = [], []
    for r in todays:
        sleep(pause)
        try:
            body = text_of(get(r["url"]).text)
        except Exception as exc:
            checked.append({**r, "status": DATA_MISSING, "reason": f"announcement {type(exc).__name__}"})
            continue
        base = {"ticker": t, "released_utc": r["released_utc"].isoformat(timespec="minutes"),
                "headline": r["headline"], "url": r["url"], "source": "investegate"}
        sig, u = news_signals(base, r["headline"] + ". " + body)
        signals += sig
        if PDMR_TITLE_RE.search(r["headline"]):
            p = pdmr_buy(body)
            if p["status"] == HIT:
                signals.append({**base, "type": PDMR_BUY, "status": HIT, "value_gbp": p["value_gbp"],
                                "evidence": p["evidence"]})
            checked.append({**r, "status": p["status"], "reason": p.get("reason"), "value_gbp": p.get("value_gbp")})
        else:
            checked.append({**r, "status": u["status"], "reason": u.get("reason")})
    return {"ticker": t, "status": "OK", "signals": signals, "checked": checked, "today": len(todays),
            "source": "investegate"}


# ---------------------------------------------------------------- run

def alert_text(s: dict) -> tuple[str, str]:
    lines = [f"{s['headline']} ({s['released_utc']}Z)"]
    if s["type"] == PDMR_BUY:
        lines.append(f"Director/PDMR open-market purchase: £{s['value_gbp']:,.0f} ({s.get('evidence')})")
    else:
        lines.append(f"\"{s['evidence']}\"")
    if s.get("source") == "yahoo_rss":
        lines.append("Source: Yahoo Finance news (Investegate unavailable): check the RNS itself")
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    lines.append(s["url"])
    return f"{timing.prefix(s['type'])} {s['ticker']}{squeeze.suffix(s.get('squeeze'))}", "\n".join(lines)


def scan(dry_run: bool = False, now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
         get: Callable = _get, sleep: Callable = time.sleep, send: Callable = _default_send, data_dir=None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    companies = [c for c in (companies if companies is not None else config.universe())
                 if c["ticker"].upper().endswith(".L")]
    sp, lp = store._dir(data_dir) / "uk_rns_state.json", store._dir(data_dir) / "uk_rns_ledger.csv"
    st = store.load(sp)
    store.prune(st, today, DEDUP_DAYS)
    results = []
    for i, c in enumerate(companies):
        if i:
            sleep(1.0)
        results.append(check(c, now, get=get, sleep=sleep))
    hits = [s for r in results for s in r["signals"]]
    for s in hits:
        s["squeeze"] = squeeze.check(s["ticker"])
    run_utc = now.isoformat(timespec="minutes")
    out = store.alert_new(hits, st, today, DEDUP_DAYS, dry_run, send, alert_text,
                          lambda s, ok: {**s, "date": today.isoformat(), "run_utc": run_utc,
                                         "squeeze": squeeze.ledger_value(s.get("squeeze")), "alerted": ok}, log)
    summary = {"run_utc": run_utc, "dry_run": dry_run, "tickers": len(companies),
               "data_missing": sorted(r["ticker"] for r in results if r["status"] == DATA_MISSING),
               "fallback": sorted(r["ticker"] for r in results if r.get("source") == "yahoo_rss"),
               "announcements_today": sum(r.get("today", 0) for r in results),
               "hits": [store.key(s) for s in hits], **{k: v for k, v in out.items() if k != "rows"}}
    if not dry_run:
        st["last_run"] = summary
        store.append_ledger(out["rows"], lp, LEDGER_FIELDS)
        store.save(st, sp)
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"UK RNS {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''}",
             f"  tickers {s['tickers']} | announcements today {s['announcements_today']} | "
             f"DATA_MISSING {s['data_missing'] or 'none'} | Yahoo RSS fallback {s.get('fallback') or 'none'}",
             f"  hits {s['hits'] or 'none'} | new {s['new'] or 'none'} | suppressed (30d) "
             f"{s['duplicates_suppressed'] or 'none'} | pushes sent {s['pushes_sent']}"]
    for r in out["results"]:
        for c in r["checked"]:
            lines.append(f"  {r['ticker']:7} {c['headline'][:50]:50} {c['status']} {c.get('reason') or ''}")
    return "\n".join(lines)
