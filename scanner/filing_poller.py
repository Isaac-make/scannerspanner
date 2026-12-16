"""Market-wide, low-latency EDGAR poller: every US filer, not just the universe.

Runs every 120 s inside the watch-insiders warm loop (fast-catalyst-watch.yml, 14:00-22:30 UTC
Mon-Fri, started by clock.yml), so a filing is read within ~2 minutes of SEC acceptance. One
pass reads EDGAR's live "getcurrent" Atom feeds:

  8-K           Item 1.01 / 7.01 by a non-universe filer, a commercial agreement or raised guidance
                named in the 8-K body or EX-99 press release (wide_net.classify_filing), and not a
                biotech / pharma under a $250M market cap (wide_net.biotech_microcap) -> WIDENET_FILING
  4             (entries handed over by the Form 4 loop, no extra request) a non-universe issuer's
                officer / director open-market purchases >= $250,000 in one filing -> WIDENET_FILING
  SCHEDULE 13D  a NEW activist 13D (not /A) whose Item 4 (purpose of transaction) states a plan to
                unlock / maximise shareholder value, pursue strategic alternatives or a sale, seek
                board seats or a proxy contest, or calls the shares undervalued  -> WIDENET_13D
                ("for investment purposes" alone, or "no present plans or proposals", never fires)
  SCHEDULE 13G  a 13G amendment whose holder's percent of class rose >= 50% (relative) over the
                filing it amends (previousAccessionNumber) to >= 7.5% of the class -> WIDENET_13G
                (routine 10-25% passive rebalances, or a jump that still leaves < 7.5%, never fire)

Every candidate must be a liquid, un-run US stock (marketdata.liquidity, cached 6 h): last close
>= $2.00, 20-session average daily dollar volume >= $2,000,000 and <= +15% over 30 days, and clear
Wide-Net's size floor (wide_net.size_gate: >= $5.00 and market cap >= $300M, cap via cap_fn). The
universe's own 8-Ks / Form 4s stay with MATERIAL_8K / INSIDER_CLUSTER (one filing, one vote).

All signals go to Wide-Net's isolated files (data/widenet_state.json + data/widenet_ledger.csv,
14-day dedupe per TYPE:ticker; accession stamps in its "seen" map, shared with wide_net's 8-K pass)
and vote in confluence as the PRE-JUMP WIDENET source. Each HIT is pushed the moment it is found
(store.InstantAlerter: push, stamp, save), then confluence runs at once so a [CONFLUENCE] push is
not left to the end of the job. Every SEC request waits at the shared <= 8/s token bucket with the
declared SEC_USER_AGENT (catalysts.insider._sec_get).

Filings before December 2024 have no XML cover page: the parser falls back to the submission text.
"""
from __future__ import annotations

import concurrent.futures as cf
import html
import logging
import re
import time
from datetime import date, datetime, timezone
from typing import Callable, Optional

from . import timing
from .catalysts import DATA_MISSING, HIT, NO_SIGNAL, store

log = logging.getLogger(__name__)

OWN_13D, OWN_13G, FILING = timing.WIDENET_13D, timing.WIDENET_13G, timing.WIDENET_FILING
INTERVAL_S = 120.0
MIN_PRICE, MIN_ADV_USD, MAX_RUN_30D = 2.0, 2_000_000.0, 15.0
MIN_13G_RAISE = 0.50            # +50% relative (e.g. 6.0% -> 9.0% of the class) ...
MIN_13G_PCT = 7.5               # ... and the holder now owns >= 7.5% of the class
MIN_FORM4_USD = 250_000.0
MAX_DOCS_PER_PASS = 24          # filing documents read per pass (the rest wait for the next pass)
MAX_FEED_PAGES = 3
WORKERS = 8
FEEDS = {"8-K": "8-K", "13D": "SCHEDULE 13D", "13G": "SCHEDULE 13G"}

