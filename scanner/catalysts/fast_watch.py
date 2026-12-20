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
                     With --material (the clock's live runs) the same loop also reads the live 8-K
                     Atom feed every pass: a universe 8-K filed today with Item 1.01 (material
                     definitive agreement), 7.01 (Reg FD) or 8.01 (other events), and no Item 2.02
                     (earnings: that is EARNINGS_8K), is held until its stock is up >= +5% on the
                     session vs the prior close on >= 2.0x its 30-session average daily volume
                     (yfinance daily bars, rechecked at most every 5 min), then
                     [PRE-JUMP | MATERIAL_8K] -> urgent push FIRST, then
                     data/material_8k_state.json ("MATERIAL_8K:<ticker>", 30 days) + ledger.
                     The evening `scanner catalysts` sweep re-checks the last 3 days of 8-Ks from
                     data.sec.gov/submissions, so filings outside the window are not missed.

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
# form may contain a space ("SCHEDULE 13D", "SCHEDULE 13G/A"): everything before the first " - "
TITLE_RE = re.compile(r"^(?P<form>.+?) - (?P<name>.*) \((?P<cik>\d{10})\) \((?P<role>[^)]+)\)$")
ITEM_RE = re.compile(r"Item (\d+\.\d+)")
FILED_RE = re.compile(r"Filed:</b>\s*(\d{4}-\d{2}-\d{2})")
EARNINGS_8K = "EARNINGS_8K"
MIN_MOVE_PCT = 5.0
MATERIAL_8K = timing.MATERIAL_8K
MATERIAL_ITEMS = {"1.01": "Entry into a Material Definitive Agreement", "7.01": "Regulation FD Disclosure",
                  "8.01": "Other Events"}
MIN_VOLUME_MULTIPLE = 2.0
MATERIAL_LOOKBACK_DAYS = 3
MAX_RUN_30D_PCT = 15.0           # Wall Street lag: no more than +15% over the 30 days before the filing session

# 8-K text (cover + exhibits): a commercial catalyst must be named; routine filings never fire.
COMMERCIAL_8K_RE = re.compile(
    r"\b(?:supply|distribution|licen[cs]e|licensing|partnership|collaboration|co-?branding|wholesale|retail|"
    r"reseller|manufacturing|customer|channel)\s+(?:and\s+\w+\s+)?agreement\b"
    r"|\bstrategic (?:partnership|alliance|collaboration)\b|\b(?:partners|partnered|partnering|teams? up) with\b"
    r"|\bpartnership with\b"
    r"|\b(?:expand\w*|expansion of|accelerat\w*)\s+(?:\w+\s+){0,4}?(?:distribution|retail|doors|shelf|shelves|"
    r"store count|footprint|roll-?out|launch)\b"
    r"|\b(?:roll(?:ing)?[- ]?out|launch\w*)\s+(?:\w+\s+){0,5}?(?:nationwide|nationally|in all|in \d[\d,]* (?:stores|doors|locations))\b"
    r"|\b(?:available|launch\w*|sold|carried) (?:\w+\s+){0,2}?(?:at|in|by|with) (?:\w+\s+){0,2}?(?:Walmart|Target|Costco|"
    r"Kroger|Amazon|Home Depot|Lowe'?s|Ulta|Sephora|Best Buy|Dollar General|CVS|Walgreens|Tesco|Sainsbury'?s|Boots)\b"
    r"|\b(?:rais|increas|boost|lift)\w*\s+(?:[\w'-]+\s+){0,4}?(?:guidance|outlook|forecast)\b"
    r"|\b(?:guidance|outlook|forecast)\s+(?:[\w'-]+\s+){0,3}?(?:raised|increased)\b"
    r"|\brecord (?:\w+\s+){0,2}?(?:sales|revenues?|orders|bookings)\b", re.I)
ROUTINE_8K_RE = re.compile(
    r"\bcredit (?:agreement|facility)\b|\brevolving\b|\bterm loan\b|\bindenture\b|\bsenior (?:secured |unsecured )?notes\b"
    r"|\bnotes offering\b|\bunderwriting agreement\b|\bappoint\w* (?:\w+\s+){0,6}?(?:board|director)\b"
    r"|\belect\w* (?:\w+\s+){0,3}?directors?\b|\bresign\w*\b|\bretire\w*\b|\bdividends?\b"
    r"|\b(?:share|stock) (?:repurchase|buyback)\b|\brepurchase (?:program|authorization)\b"
    r"|\bannual meeting\b|\binvestor (?:presentation|conference|day)\b|\bconference presentation\b", re.I)


def classify_8k_text(text: str) -> dict:
    """Pure: the 8-K's own words -> HIT (a commercial catalyst is named: partnership / supply /
    licensing / distribution deal, raised guidance, accelerated rollout, record sales), NO_SIGNAL
    (routine: credit facility, board change, dividend, buyback, presentation, or nothing named) or
    DATA_MISSING (no text). A commercial phrase wins over routine boilerplate in the same filing."""
    t = re.sub(r"\s+", " ", text or "")
    if len(t) < 200:
        return {"status": "DATA_MISSING", "reason": "8-K text unavailable"}
    c = COMMERCIAL_8K_RE.search(t)
    if c:
        return {"status": HIT, "catalyst": c.group(0)[:80]}
    r = ROUTINE_8K_RE.search(t)
    if r:
        return {"status": "NO_SIGNAL", "reason": f"routine 8-K ({r.group(0)[:60]})"}
    return {"status": "NO_SIGNAL", "reason": "no commercial catalyst named in the 8-K"}


def filing_text(cik, accession: str, get: Callable) -> str:
    """The full EDGAR submission (cover + exhibits) as plain text; '' on any failure. Never raises."""
    import html
    try:
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}.txt"
        raw = get(url).text or ""
    except Exception as exc:
        log.info("8-K text fetch failed for %s: %s", accession, type(exc).__name__)
        return ""
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw[:3_000_000])
    return html.unescape(re.sub(r"<[^>]+>", " ", raw))


