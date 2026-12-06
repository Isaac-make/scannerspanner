"""Warm-loop intraday catalyst watcher: lowest latency from SEC filing to ntfy push.

Three commands (all driven by .github/workflows/fast-catalyst-watch.yml, Mon-Fri):

  prepare-reporters  06:00 UTC  universe tickers whose earnings timestamp (yfinance, UTC) falls on
                                today's UTC date -> data/todays_reporters.json (atomic write).
  watch-earnings     11:30 UTC (120 min) and 21:00 UTC (75 min), every 15 s:
                       a) a new 8-K with Item 2.02 filed today: one request to the live 8-K Atom
                          feed covers every reporter; reporters not in it are checked against
                          data.sec.gov/submissions (CIK zero-padded to 10 digits)
                       b) price >= +5% vs the prior regular-session close (yfinance 1m bars incl.
                          pre/post market)
                     a) and b) both true -> urgent push FIRST, then the dedupe stamp is saved.
                     No reporters today -> exit 0 at once: no network, no state, no commit.
                     A reporter that alerted is dropped; the loop ends when none are left.
  watch-insiders     14:00-22:30 UTC, every 30 s: the live Form 4 Atom feed, issuer entries for
                     universe CIKs only; new open-market purchases (code P) go into the rolling
                     30-day tracker (seeded nightly by `scanner catalysts`); a completed
                     >= 2 insider / >= $100k cluster -> urgent push FIRST, then state.

Every SEC request goes through the shared limiter (0.15 s gap: < 8 req/s) with the declared
SEC_USER_AGENT. Dedupe lives in memory for the session and in each scanner's own state file:
data/pead_state.json ("EARNINGS_8K:<ticker>:<accession>", the post-jump family) and
data/insider_state.json ("INSIDER_CLUSTER:<ticker>"), so each filing alerts once. Insider
clusters are also appended to data/insider_ledger.csv.
--dry-run = one pass, nothing written, nothing sent.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .. import config, timing
from ..state import atomic_write_text
from . import HIT, store

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
REG_OPEN, REG_CLOSE = dtime(9, 30), dtime(16, 0)
ATOM = "{http://www.w3.org/2005/Atom}"
CURRENT = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}&count=100&start={start}&output=atom"
TITLE_RE = re.compile(r"^(?P<form>\S+) - (?P<name>.*) \((?P<cik>\d{10})\) \((?P<role>[^)]+)\)$")
ITEM_RE = re.compile(r"Item (\d+\.\d+)")
FILED_RE = re.compile(r"Filed:</b>\s*(\d{4}-\d{2}-\d{2})")
EARNINGS_8K = "EARNINGS_8K"
MIN_MOVE_PCT = 5.0


def reporters_path() -> Path:
    return Path(config.DATA_DIR) / "todays_reporters.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _sec_get(url: str):
    from .insider import _sec_get as get  # limiter + declared User-Agent
    return get(url)


def _urgent_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body, urgent=True)


# ---------------------------------------------------------------- loop

def run_loop(step: Callable[[int], bool], duration_s: float, interval_s: float, max_iterations: Optional[int] = None,
             clock: Callable = time.monotonic, sleep: Callable = time.sleep) -> int:
    """Call step(i) every interval_s seconds (start to start) until it returns True, max_iterations
    is reached or the next start would fall past duration_s. Returns the number of passes."""
    start, i = clock(), 0
    while True:
        t0 = clock()
        done = step(i)
        i += 1
        if done or (max_iterations and i >= max_iterations):
            return i
        nxt = t0 + interval_s
        if nxt - start >= duration_s:
            return i
        sleep(max(0.0, nxt - clock()))


def _duration(minutes: float, until_utc: Optional[str], now: datetime) -> float:
    """Seconds to run: --duration-minutes, cut at --until-utc HH:MM (a late cron start never overruns)."""
    s = float(minutes) * 60
    if until_utc:
        hh, mm = (int(x) for x in until_utc.split(":"))
        end = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        s = min(s, max(0.0, (end - now).total_seconds()))
    return s


# ---------------------------------------------------------------- parsing (pure)

def parse_atom(xml_text: str) -> list[dict]:
    """SEC 'getcurrent' Atom feed -> [{form, name, cik, role, accession, filed, items, link, updated}]."""
    out = []
    for e in ET.fromstring(xml_text).iter(ATOM + "entry"):
        m = TITLE_RE.match((e.findtext(ATOM + "title") or "").strip())
        if not m:
            continue
        summary = e.findtext(ATOM + "summary") or ""
        acc = (e.findtext(ATOM + "id") or "").rsplit("=", 1)[-1]
        link = e.find(ATOM + "link")
        filed = FILED_RE.search(summary)
        out.append({"form": m["form"], "name": m["name"], "cik": int(m["cik"]), "role": m["role"],
                    "accession": acc, "filed": filed.group(1) if filed else None,
                    "items": ITEM_RE.findall(summary), "link": link.get("href") if link is not None else None,
                    "updated": e.findtext(ATOM + "updated")})
    return out


def earnings_8k_from_submissions(subs: dict, today: date) -> Optional[dict]:
    """Pure: today's 8-K with Item 2.02 in an issuer's submissions JSON (None if not filed yet)."""
    r = ((subs or {}).get("filings") or {}).get("recent") or {}
    for form, acc, filed, items, when in zip(r.get("form") or [], r.get("accessionNumber") or [],
                                             r.get("filingDate") or [], r.get("items") or [],
                                             r.get("acceptanceDateTime") or [None] * len(r.get("form") or [])):
        if form == "8-K" and filed == today.isoformat() and "2.02" in (items or "").split(","):
            return {"accession": acc, "filed": filed, "items": items.split(","), "updated": when, "source": "submissions"}
    return None


def move_pct(bars: list[tuple[datetime, float]]) -> Optional[dict]:
    """Pure: latest 1m price (incl. pre/post market) vs the prior regular-session close. Pre-market:
    vs yesterday's close; after hours: vs today's close; during the session: vs yesterday's."""
    bars = [(ts.astimezone(NY), c) for ts, c in bars if c is not None and not math.isnan(c) and c > 0]
    if not bars:
        return None

    def regular(ts):
        return ts.weekday() < 5 and REG_OPEN <= ts.time() < REG_CLOSE
    last_ts, last = bars[-1]
    if regular(last_ts):
        refs = [c for ts, c in bars if regular(ts) and ts.date() < last_ts.date()]
    else:
        refs = [c for ts, c in bars if regular(ts) and ts < last_ts]
    if not refs:
        return None
    return {"pct": round((last / refs[-1] - 1) * 100, 2), "last": round(last, 4), "ref_close": round(refs[-1], 4),
            "as_of": last_ts.isoformat(timespec="minutes")}