ACTIVIST_RE = re.compile(
    r"\bunlock\w*\s+(?:[\w-]+\s+){0,4}?value\b"
    r"|\b(?:maximi[sz]\w*|enhanc\w*|increas\w*|improv\w*|realiz\w*|realis\w*|deliver\w*|creat\w*)\s+"
    r"(?:[\w-]+\s+){0,3}?(?:shareholder|stockholder)s?'?\s+value\b"
    r"|\bstrategic alternatives\b|\b(?:a |the )?sale of the (?:company|issuer)\b"
    r"|\bboard (?:representation|seats?|composition|refresh\w*)\b|\bseats? on the board\b"
    r"|\bnominat\w*\s+(?:[\w-]+\s+){0,4}?(?:directors?|candidates?|nominees?)\b"
    r"|\bproxy (?:contest|solicitation|fight)\b|\bundervalued\b|\bspin[- ]?off\b"
    r"|\bseparation of (?:the|its)\b", re.I)
NEGATED_RE = re.compile(
    r"\bno (?:present |current |specific )?(?:plans?|proposals?|intention)\b"
    r"|\b(?:does|do) not (?:have any |currently have any )?(?:present |current )?(?:plans?|proposals?|intend)\b"
    r"|\bnot (?:currently )?(?:intend|contemplat)\w*\b", re.I)


# ---------------------------------------------------------------- parsing (pure)

def _tags(xml: str, name: str) -> list[str]:
    vals = re.findall(rf"<(?:\w+:)?{name}>(.*?)</(?:\w+:)?{name}>", xml or "", re.S)
    return [re.sub(r"\s+", " ", html.unescape(v)).strip() for v in vals]


def _first(xml: str, name: str) -> Optional[str]:
    v = _tags(xml, name)
    return v[0] if v else None


def _num(s) -> Optional[float]:
    try:
        return float(str(s).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _max(values) -> Optional[float]:
    nums = [n for n in (_num(v) for v in values) if n is not None]
    return max(nums) if nums else None


def _cik(s) -> Optional[int]:
    n = _num(s)
    return int(n) if n else None


def normalize_accession(acc: Optional[str]) -> Optional[str]:
    """'1376474-24-000692' (leading zeros dropped in 13G XML) -> '0001376474-24-000692'."""
    m = re.fullmatch(r"\s*(\d{1,10})-?(\d{2})-?(\d{1,6})\s*", acc or "")
    return f"{int(m[1]):010d}-{m[2]}-{int(m[3]):06d}" if m else None


def parse_ownership(xml: str) -> dict:
    """Pure: a Schedule 13D / 13G primary_doc.xml -> {form, issuer_cik, issuer, filers, percent,
    shares, purpose, amendment_no, previous_accession}. Percent / shares: the largest reporting person's."""
    form = _first(xml, "submissionType") or ""
    if "13G" in form.upper():
        return {"form": form, "issuer_cik": _cik(_first(xml, "issuerCik") or _first(xml, "issuerCIK")),
                "issuer": _first(xml, "issuerName"), "filers": _tags(xml, "reportingPersonName"),
                "percent": _max(_tags(xml, "classPercent")),
                "shares": _max(_tags(xml, "reportingPersonBeneficiallyOwnedAggregateNumberOfShares")
                               or _tags(xml, "amountBeneficiallyOwned")),
                "purpose": "", "amendment_no": _cik(_first(xml, "amendmentNo")),
                "previous_accession": normalize_accession(_first(xml, "previousAccessionNumber"))}
    return {"form": form, "issuer_cik": _cik(_first(xml, "issuerCIK") or _first(xml, "issuerCik")),
            "issuer": _first(xml, "issuerName"), "filers": _tags(xml, "reportingPersonName"),
            "percent": _max(_tags(xml, "percentOfClass")), "shares": _max(_tags(xml, "aggregateAmountOwned")),
            "purpose": _first(xml, "transactionPurpose") or "", "amendment_no": None,
            "previous_accession": normalize_accession(_first(xml, "previousAccessionNumber"))}


def parse_ownership_text(text: str) -> dict:
    """Pure fallback for a pre-XML (text / HTML) 13D or 13G: Item 4 purpose and the percent of class."""
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or "")))
    form = re.search(r"CONFORMED SUBMISSION TYPE:\s*(SC 13[DG](?:/A)?|SCHEDULE 13[DG](?:/A)?)", t, re.I)
    purpose = re.search(r"Item\s*4\.?\s*[-:.]?\s*Purpose of (?:the )?Transaction\.?(.*?)(?:Item\s*5\b|$)", t, re.I)
    pct = re.findall(r"(?:Percent of class represented by amount in row \(?(?:9|11)\)?|percent of class)\D{0,40}?"
                     r"(\d{1,2}(?:\.\d+)?)\s*%", t, re.I)
    return {"form": form.group(1).upper() if form else "", "issuer_cik": None, "issuer": None, "filers": [],
            "percent": _max(pct), "shares": None, "purpose": (purpose.group(1).strip()[:6000] if purpose else ""),
            "amendment_no": None, "previous_accession": None}