def confirm_material(sig: dict, cik, get: Callable, max_run_pct: float = MAX_RUN_30D_PCT) -> dict:
    """A price-confirmed MATERIAL_8K HIT must also pass the Wall Street lag (<= +15% over the ~30
    days before the filing-day move) and name a commercial catalyst in its own text."""
    if sig.get("status") != HIT:
        return sig
    run30 = sig.get("run_30d_pct")
    if run30 is not None and run30 > max_run_pct:
        return {**sig, "status": "NO_SIGNAL", "final": True,
                "reason": f"already ran {run30:+.1f}% in 30d (> +{max_run_pct:g}%)"}
    v = classify_8k_text(filing_text(cik, sig["accession"], get))
    if v["status"] != HIT:
        return {**sig, "status": v["status"], "reason": v["reason"], "final": v["status"] == "NO_SIGNAL"}
    return {**sig, "catalyst": v["catalyst"], "reason": f"{sig['reason']}; catalyst: {v['catalyst']}"}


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


def material_items(items) -> list[str]:
    """Pure: the material non-earnings items (1.01 / 7.01 / 8.01) of one 8-K, in item order; none
    when the 8-K also carries Item 2.02 (an earnings release: EARNINGS_8K / PEAD territory)."""
    its = {str(i).strip() for i in items or []}
    return [] if "2.02" in its else [i for i in MATERIAL_ITEMS if i in its]


def material_8ks_from_submissions(subs: dict, today: date, days: int = MATERIAL_LOOKBACK_DAYS) -> list[dict]:
    """Pure: an issuer's 8-Ks filed in the last `days` days (today included) with a material item."""
    r = ((subs or {}).get("filings") or {}).get("recent") or {}
    n = len(r.get("form") or [])
    since = today - timedelta(days=days)
    out = []
    for form, acc, filed, items, when, doc in zip(r.get("form") or [], r.get("accessionNumber") or [],
                                                  r.get("filingDate") or [], r.get("items") or [],
                                                  r.get("acceptanceDateTime") or [None] * n,
                                                  r.get("primaryDocument") or [None] * n):
        try:
            d = date.fromisoformat(str(filed))
        except ValueError:
            continue
        its = material_items((items or "").split(","))
        if form == "8-K" and since <= d <= today and its:
            out.append({"accession": acc, "filed": filed, "items": its, "updated": when, "doc": doc,
                        "source": "submissions"})
    return out