def _quote(ticker: str) -> Optional[dict]:
    import yfinance as yf
    h = yf.Ticker(ticker).history(period="5d", interval="1m", prepost=True, auto_adjust=False)
    if h is None or h.empty:
        return None
    return move_pct([(ts.to_pydatetime(), float(c)) for ts, c in h["Close"].items()])


# ---------------------------------------------------------------- 1) shortlist

def _earnings_times(ticker: str) -> list[datetime]:
    import yfinance as yf
    from ..commerce.earnings import to_utc
    df = yf.Ticker(ticker).get_earnings_dates(limit=6)
    return [] if df is None or df.empty else [to_utc(ts) for ts in df.index]


def _cik_map() -> dict:
    from ..commerce.sec_revenue import cik_map
    return cik_map()


def read_reporters(path: Optional[Path] = None, today: Optional[date] = None) -> list[dict]:
    """Today's shortlist (empty if the file is missing, unreadable or from another day). Disk only."""
    try:
        doc = json.loads(Path(path or reporters_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict) or doc.get("date") != (today or _utcnow().date()).isoformat():
        return []
    return [t for t in doc.get("tickers") or [] if isinstance(t, dict) and t.get("ticker")]


def prepare_reporters(now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
                      earnings_fn: Callable = _earnings_times, cik_lookup: Callable = _cik_map,
                      path: Optional[Path] = None, dry_run: bool = False, workers: int = 4) -> dict:
    from .insider import is_us
    now = (now or _utcnow()).astimezone(timezone.utc)
    today = now.date()
    companies = companies if companies is not None else config.universe()
    try:
        ciks = cik_lookup() or {}
    except Exception as exc:
        log.warning("SEC ticker map unavailable: %s", type(exc).__name__)
        ciks = {}

    def one(c):
        try:
            return c, [w for w in earnings_fn(c["ticker"]) if w.astimezone(timezone.utc).date() == today], None
        except Exception as exc:
            return c, [], type(exc).__name__
    tickers, skipped, errors = [], [], []
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for c, whens, err in ex.map(one, companies):
            if err:
                errors.append(c["ticker"])
            if not whens:
                continue
            cik = ciks.get(c["ticker"].upper())
            if not is_us(c) or not cik:
                skipped.append({"ticker": c["ticker"], "why": "non-US listing: no 8-K" if not is_us(c) else "no SEC CIK"})
                continue
            tickers.append({"ticker": c["ticker"], "name": c.get("name"), "cik": int(cik),
                            "earnings_utc": min(whens).astimezone(timezone.utc).isoformat(timespec="minutes")})
    doc = {"date": today.isoformat(), "generated_utc": now.isoformat(timespec="seconds"),
           "tickers": sorted(tickers, key=lambda t: t["earnings_utc"]), "skipped": skipped,
           "earnings_lookup_failed": sorted(errors)}
    if not dry_run:
        atomic_write_text(Path(path or reporters_path()), json.dumps(doc, indent=1, sort_keys=True) + "\n")
    return doc


# ---------------------------------------------------------------- 2) earnings releases

def earnings_alert(r: dict, filing: dict, move: dict) -> tuple[str, str]:
    title = f"{timing.PREFIX[timing.PEAD]} EARNINGS 8-K {r['ticker']} {move['pct']:+.1f}%"
    body = "\n".join([f"{r.get('name') or r['ticker']}: 8-K Item 2.02 filed {filing.get('updated') or filing['filed']}",
                      f"Price {move['last']:,.2f} vs prior close {move['ref_close']:,.2f} ({move['pct']:+.1f}%) at {move['as_of']}",
                      f"AccNo {filing['accession']}"])
    return title, body


def watch_earnings(*, duration_minutes: float = 120, interval_seconds: float = 15, max_iterations: Optional[int] = None,
                   until_utc: Optional[str] = None, dry_run: bool = False, now_fn: Callable = _utcnow,
                   reporters_file: Optional[Path] = None, state_path: Optional[Path] = None,
                   get: Callable = _sec_get, quote_fn: Callable = _quote, send: Callable = _urgent_send,
                   clock: Callable = time.monotonic, sleep: Callable = time.sleep,
                   min_move_pct: float = MIN_MOVE_PCT) -> dict:
    if dry_run:
        max_iterations = 1
    now = now_fn()
    today = now.date()
    reporters = [r for r in read_reporters(reporters_file, today) if r.get("cik")]
    if not reporters:  # zero-cost exit: no network, no state file, nothing to commit
        return {"status": "NO_REPORTERS", "iterations": 0, "alerts": [], "changed": False}
    state_path = state_path or store.state_path(store.PEAD)
    st = store.load(state_path)
    before = json.dumps(st, sort_keys=True, default=str)
    pending = {r["ticker"]: r for r in reporters}
    filings: dict[str, dict] = {}
    alerts: list[str] = []

    def step(i: int) -> bool:
        try:  # (a) one request covers every reporter
            feed = [e for e in parse_atom(get(CURRENT.format(form="8-K", start=0)).text)
                    if e["form"] == "8-K" and "2.02" in e["items"] and e["filed"] == today.isoformat()]
        except Exception as exc:
            log.info("8-K Atom feed failed: %s", type(exc).__name__)
            feed = []
        by_cik = {e["cik"]: {**e, "source": "atom"} for e in feed}
        for t, r in list(pending.items()):
            if t not in filings:
                f = by_cik.get(int(r["cik"]))
                if not f:
                    from .insider import submissions_url
                    try:
                        f = earnings_8k_from_submissions(get(submissions_url(r["cik"])).json(), today)
                    except Exception as exc:
                        log.info("submissions failed for %s: %s", t, type(exc).__name__)
                if not f:
                    continue
                filings[t] = f
            f = filings[t]
            k = f"{EARNINGS_8K}:{t}:{f['accession']}"
            if k in st["alerted"]:  # alerted by an earlier session: never twice per filing
                pending.pop(t)
                continue
            try:  # (b)
                m = quote_fn(t)
            except Exception as exc:
                log.info("quote failed for %s: %s", t, type(exc).__name__)
                m = None
            if not m or m["pct"] < min_move_pct:
                continue
            title, body = earnings_alert(r, f, m)
            if dry_run:
                print(f"[dry-run] would push (urgent): {title}\n  " + body.replace("\n", "\n  "))
            else:
                try:
                    send(title, body)  # alert first ...
                except Exception as exc:
                    log.error("push failed for %s: %s", k, exc)
                st["alerted"][k] = today.isoformat()  # ... state second
                store.save(st, state_path)
            alerts.append(k)
            pending.pop(t)
        return not pending  # every reporter has alerted: stop early

    n = run_loop(step, _duration(duration_minutes, until_utc, now), interval_seconds, max_iterations, clock, sleep)
    return {"status": "DONE", "iterations": n, "alerts": alerts, "reporters": [r["ticker"] for r in reporters],
            "filings_seen": sorted(filings), "pending": sorted(pending),
            "changed": json.dumps(st, sort_keys=True, default=str) != before}


# ---------------------------------------------------------------- 3) Form 4 insider clusters

def _index_json_url(link: str) -> str:
    return link.rsplit("/", 1)[0] + "/index.json"


def _form4_xml(link: str, get: Callable) -> str:
    items = get(_index_json_url(link)).json()["directory"]["item"]
    name = next(i["name"] for i in items if i["name"].lower().endswith(".xml"))
    return get(link.rsplit("/", 1)[0] + "/" + name).text


def watch_insiders(*, duration_minutes: float = 510, interval_seconds: float = 30, max_iterations: Optional[int] = None,
                   until_utc: Optional[str] = None, dry_run: bool = False, now_fn: Callable = _utcnow,
                   companies: Optional[list[dict]] = None, cik_lookup: Callable = _cik_map,
                   state_path: Optional[Path] = None, ledger_path: Optional[Path] = None,
                   get: Callable = _sec_get, send: Callable = _urgent_send,
                   clock: Callable = time.monotonic, sleep: Callable = time.sleep, max_pages: int = 3,
                   cfg: Optional[dict] = None, earnings_fn: Optional[Callable] = None) -> dict:
    from . import insider
    from .run import alert_text, ledger_row, tag_pre_earnings
    state_path = Path(state_path or store.state_path(store.INSIDER))
    ledger_path = ledger_path or state_path.parent / store.ledger_path(store.INSIDER).name  # beside its state
    if dry_run:
        max_iterations = 1
    now = now_fn()
    today = now.date()
    companies = companies if companies is not None else config.universe()
    try:
        ciks = cik_lookup() or {}
    except Exception as exc:
        return {"status": "DATA_MISSING", "reason": f"SEC ticker map unavailable ({type(exc).__name__})",
                "iterations": 0, "alerts": [], "changed": False}
    watched = {int(ciks[c["ticker"].upper()]): c for c in companies
               if insider.is_us(c) and ciks.get(c["ticker"].upper())}
    st = store.load(state_path)
    store.prune(st, today, 30)
    since = (today - timedelta(days=30)).isoformat()
    st["form4_seen"] = {a: d for a, d in (st.get("form4_seen") or {}).items() if d >= since}
    st.setdefault("insider_buys", {})
    before = json.dumps(st, sort_keys=True, default=str)  # housekeeping alone is not a change worth a commit
    feed_seen: set[str] = set()
    alerts: list[str] = []
    stats = {"feed_entries": 0, "universe_filings": 0, "purchases": 0}

    def step(i: int) -> bool:
        entries = []
        for page in range(max_pages):
            try:
                es = parse_atom(get(CURRENT.format(form="4", start=page * 100)).text)
            except Exception as exc:
                log.info("Form 4 Atom feed failed: %s", type(exc).__name__)
                break
            entries += es
            # first pass: the newest page only; later: page back until we meet entries already seen
            if i == 0 or not es or any(e["accession"] in feed_seen for e in es):
                break
        stats["feed_entries"] += len(entries)
        for e in entries:
            feed_seen.add(e["accession"])
        for e in entries:
            c = watched.get(e["cik"])
            if e["form"] != "4" or e["role"] != "Issuer" or not c or e["accession"] in st["form4_seen"] or not e["link"]:
                continue
            t = c["ticker"]
            try:
                form = insider.parse_form4(_form4_xml(e["link"], get))
            except Exception as exc:  # not marked seen: retried on the next pass
                log.info("Form 4 %s for %s unreadable: %s", e["accession"], t, type(exc).__name__)
                continue
            stats["universe_filings"] += 1
            st["form4_seen"][e["accession"]] = today.isoformat()
            new = insider.purchases(form)
            if not new:
                continue
            stats["purchases"] += len(new)
            buys = [insider.from_json(b) for b in st["insider_buys"].get(t, [])] + new
            res = insider.cluster(t, buys, today, cfg)
            st["insider_buys"][t] = res["buys"]
            if res["status"] != HIT:  # no cluster: one senior insider's own >= $250k is its own signal
                res = insider.single_large(t, buys, today, cfg)
            k = store.key(res)
            if res["status"] != HIT or store.recently_alerted(st, k, today, 30):
                continue
            tag_pre_earnings(res, now_fn(), earnings_fn)
            from . import squeeze
            res["squeeze"] = squeeze.check(t, timeout=5.0)  # bounded: the push must stay fast
            title, body = alert_text(res)
            if dry_run:
                print(f"[dry-run] would push (urgent): {title}\n  " + body.replace("\n", "\n  "))
            else:
                try:
                    n = send(title, body)  # alert first ...
                except Exception as exc:
                    log.error("push failed for %s: %s", k, exc)
                    n = 0
                st["alerted"][k] = today.isoformat()  # ... state + ledger second
                store.save(st, state_path)
                store.append_ledger([ledger_row(res, today.isoformat(), now_fn().isoformat(timespec="minutes"),
                                                bool(n))], ledger_path)
            alerts.append(k)
        return False

    n = run_loop(step, _duration(duration_minutes, until_utc, now), interval_seconds, max_iterations, clock, sleep)
    changed = json.dumps(st, sort_keys=True, default=str) != before and not dry_run  # a dry run changes nothing
    if changed:
        store.save(st, state_path)
    return {"status": "DONE", "iterations": n, "alerts": alerts, "watched_ciks": len(watched), **stats,
            "changed": changed}