def activist_purpose(purpose: str) -> dict:
    """Pure: does Item 4 state an activist plan? HIT with the sentence, NO_SIGNAL otherwise.
    A sentence that negates ("no present plans or proposals ...") never counts."""
    sentences = re.split(r"(?<=[.;:!?])\s+", purpose or "")
    for s in sentences:
        m = ACTIVIST_RE.search(s)
        if m and not NEGATED_RE.search(s):
            return {"status": HIT, "evidence": s.strip()[:240], "phrase": m.group(0)}
    if not (purpose or "").strip():
        return {"status": DATA_MISSING, "reason": "Item 4 (purpose of transaction) not found"}
    if re.search(r"\binvestment purposes?\b", purpose, re.I):
        return {"status": NO_SIGNAL, "reason": "Item 4: acquired for investment purposes (no activist plan)"}
    return {"status": NO_SIGNAL, "reason": "Item 4 states no plan to unlock shareholder value"}


def classify_13d(doc: dict) -> dict:
    form = (doc.get("form") or "").upper()
    if "/A" in form:
        return {"status": NO_SIGNAL, "reason": f"{form}: an amendment, not a new 13D"}
    return activist_purpose(doc.get("purpose") or "")


def classify_13g(doc: dict, prev: Optional[dict], min_raise: float = MIN_13G_RAISE,
                 min_pct: float = MIN_13G_PCT) -> dict:
    """Pure: a 13G/A that raises the holder's stake by >= min_raise (relative) over the filing it
    amends AND leaves it holding >= min_pct of the class (a percent of class is required)."""
    form = (doc.get("form") or "").upper()
    if "/A" not in form:
        return {"status": NO_SIGNAL, "reason": f"{form or '13G'}: an initial 13G, not a stake increase"}
    new, old = doc.get("percent"), (prev or {}).get("percent")
    basis = "% of class"
    if new is None or old is None:
        new, old, basis = doc.get("shares"), (prev or {}).get("shares"), " shares"
    if new is None or old is None:
        return {"status": DATA_MISSING, "reason": "previous 13G stake unreadable"}
    if old <= 0:
        return {"status": NO_SIGNAL, "reason": "previous stake was zero"}
    raise_ = new / old - 1
    fmt = (lambda v: f"{v:g}%") if basis.startswith("%") else (lambda v: f"{v:,.0f}")
    detail = f"stake {fmt(old)} -> {fmt(new)}{'' if basis.startswith('%') else basis} ({raise_ * 100:+.0f}%)"
    if raise_ < min_raise:
        return {"status": NO_SIGNAL, "reason": f"{detail} < +{min_raise * 100:.0f}% (a routine rebalance)"}
    if not basis.startswith("%"):
        return {"status": NO_SIGNAL, "reason": f"{detail}; percent of class unknown (needs >= {min_pct:g}%)"}
    if new < min_pct:
        return {"status": NO_SIGNAL, "reason": f"{detail}; now {new:g}% of the class (< {min_pct:g}%)"}
    return {"status": HIT, "evidence": detail, "raise_pct": round(raise_ * 100, 1)}