def day_move(bars: list[tuple[date, float, float]], min_sessions: int = 10) -> Optional[dict]:
    """Pure: daily bars (session, close, volume), oldest first. The latest session's % change vs the
    prior close and its volume vs the average of the (up to 30) sessions before it."""
    def ok(x):
        return x is not None and not math.isnan(x)
    pts = [(d, c, v) for d, c, v in bars or [] if ok(c) and c > 0]
    if len(pts) < min_sessions + 1:
        return None
    d, last, vol = pts[-1]
    prior = [v for _, _, v in pts[-31:-1] if ok(v)]
    if not ok(vol) or len(prior) < min_sessions or sum(prior) <= 0:
        return None
    avg = sum(prior) / len(prior)
    base = pts[-22][1] if len(pts) >= 22 else pts[0][1]       # ~30 calendar days before the prior close
    return {"run_30d_pct": round((pts[-2][1] / base - 1) * 100, 2), "session": (d.date() if isinstance(d, datetime) else d).isoformat(), "last": round(last, 4),
            "ref_close": round(pts[-2][1], 4), "pct": round((last / pts[-2][1] - 1) * 100, 2),
            "volume": int(vol), "avg_volume": int(avg), "volume_multiple": round(vol / avg, 2)}


BARS_TTL = 240.0  # an intraday 8-K recheck needs today's bar at most 4 minutes old


def _day_bars(ticker: str) -> list[tuple[date, float, float]]:
    from .. import marketdata  # shared cache: one download per ticker per BARS_TTL across engines
    return marketdata.daily(ticker, marketdata.SESSIONS_3MO, ttl=BARS_TTL)


def material_signal(ticker: str, filing: dict, move: Optional[dict], min_move_pct: float = MIN_MOVE_PCT,
                    min_volume_multiple: float = MIN_VOLUME_MULTIPLE) -> dict:
    """Pure: one material 8-K + the stock's latest session -> HIT / NO_SIGNAL / DATA_MISSING.
    The move must be on the filing day or later (a jump before the filing is not its reaction)."""
    base = {"ticker": ticker, "type": MATERIAL_8K, "items": ",".join(filing["items"]), "filed": filing["filed"],
            "accepted_utc": accepted_utc(filing.get("updated")), "accession": filing["accession"], "url": filing.get("link") or filing.get("url"),
            "source": filing.get("source")}
    if not move:
        return {**base, "status": "DATA_MISSING", "reason": "no daily price / volume bars"}
    out = {**base, "move_pct": move["pct"], "volume_multiple": move["volume_multiple"], "close": move["last"],
           "run_30d_pct": move.get("run_30d_pct"),
           "ref_close": move["ref_close"], "session": move["session"]}
    if move["session"] < str(filing["filed"]):
        return {**out, "status": "NO_SIGNAL", "reason": f"latest session {move['session']} is before the filing"}
    if move["pct"] < min_move_pct:
        return {**out, "status": "NO_SIGNAL", "reason": f"move {move['pct']:+.1f}% < +{min_move_pct:g}%"}
    if move["volume_multiple"] < min_volume_multiple:
        return {**out, "status": "NO_SIGNAL",
                "reason": f"volume {move['volume_multiple']:.1f}x < {min_volume_multiple:g}x 30-session average"}
    return {**out, "status": HIT, "reason": f"Item {base['items']} + {move['pct']:+.1f}% on {move['volume_multiple']:.1f}x volume"}


def accepted_utc(value) -> Optional[str]:
    """Pure: SEC acceptanceDateTime (submissions JSON: '2026-12-07T16:05:12.000Z') or Atom <updated>
    ('2026-12-07T11:05:12-05:00') -> ISO UTC to the second; None when absent or unparsable."""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def material_alert(s: dict) -> tuple[str, str]:
    """Pure: (title, body) of the [PRE-JUMP | MATERIAL_8K] push."""
    from . import squeeze
    items = [i for i in str(s["items"]).split(",") if i]
    lines = ["8-K " + "; ".join(f"Item {i} {MATERIAL_ITEMS.get(i, '')}".strip() for i in items) + f" filed {s['filed']}",
             f"Price {s['close']:,.2f} vs prior close {s['ref_close']:,.2f} ({s['move_pct']:+.1f}%) on "
             f"{s['volume_multiple']:.1f}x 30-session average volume ({s['session']})"]
    if s.get("catalyst"):
        lines.append(f"Catalyst: {s['catalyst']}" + (f" (30d before: {s['run_30d_pct']:+.1f}%)"
                                                      if s.get("run_30d_pct") is not None else ""))
    if "days_to_earnings" in s:
        lines.append(timing.line(s))
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    lines.append(f"AccNo {s['accession']}" + (f" {s['url']}" if s.get("url") else ""))
    tag = f" · {s['timing']}" if s.get("timing") else ""
    return (f"{timing.prefix(MATERIAL_8K)} {s['ticker']} {s['move_pct']:+.1f}%{tag}{squeeze.suffix(s.get('squeeze'))}",
            "\n".join(l for l in lines if l))