def liquidity_gate(liq: Optional[dict], min_price: float = MIN_PRICE, min_adv: float = MIN_ADV_USD,
                   max_run: float = MAX_RUN_30D) -> Optional[str]:
    """Pure: why this stock is not a liquid, un-run candidate (None = it is)."""
    if not liq or liq.get("error"):
        return f"price data error: {(liq or {}).get('error') or 'none'}"
    if not liq.get("close"):
        return "no price history"
    if liq["close"] < min_price:
        return f"price ${liq['close']:,.2f} < ${min_price:,.2f}"
    if liq.get("adv") is None or liq["adv"] < min_adv:
        return f"avg daily $ volume ${(liq.get('adv') or 0):,.0f} < ${min_adv:,.0f}"
    if liq.get("ret30") is None:
        return "no 30-day return"
    if liq["ret30"] > max_run:
        return f"already ran {liq['ret30']:+.1f}% in 30d (> +{max_run:g}%)"
    return None


def form4_signal(ticker: str, buys: list[dict], min_usd: float = MIN_FORM4_USD) -> dict:
    """Pure: one Form 4's officer / director open-market purchases, HIT at >= min_usd in total."""
    total = sum(b.get("usd") or 0 for b in buys)
    who = ", ".join(sorted({f"{b['owner']} ({b['role']})" for b in buys}))[:160]
    if total >= min_usd:
        return {"status": HIT, "evidence": f"{who} bought ${total:,.0f} on the open market", "total_usd": total}
    return {"status": NO_SIGNAL, "reason": f"open-market buys ${total:,.0f} < ${min_usd:,.0f}"}


# ---------------------------------------------------------------- network (injectable)

def _sec_get(url: str):
    from .catalysts.insider import _sec_get as get  # shared <= 8/s SEC bucket + SEC_USER_AGENT
    return get(url)


def _liquidity(ticker: str) -> dict:
    from . import marketdata
    return marketdata.liquidity(ticker)


def _market_cap(ticker: str) -> Optional[float]:
    from . import marketdata
    return _num(marketdata.info(ticker).get("marketCap"))


def _base(link: str) -> str:
    return (link or "").rsplit("/", 1)[0]


def ownership_doc(link: str, accession: str, get: Callable) -> dict:
    """The filing's primary_doc.xml parsed (text fallback for pre-XML filings). Raises on network failure."""
    base = _base(link)
    items = get(base + "/index.json").json()["directory"]["item"]
    names = [i["name"] for i in items]
    xml = next((n for n in names if n.lower() == "primary_doc.xml"), None) or \
        next((n for n in names if n.lower().endswith(".xml") and "xsl" not in n.lower()), None)
    if xml:
        return parse_ownership(get(f"{base}/{xml}").text)
    return parse_ownership_text(get(f"{base}/{accession}.txt").text)


def previous_doc(doc: dict, cik_hints: list, get: Callable) -> Optional[dict]:
    """The 13G an amendment amends, read from the archive folder of the issuer (or a filer)."""
    acc = doc.get("previous_accession")
    if not acc:
        return None
    for cik in [c for c in cik_hints if c]:
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}"
        try:
            return ownership_doc(base + "/x", acc, get)
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- one pass

def _signal(kind: str, e: dict, ticker: str, status: str, text: str, liq: Optional[dict] = None,
            cap: Optional[float] = None, **extra) -> dict:
    source = {"13D": "edgar_13d", "13G": "edgar_13g", "8-K": "edgar_8k", "4": "edgar_form4"}[kind]
    typ = {"13D": OWN_13D, "13G": OWN_13G}.get(kind, FILING)
    liq = liq or {}
    return {"ticker": ticker, "type": typ, "source": source, "status": status, "reason": text,
            "url": e.get("link"), "accession": e.get("accession"), "accepted_utc": e.get("updated"),
            "market": {"close": liq.get("close"), "ret30": liq.get("ret30"), "market_cap": cap,
                       "adv": liq.get("adv")}, **extra}


def evaluate(kind: str, e: dict, ticker: str, get: Callable = _sec_get, liq_fn: Callable = _liquidity,
             text_fn: Optional[Callable] = None, form4_fn: Optional[Callable] = None,
             cap_fn: Callable = _market_cap) -> dict:
    """One filing -> a Wide-Net result (HIT / NO_SIGNAL / DATA_MISSING). Never raises. The liquidity
    gate runs first, so an illiquid or already-run stock costs no SEC document request."""
    try:
        liq = liq_fn(ticker)
    except Exception as exc:
        liq = {"error": type(exc).__name__}
    why = liquidity_gate(liq)
    who = e.get("name") or ticker
    if why:
        return _signal(kind, e, ticker, NO_SIGNAL, f"{kind} {who}: {why}", liq, final=True, gated=True)
    from .wide_net import size_gate
    try:
        cap = cap_fn(ticker)
    except Exception:
        cap = None
    why = size_gate(ticker, liq.get("close"), cap)
    if why:  # below the size floor: no SEC document is read
        return _signal(kind, e, ticker, NO_SIGNAL, f"{kind} {who}: {why}", liq, cap, final=True, gated=True)
    try:
        if kind == "13D":
            doc = ownership_doc(e["link"], e["accession"], get)
            v = classify_13d(doc)
            filers = ", ".join(doc.get("filers") or [])[:120]
            pct = f" ({doc['percent']:g}% of class)" if doc.get("percent") is not None else ""
            text = (f"New activist 13D by {filers or 'filer'}{pct}: \"{v['evidence']}\"" if v["status"] == HIT
                    else f"13D by {filers or who}: {v['reason']}")
        elif kind == "13G":
            doc = ownership_doc(e["link"], e["accession"], get)
            prev = previous_doc(doc, [doc.get("issuer_cik"), e.get("cik")], get) if "/A" in (doc.get("form") or "").upper() else None
            v = classify_13g(doc, prev)
            filers = ", ".join(doc.get("filers") or [])[:120]
            text = (f"13G/A stake raise by {filers or 'holder'}: {v['evidence']}" if v["status"] == HIT
                    else f"13G by {filers or who}: {v['reason']}")
        elif kind == "8-K":
            from .wide_net import _text, biotech_microcap, classify_filing
            items = sorted(set(e.get("items") or []) & {"1.01", "7.01"})
            body = (text_fn or _text)(e["cik"], e["accession"])
            v = classify_filing(body, items)
            if v["status"] == HIT:  # clinical-trial roulette: a micro-cap biotech's "collaboration" 8-K
                bio = biotech_microcap(body, who, cap)
                if bio:
                    v = {"status": NO_SIGNAL, "reason": f"{v['catalyst']}, but {bio}"}
            text = (f"8-K Item {'/'.join(items)} filed {e.get('filed')} by {who}: {v['catalyst']}" if v["status"] == HIT
                    else f"8-K Item {'/'.join(items)} ({who}): {v['reason']}")
        else:  # Form 4
            from .catalysts import insider
            from .catalysts.fast_watch import _form4_xml
            form = insider.parse_form4((form4_fn or (lambda link: _form4_xml(link, get)))(e["link"]))
            v = form4_signal(ticker, insider.purchases(form))
            text = (f"Form 4: {v['evidence']}" if v["status"] == HIT else f"Form 4 ({who}): {v['reason']}")
    except Exception as exc:
        return _signal(kind, e, ticker, DATA_MISSING, f"{kind} {who}: document unreadable ({type(exc).__name__})", liq, cap)
    return _signal(kind, e, ticker, v["status"], text, liq, cap, final=v["status"] != DATA_MISSING,
                   **({"evidence": v.get("evidence")} if v.get("evidence") else {}))


def candidates(entries: list[tuple[str, dict]], seen: dict, cik_ticker: dict, universe: set) -> list[tuple[str, dict, str]]:
    """Pure: (kind, feed entry) -> the new filings this poller owns, with their tickers.
    13D / 13G: the subject company's entry. 8-K: the filer, Item 1.01 / 7.01. Form 4: the issuer.
    The universe's 8-Ks and Form 4s are MATERIAL_8K / INSIDER_CLUSTER's."""
    out, picked = [], set()
    for kind, e in entries:
        form = (e.get("form") or "").upper()
        k = f"{kind.lower()}:{e.get('accession')}"
        if not e.get("accession") or k in seen or k in picked:
            continue
        if kind in ("13D", "13G"):
            if e.get("role") != "Subject" or not form.startswith(FEEDS[kind]):
                continue
        elif kind == "8-K":
            if form != "8-K" or e.get("role") != "Filer" or not set(e.get("items") or []) & {"1.01", "7.01"}:
                continue
        elif kind == "4":
            if form != "4" or e.get("role") != "Issuer":
                continue
        t = cik_ticker.get(int(e["cik"]))
        if not t or (kind in ("8-K", "4") and t in universe):
            continue
        picked.add(k)
        out.append((kind, e, t))
    return out