def material_check(company: dict, today: date, get: Callable = _sec_get, bars_fn: Callable = _day_bars,
                   cik_lookup: Optional[Callable] = None, days: int = MATERIAL_LOOKBACK_DAYS,
                   min_move_pct: float = MIN_MOVE_PCT, min_volume_multiple: float = MIN_VOLUME_MULTIPLE) -> dict:
    """Evening sweep, one ticker: the last `days` days of material 8-Ks (submissions JSON) against
    the latest daily session. Never raises."""
    from .insider import _cik, is_us, submissions_url
    t = company["ticker"]
    base = {"ticker": t, "type": MATERIAL_8K}
    if not is_us(company):
        return {**base, "status": "DATA_MISSING", "reason": "non-US listing: no 8-K filings"}
    try:
        cik = (cik_lookup or _cik)(t)
        if not cik:
            return {**base, "status": "DATA_MISSING", "reason": "ticker not in the SEC CIK map"}
        filings = material_8ks_from_submissions(get(submissions_url(cik)).json(), today, days)
    except Exception as exc:
        return {**base, "status": "DATA_MISSING", "reason": f"SEC submissions failed ({type(exc).__name__})"}
    if not filings:
        return {**base, "status": "NO_SIGNAL", "reason": f"no 8-K Item 1.01/7.01/8.01 in {days}d"}
    try:
        move = day_move(bars_fn(t))
    except Exception as exc:
        log.info("daily bars failed for %s: %s", t, type(exc).__name__)
        move = None
    sigs = [confirm_material(material_signal(t, {**f, "url": _filing_url(cik, f)}, move, min_move_pct,
                                             min_volume_multiple), cik, get)
            for f in sorted(filings, key=lambda f: f["filed"], reverse=True)]
    return next((s for s in sigs if s["status"] == HIT), sigs[0])


def _filing_url(cik, f: dict) -> Optional[str]:
    if not f.get("doc"):
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{f['accession'].replace('-', '')}/{f['doc']}"


# ---------------------------------------------------------------- 1) shortlist