def market_cik_tickers(rows: list[dict]) -> dict[int, str]:
    """SEC company_tickers rows -> {cik: ticker}, US listings only (the first ticker of each CIK)."""
    out: dict[int, str] = {}
    for r in rows:
        t = (r.get("ticker") or "").upper()
        if t and re.fullmatch(r"[A-Z]{1,5}", t):
            out.setdefault(int(r["cik"]), t)
    return out


class MarketPoller:
    """The market-wide pass, called from the watch-insiders loop: `feed_form4(entries)` on every
    Form 4 poll, `maybe_run()` on every step (runs once per INTERVAL_S)."""

    def __init__(self, st: dict, cik_ticker: dict, universe: set, today: date, dry_run: bool, send: Callable,
                 state_path=None, ledger_path=None, get: Callable = _sec_get, liq_fn: Callable = _liquidity,
                 parse_feed: Optional[Callable] = None, interval_s: float = INTERVAL_S, clock: Callable = time.monotonic,
                 now_fn: Callable = lambda: datetime.now(timezone.utc), confluence_fn: Optional[Callable] = None,
                 text_fn: Optional[Callable] = None, form4_fn: Optional[Callable] = None,
                 enrich: Optional[Callable] = None, max_docs: int = MAX_DOCS_PER_PASS, log_=None,
                 max_per_day: Optional[int] = None, cap_fn: Callable = _market_cap):
        from .wide_net import DEDUP_DAYS, DailyCap, _row, alert_text, max_alerts_per_day
        self.cap_fn = cap_fn
        self.cap = DailyCap([], max_alerts_per_day() if max_per_day is None else int(max_per_day))
        self.capped: list[str] = []
        self.st, self.cik_ticker, self.universe, self.today = st, cik_ticker, universe, today
        self.get, self.liq_fn, self.clock, self.now_fn = get, liq_fn, clock, now_fn
        self.interval_s, self.max_docs, self.dry_run = interval_s, max_docs, dry_run
        self.text_fn, self.form4_fn, self.confluence_fn, self.ledger_path = text_fn, form4_fn, confluence_fn, ledger_path
        self.state_path = state_path
        if parse_feed is None:
            from .catalysts.fast_watch import parse_atom
            parse_feed = parse_atom
        self.parse_feed = parse_feed
        self.st.setdefault("seen", {})
        self.enrich = enrich or self._enrich
        run_utc = lambda: self.now_fn().isoformat(timespec="minutes")
        self.alerter = store.InstantAlerter(st, today, DEDUP_DAYS, dry_run, send, alert_text,
                                            lambda s, ok: {**_row(s, ok, today, run_utc(),
                                                                  ledger_path.parent if ledger_path else None),
                                                           "alert_utc": run_utc()},
                                            path=None if dry_run else state_path, log=log_ or log)
        self._form4: list[dict] = []
        self._feed_seen: dict[str, set] = {k: set() for k in FEEDS}
        self._last: Optional[float] = None
        self.stats = {"passes": 0, "candidates": 0, "documents": 0, "hits": 0, "alerts": 0, "feed_errors": 0}
        self.results: list[dict] = []

    def _enrich(self, s: dict) -> None:
        from .catalysts import squeeze
        s["squeeze"] = squeeze.check(s["ticker"], timeout=5.0)
        try:
            days = timing.next_earnings_days(s["ticker"], self.now_fn())
        except Exception:
            days = None
        s["pre_earnings"] = timing.pre_earnings(days)

    def feed_form4(self, entries: list[dict]) -> None:
        """Form 4 entries the loop already fetched (no extra SEC request); each accession once."""
        fed = self.__dict__.setdefault("_form4_fed", set())
        for e in entries:
            if e.get("accession") and e["accession"] not in fed:
                fed.add(e["accession"])
                self._form4.append(e)

    def due(self) -> bool:
        return self._last is None or self.clock() - self._last >= self.interval_s

    def maybe_run(self) -> list[str]:
        return self.run() if self.due() else []

    def _feed(self, kind: str) -> list[dict]:
        from .catalysts.fast_watch import CURRENT
        out = []
        for page in range(MAX_FEED_PAGES):
            try:
                es = self.parse_feed(self.get(CURRENT.format(form=FEEDS[kind].replace(" ", "+"), start=page * 100)).text)
            except Exception as exc:
                self.stats["feed_errors"] += 1
                log.warning("[WARN] EDGAR %s feed failed (%s)", FEEDS[kind], type(exc).__name__)
                break
            out += es
            first = not self._feed_seen[kind]
            hit_seen = any(e["accession"] in self._feed_seen[kind] for e in es)
            if first or not es or hit_seen:
                break
        self._feed_seen[kind].update(e["accession"] for e in out)
        return out

    def run(self) -> list[str]:
        """One pass. Returns the keys alerted in it."""
        self._last = self.clock()
        self.stats["passes"] += 1
        entries = [(k, e) for k in FEEDS for e in self._feed(k)] + [("4", e) for e in self._form4]
        self._form4 = []
        seen = self.st["seen"]
        cands = candidates(entries, seen, self.cik_ticker, self.universe)
        self.stats["candidates"] += len(cands)
        # newest first; the rest (not stamped) wait for the next pass
        now_cands, later = cands[: self.max_docs], cands[self.max_docs:]
        if later:
            self._form4.extend(e for k, e, _ in later if k == "4")
        before = len(self.alerter.new)
        from .wide_net import DEDUP_DAYS, logged_today
        if self.ledger_path:  # rows the 2-hourly Wide-Net job (or an earlier pass) logged today count too
            self.cap.add(logged_today(self.ledger_path, self.today))

        def one(c):
            kind, e, t = c
            r = evaluate(kind, e, t, self.get, self.liq_fn, self.text_fn, self.form4_fn, self.cap_fn)
            if r["status"] != DATA_MISSING:  # unreadable documents are retried next pass
                seen[f"{kind.lower()}:{e['accession']}"] = self.today.isoformat()
            if r["status"] == HIT and not store.recently_alerted(self.st, store.key(r), self.today, DEDUP_DAYS):
                why = self.cap.admit(r)  # hard daily cap: <= max_alerts_per_day Wide-Net rows, one per ticker
                if why:
                    r.update(capped=why)
                    self.capped.append(f"{store.key(r)}: {why}")
                    log.info("Wide-Net daily cap: %s not logged (%s)", store.key(r), why)
                    return r
            if r["status"] == HIT:
                try:
                    self.alerter(r, self.enrich)  # instant push, deduped, state saved at once
                except Exception:
                    log.exception("market poller alert failed for %s", store.key(r))
            return r

        if now_cands:
            with cf.ThreadPoolExecutor(max_workers=min(WORKERS, len(now_cands)), thread_name_prefix="poller") as ex:
                res = list(ex.map(one, now_cands))
        else:
            res = []
        self.results += res
        self.stats["documents"] += sum(1 for r in res if not r.get("gated"))  # passed the liquidity gate
        self.stats["hits"] += sum(1 for r in res if r["status"] == HIT)
        new = self.alerter.new[before:]
        self.stats["alerts"] += len(new)
        if new and not self.dry_run:
            if self.ledger_path:
                from .wide_net import LEDGER_FIELDS
                rows, self.alerter.rows = self.alerter.rows, []
                store.append_ledger(rows, self.ledger_path, LEDGER_FIELDS)
            if self.state_path:
                store.save(self.st, self.state_path)
            if self.confluence_fn:  # cross-compare right away: a [CONFLUENCE] push goes out mid-loop
                try:
                    self.confluence_fn()
                except Exception:
                    log.exception("mid-loop confluence failed")
        return new