def _earnings_times(ticker: str) -> list[datetime]:
    from .. import marketdata
    from ..commerce.earnings import to_utc
    df = marketdata.earnings_dates(ticker, limit=6)
    if df is None or df.empty:
        log.warning("[WARN] yfinance returned no earnings dates for %s (throttled or none listed)", ticker)
        return []
    return [to_utc(ts) for ts in df.index]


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

    feed_errors: list[str] = []

    def step(i: int) -> bool:
        try:  # (a) one request covers every reporter
            feed = [e for e in parse_atom(get(CURRENT.format(form="8-K", start=0)).text)
                    if e["form"] == "8-K" and "2.02" in e["items"] and e["filed"] == today.isoformat()]
        except Exception as exc:
            feed_errors.append(type(exc).__name__)
            log.warning("[WARN] SEC 8-K Atom feed failed (%s): this pass sees no earnings 8-Ks", type(exc).__name__)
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
            "filings_seen": sorted(filings), "pending": sorted(pending), "feed_errors": len(feed_errors),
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
                   cfg: Optional[dict] = None, earnings_fn: Optional[Callable] = None,
                   material: bool = False, bars_fn: Callable = _day_bars, material_recheck_s: float = 300,
                   min_move_pct: float = MIN_MOVE_PCT, min_volume_multiple: float = MIN_VOLUME_MULTIPLE,
                   market: bool = False, market_poller=None) -> dict:
    from . import insider
    from .run import alert_text, ledger_row, tag_pre_earnings
    state_path = Path(state_path or store.state_path(store.INSIDER))
    ledger_path = ledger_path or state_path.parent / store.ledger_path(store.INSIDER).name  # beside its state
    m_state_path = state_path.parent / store.state_path(store.MATERIAL).name                # beside it too
    m_ledger_path = state_path.parent / store.ledger_path(store.MATERIAL).name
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
    mst = store.load(m_state_path) if material else {"alerted": {}}
    store.prune(mst, today, 30)
    m_before = json.dumps(mst, sort_keys=True, default=str)
    m_pending: dict[str, dict] = {}   # accession -> material 8-K waiting for its price / volume confirmation
    m_done: set[str] = set()
    feed_seen: set[str] = set()
    alerts: list[str] = []
    stats = {"feed_entries": 0, "universe_filings": 0, "purchases": 0, "material_8k_filings": 0, "feed_errors": 0,
             "adapt_blocked": []}
    poller = market_poller
    if market and poller is None:  # market-wide 8-K / Form 4 / 13D / 13G pass every 120 s (filing_poller)
        poller = _market_poller(state_path.parent, ciks, {c["ticker"].upper() for c in companies}, today, dry_run,
                                send, get, now_fn, clock)

    def material_pass() -> None:
        """Live 8-K Atom feed: universe 8-Ks filed today with Item 1.01 / 7.01 / 8.01 (no 2.02)."""
        try:
            feed = parse_atom(get(CURRENT.format(form="8-K", start=0)).text)
        except Exception as exc:
            stats["feed_errors"] += 1
            log.warning("[WARN] SEC 8-K Atom feed failed (%s): no material 8-Ks this pass", type(exc).__name__)
            feed = []
        for e in feed:
            c = watched.get(e["cik"])
            its = material_items(e["items"])
            if (c and its and e["form"] == "8-K" and e["filed"] == today.isoformat()
                    and e["accession"] not in m_pending and e["accession"] not in m_done):
                m_pending[e["accession"]] = {**e, "items": its, "ticker": c["ticker"], "source": "atom", "_checked": None}
                stats["material_8k_filings"] += 1
        for acc, f in list(m_pending.items()):
            t, k = f["ticker"], f"{MATERIAL_8K}:{f['ticker']}"
            if store.recently_alerted(mst, k, today, 30):  # one alert per ticker per 30 days
                m_pending.pop(acc)
                m_done.add(acc)
                continue
            if f["_checked"] is not None and clock() - f["_checked"] < material_recheck_s:
                continue
            f["_checked"] = clock()
            try:
                move = day_move(bars_fn(t))
            except Exception as exc:
                log.info("daily bars failed for %s: %s", t, type(exc).__name__)
                move = None
            sig = confirm_material(material_signal(t, f, move, min_move_pct, min_volume_multiple), f["cik"], get)
            if sig["status"] != HIT:
                if sig.get("final"):        # routine text / already ran: re-checking will not change it
                    m_pending.pop(acc)
                    m_done.add(acc)
                continue
            tag_pre_earnings(sig, now_fn(), earnings_fn)
            from . import squeeze
            sig["squeeze"] = squeeze.check(t, timeout=5.0)
            title, body = material_alert(sig)
            from ..notify import dry_run_line, push_signal
            if dry_run:
                print(dry_run_line(sig, title, tag=" (urgent)") + "\n  " + body.replace("\n", "\n  "))
            else:
                try:
                    n = push_signal(send, sig, title, body)  # alert first (only while MATERIAL_8K is PROVEN EDGE) ...
                except Exception as exc:
                    log.error("push failed for %s: %s", k, exc)
                    n = 0
                mst["alerted"][k] = today.isoformat()  # ... state + ledger second
                store.save(mst, m_state_path)
                store.append_ledger([ledger_row(sig, today.isoformat(), now_fn().isoformat(timespec="minutes"),
                                                bool(n))], m_ledger_path, store.MATERIAL_FIELDS)
            alerts.append(k)
            m_pending.pop(acc)
            m_done.add(acc)

    def step(i: int) -> bool:
        if material:
            material_pass()
        entries = []
        for page in range(max_pages):
            try:
                es = parse_atom(get(CURRENT.format(form="4", start=page * 100)).text)
            except Exception as exc:
                stats["feed_errors"] += 1
                log.warning("[WARN] SEC Form 4 Atom feed failed (%s): no insider filings this pass", type(exc).__name__)
                break
            entries += es
            # first pass: the newest page only; later: page back until we meet entries already seen
            if i == 0 or not es or any(e["accession"] in feed_seen for e in es):
                break
        stats["feed_entries"] += len(entries)
        for e in entries:
            feed_seen.add(e["accession"])
        if poller is not None:
            poller.feed_form4(entries)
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
            res = insider.trend_check(res, today, cfg)  # Task M: never an insider buying into a downtrend
            if res["status"] != HIT:
                log.info("insider %s held by the trend gate: %s", k, res["reason"])
                continue
            from . import squeeze
            res["squeeze"] = squeeze.check(t, timeout=5.0)  # bounded: the push must stay fast
            res = insider.squeeze_gate(res)  # Task N: never a squeeze-tension insider buy
            if res["status"] != HIT:
                log.info("insider %s held by the squeeze gate: %s", k, res["reason"])
                stats["adapt_blocked"].append(f"{k}: squeeze-tension tag")
                continue
            tag_pre_earnings(res, now_fn(), earnings_fn)
            title, body = alert_text(res)
            from ..notify import dry_run_line, push_signal
            if dry_run:
                print(dry_run_line(res, title, tag=" (urgent)") + "\n  " + body.replace("\n", "\n  "))
            else:
                try:
                    n = push_signal(send, res, title, body)  # alert first (clusters; single buyers held) ...
                except Exception as exc:
                    log.error("push failed for %s: %s", k, exc)
                    n = 0
                st["alerted"][k] = today.isoformat()  # ... state + ledger second
                store.save(st, state_path)
                store.append_ledger([ledger_row(res, today.isoformat(), now_fn().isoformat(timespec="minutes"),
                                                bool(n))], ledger_path, unique=store.INSIDER_UNIQUE)
            alerts.append(k)
        if poller is not None:
            try:  # never lets the market-wide pass take the universe watcher down
                alerts.extend(poller.maybe_run())
            except Exception:
                log.exception("market-wide EDGAR pass failed")
        return False

    n = run_loop(step, _duration(duration_minutes, until_utc, now), interval_seconds, max_iterations, clock, sleep)
    changed = json.dumps(st, sort_keys=True, default=str) != before and not dry_run  # a dry run changes nothing
    if changed:
        store.save(st, state_path)
    m_changed = material and not dry_run and json.dumps(mst, sort_keys=True, default=str) != m_before
    if m_changed:
        store.save(mst, m_state_path)
    w_changed = bool(poller is not None and not dry_run and poller.stats["passes"])
    if w_changed and poller.state_path:
        store.save(poller.st, poller.state_path)  # accession stamps from the last pass
    return {"status": "DONE", "iterations": n, "alerts": alerts, "watched_ciks": len(watched), **stats,
            "material_pending": sorted(f["ticker"] for f in m_pending.values()) if material else None,
            "market": poller.stats if poller is not None else None,
            "changed": changed or m_changed or w_changed}


def _market_poller(data_dir: Path, ciks: dict, universe: set, today: date, dry_run: bool, send: Callable,
                   get: Callable, now_fn: Callable, clock: Callable):
    """filing_poller.MarketPoller on Wide-Net's files beside the insider state; confluence runs on a new HIT."""
    from .. import confluence, filing_poller, wide_net
    cik_ticker: dict[int, str] = {}
    for t, cik in ciks.items():  # company_tickers order: the primary listing of each CIK comes first
        if re.fullmatch(r"[A-Z]{1,5}", t or ""):
            cik_ticker.setdefault(int(cik), t)
    sp, lp = Path(data_dir) / wide_net.STATE_FILE, Path(data_dir) / wide_net.LEDGER_FILE
    st = store.load(sp)
    store.prune(st, today, wide_net.DEDUP_DAYS)
    return filing_poller.MarketPoller(
        st, cik_ticker, universe, today, dry_run, send, state_path=sp, ledger_path=lp, get=get, clock=clock,
        now_fn=now_fn, confluence_fn=lambda: confluence.run(dry_run=False, data_dir=data_dir))
