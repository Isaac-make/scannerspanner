"""Clustered open-market insider buying from SEC Form 4 filings (US listings only).

  https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json   (issuer's filing index)
  https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{form4.xml}

* declared User-Agent (SEC_USER_AGENT secret) and the shared SEC rate limiter (< 8 requests/s)
* only Form 4s filed in the last 30 days, and only transactions dated in the last 30 days
* only open-market purchases: transactionCode "P" acquired ("A"). Grants (A), option
  exercises (M), tax withholding (F), sales (S) and everything else are ignored
* only officers and directors count (a 10% owner who is neither is not an insider here)
* INSIDER_CLUSTER = >= 2 distinct reporting insiders AND >= $100,000 bought in total AND at least
  one of them an executive officer (CEO, CFO, COO, President; not Vice President) or a board
  Director (Task M: never only junior officers or passive holders)
* INSIDER_SINGLE_LARGE = one insider who is the CEO, CFO, COO, President (not Vice President) or a
  board Director bought >= $250,000 on the open market in the 30 days (that insider's purchases
  summed). Raised only when the same ticker is not already an INSIDER_CLUSTER hit.
* Trend Confirmation Gate (Task M, trend_check; applied before any alert by the evening scan and
  the intraday Form 4 watcher): the stock must close ABOVE its 50-day simple average, OR be up
  +2.0% to +15.0% over 30 days (+15% is the cap of that band: a stock already up more must be
  above its average instead). Learnings to 2026-12-16: insiders buying falling knives (30d < +5%:
  DDS, CTRN) averaged -6.6% vs -0.3% for buys into a positive trend (> +8%). Neither number
  available (fewer than 50 closes and no 30-day base) = DATA_MISSING. The gate's numbers go in the
  ledger's existing `reason` column (columns unchanged).
* Squeeze-tension exclusion (Task N, squeeze_gate; after the trend gate, in the evening scan and
  the intraday Form 4 watcher): a buy whose stock carries the squeeze-tension tag (short >= 15% of
  float AND >= 5.0 days to cover) is not alerted, logged or traded, only listed as `adapt_blocked`
  in the run summary. Learnings to 2026-12-18: tagged INSIDER alerts -8.9% (n=2) vs -2.9% (n=5)
  untagged, the pattern already blocked for OPTIONS_SWEEP and Wide-Net.
London `.L` (and any non-US) tickers have no Form 4s: DATA_MISSING, never an error.

Stop-loss / exit (this scanner's own rule; the spec gives none for insiders): stop = 10% below the
insiders' share-weighted average purchase price; exit = latest purchase + 60 calendar days,
rolled back to Friday if that lands on a weekend.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Callable, Optional

from .. import http
from ..commerce import sec_revenue
from . import DATA_MISSING, HIT, INSIDER_CLUSTER, INSIDER_SINGLE_LARGE, NO_SIGNAL, exit_date

log = logging.getLogger(__name__)

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
DEFAULTS = {"window_days": 30, "min_insiders": 2, "min_total_usd": 100_000, "max_filings": 40,
            "stop_below_avg_pct": 10.0, "exit_days": 60, "min_single_usd": 250_000,
            "trend_sma_days": 50, "trend_min_ret30": 2.0, "trend_max_ret30": 15.0}
SENIOR_RE = re.compile(r"\b(CEO|CFO|COO|Chief Executive|Chief Financial|Chief Operating|President)\b", re.I)
VICE_RE = re.compile(r"\bvice\b|\b[SE]?VP\b", re.I)


def submissions_url(cik: int | str) -> str:
    return SUBMISSIONS.format(cik=str(int(cik)).zfill(10))


def is_us(company: dict) -> bool:
    return not company["ticker"].upper().endswith(".L") and (company.get("geo") or "US").upper() == "US"


def _txt(node: Optional[ET.Element], path: str) -> Optional[str]:
    if node is None:
        return None
    el = node.find(path)
    if el is None or el.text is None:
        return None
    return el.text.strip() or None


def _flag(node: Optional[ET.Element], path: str) -> bool:
    return (_txt(node, path) or "").lower() in ("1", "true")


def _float(s: Optional[str]) -> Optional[float]:
    try:
        return float(s) if s is not None else None
    except ValueError:
        return None


def parse_form4(xml_text: str) -> dict:
    """Pure: {"issuer_cik", "owners": [{cik, name, director, officer, title}], "transactions": [...]}"""
    root = ET.fromstring(xml_text)
    owners = []
    for o in root.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        owners.append({"cik": _txt(o, "reportingOwnerId/rptOwnerCik"), "name": _txt(o, "reportingOwnerId/rptOwnerName"),
                       "director": _flag(rel, "isDirector"), "officer": _flag(rel, "isOfficer"),
                       "title": _txt(rel, "officerTitle")})
    txs = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        txs.append({"date": _txt(t, "transactionDate/value"), "code": _txt(t, "transactionCoding/transactionCode"),
                    "shares": _float(_txt(t, "transactionAmounts/transactionShares/value")),
                    "price": _float(_txt(t, "transactionAmounts/transactionPricePerShare/value")),
                    "acq_disp": _txt(t, "transactionAmounts/transactionAcquiredDisposedCode/value")})
    return {"issuer_cik": _txt(root, "issuer/issuerCik"), "owners": owners, "transactions": txs}


def purchases(form: dict) -> list[dict]:
    """Pure: open-market purchases (code P, acquired) by officers / directors in one Form 4."""
    insiders = [o for o in form["owners"] if o["director"] or o["officer"]]
    if not insiders:
        return []
    owner = insiders[0]  # joint filings: credited to the first officer / director listed
    out = []
    for t in form["transactions"]:
        if (t["code"] or "").upper() != "P" or (t["acq_disp"] or "A").upper() != "A":
            continue  # A (grant), M (option exercise), F (tax), S (sale), G (gift) ... never count
        if not t["shares"] or t["shares"] <= 0 or not t["date"]:
            continue
        try:
            d = date.fromisoformat(t["date"][:10])
        except ValueError:
            continue
        out.append({"owner_cik": owner["cik"] or owner["name"], "owner": owner["name"],
                    "role": owner["title"] or ("Director" if owner["director"] else "Officer"),
                    "director": bool(owner["director"]),
                    "date": d, "shares": t["shares"], "price": t["price"] or 0.0,
                    "usd": round(t["shares"] * (t["price"] or 0.0), 2)})
    return out


def to_json(b: dict) -> dict:
    return {**b, "date": b["date"].isoformat()}


def from_json(b: dict) -> dict:
    return {**b, "date": date.fromisoformat(b["date"][:10])}


def cluster(ticker: str, buys: list[dict], today: date, cfg: Optional[dict] = None) -> dict:
    """Pure: the INSIDER_CLUSTER verdict from open-market purchases."""
    c = {**DEFAULTS, **(cfg or {})}
    since = today - timedelta(days=int(c["window_days"]))
    seen, recent = set(), []
    for b in buys:  # a Form 4/A or duplicate filing must not count twice
        k = (b["owner_cik"], b["date"], b["shares"], b["price"])
        if since <= b["date"] <= today and k not in seen:
            seen.add(k)
            recent.append(b)
    insiders = sorted({b["owner_cik"] for b in recent})
    total = round(sum(b["usd"] for b in recent), 2)
    out = {"ticker": ticker, "type": INSIDER_CLUSTER, "status": NO_SIGNAL, "insider_count": len(insiders),
           "total_usd": total, "purchases": len(recent),
           "insiders": sorted({f"{b['owner']} ({b['role']})" for b in recent}),
           "buys": [to_json(b) for b in sorted(recent, key=lambda b: b["date"])]}
    if not recent:
        return {**out, "reason": f"no open-market officer/director purchases in {c['window_days']} days"}
    shares = sum(b["shares"] for b in recent)
    avg = sum(b["shares"] * b["price"] for b in recent) / shares if shares else 0.0
    out.update(avg_price=round(avg, 4),
               stop_loss=round(avg * (1 - c["stop_below_avg_pct"] / 100), 4) if avg else None,
               last_purchase=max(b["date"] for b in recent).isoformat(),
               exit_date=exit_date(max(b["date"] for b in recent), int(c["exit_days"])).isoformat())
    if len(insiders) < c["min_insiders"] or total < c["min_total_usd"]:
        return {**out, "reason": f"{len(insiders)} insider(s), ${total:,.0f} "
                                 f"(need >= {c['min_insiders']} and >= ${c['min_total_usd']:,.0f})"}
    if not any(senior(b) for b in recent):
        return {**out, "reason": f"{len(insiders)} insiders bought ${total:,.0f}, but none a CEO / CFO / COO / "
                                 f"President or Director"}
    return {**out, "status": HIT, "reason": f"{len(insiders)} insiders bought ${total:,.0f} in {c['window_days']} days"}


def senior(b: dict) -> bool:
    """Pure: CEO, CFO, COO, President (not Vice / SVP / EVP) or a board director."""
    role = b.get("role") or ""
    if b.get("director") or role == "Director":
        return True
    return bool(SENIOR_RE.search(role)) and not VICE_RE.search(role)


def single_large(ticker: str, buys: list[dict], today: date, cfg: Optional[dict] = None) -> dict:
    """Pure: the INSIDER_SINGLE_LARGE verdict: the senior insider with the largest open-market buying
    in the window, HIT at >= min_single_usd (default $250,000)."""
    c = {**DEFAULTS, **(cfg or {})}
    by_owner: dict = {}
    for b in buys:
        if senior(b):
            by_owner.setdefault(b["owner_cik"], []).append(b)
    best = None
    for owner_buys in by_owner.values():
        v = cluster(ticker, owner_buys, today, {**c, "min_insiders": 1, "min_total_usd": c["min_single_usd"]})
        if best is None or v["total_usd"] > best["total_usd"]:
            best = v
    if best is None or not best["purchases"]:
        return {"ticker": ticker, "type": INSIDER_SINGLE_LARGE, "status": NO_SIGNAL, "insider_count": 0, "total_usd": 0.0,
                "reason": f"no CEO / CFO / COO / President / Director open-market purchase in {c['window_days']} days"}
    who = best["insiders"][0] if best["insiders"] else "insider"
    if best["status"] == HIT:
        reason = f"{who} bought ${best['total_usd']:,.0f} in {c['window_days']} days"
    else:
        reason = f"{who} bought ${best['total_usd']:,.0f} (< ${c['min_single_usd']:,.0f})"
    return {**best, "type": INSIDER_SINGLE_LARGE, "reason": reason}


def trend_gate(r: dict, closes: list[tuple[date, float]], today: date, cfg: Optional[dict] = None) -> dict:
    """Pure: an insider HIT kept only in an uptrend (see the module docstring); others unchanged."""
    if r.get("status") != HIT:
        return r
    from .options_flow import return_30d, sma
    c = {**DEFAULTS, **(cfg or {})}
    n, lo, hi = int(c["trend_sma_days"]), float(c["trend_min_ret30"]), float(c["trend_max_ret30"])
    good = sorted((d, x) for d, x in closes if x and x > 0 and d <= today)
    spot = good[-1][1] if good else None
    avg, ret = sma(good, n), return_30d(good, today)
    if spot is None or (avg is None and ret is None):
        return {**r, "status": DATA_MISSING, "reason": f"{r.get('reason') or ''}; trend gate: no price history".lstrip("; ")}
    nums = (f"close {spot:,.2f} vs {n}d avg {'n/a' if avg is None else f'{avg:,.2f}'}, "
            f"30d {'n/a' if ret is None else f'{ret:+.1f}%'}")
    if avg is not None and spot > avg:
        return {**r, "reason": f"{r['reason']}; trend ok: above {n}d avg ({nums})"}
    if ret is not None and lo <= ret <= hi:
        return {**r, "reason": f"{r['reason']}; trend ok: 30d in +{lo:g}% to +{hi:g}% ({nums})"}
    return {**r, "status": NO_SIGNAL, "reason": f"{r['reason']}; trend gate: {nums}: buying into a downtrend "
                                                f"(need above the {n}d avg or 30d +{lo:g}% to +{hi:g}%)"}


def _closes(ticker: str) -> list[tuple[date, float]]:
    from .. import marketdata  # shared, cached daily history
    return [(d, c) for d, c, _ in marketdata.daily(ticker, marketdata.SESSIONS_3MO)]


closes_fn: Callable = _closes  # tests replace it (tests/conftest.py)


def trend_check(r: dict, today: date, cfg: Optional[dict] = None) -> dict:
    """trend_gate over the stock's recent closes (closes_fn). Never raises."""
    if r.get("status") != HIT:
        return r
    try:
        closes = closes_fn(r["ticker"])
    except Exception as exc:
        log.info("trend gate: closes for %s failed: %s", r["ticker"], type(exc).__name__)
        closes = []
    return trend_gate(r, closes, today, cfg)


def squeeze_gate(r: dict) -> dict:
    """Pure: an insider HIT whose `squeeze` lookup says SQUEEZE_TENSION is held (see the module
    docstring); anything else passes through unchanged."""
    from . import squeeze
    if r.get("status") != HIT or (r.get("squeeze") or {}).get("status") != squeeze.SQUEEZE_TENSION:
        return r
    return {**r, "status": NO_SIGNAL, "reason": f"{r.get('reason') or ''}; squeeze-tension tag: blocked "
                                                f"(tagged insider buys -8.9% vs -2.9%, learnings 2026-12-18)".lstrip("; ")}


def recent_form4s(submissions: dict, today: date, days: int = 30, cap: int = 40) -> list[dict]:
    """Pure: Form 4s filed in the last `days` days, newest first, at most `cap`."""
    r = ((submissions or {}).get("filings") or {}).get("recent") or {}
    forms, accs, dates, docs = (r.get(k) or [] for k in ("form", "accessionNumber", "filingDate", "primaryDocument"))
    since = today - timedelta(days=days)
    out = []
    for form, acc, fd, doc in zip(forms, accs, dates, docs):
        try:
            filed = date.fromisoformat(fd)
        except (TypeError, ValueError):
            continue
        if form == "4" and since <= filed <= today and doc:
            out.append({"accession": acc, "filed": filed, "doc": doc.split("/")[-1]})  # drop xslF345X05/ (HTML view)
    return sorted(out, key=lambda f: f["filed"], reverse=True)[:cap]


def _sec_get(url: str):
    sec_revenue.LIMITER.wait()
    return http.get(url, headers=sec_revenue.headers(), timeout=20)


def _cik(ticker: str) -> Optional[int]:
    return sec_revenue.cik_map().get(ticker.upper())


def check(company: dict, today: date, cfg: Optional[dict] = None, get: Callable = _sec_get,
          cik_lookup: Callable = _cik) -> dict:
    """One ticker: never raises."""
    c = {**DEFAULTS, **(cfg or {})}
    t = company["ticker"]
    base = {"ticker": t, "type": INSIDER_CLUSTER}
    if not is_us(company):
        return {**base, "status": DATA_MISSING, "reason": "non-US listing: no SEC Form 4 filings"}
    try:
        cik = cik_lookup(t)
    except Exception as exc:
        return {**base, "status": DATA_MISSING, "reason": f"SEC ticker map unavailable ({type(exc).__name__})"}
    if not cik:
        return {**base, "status": DATA_MISSING, "reason": "ticker not in the SEC CIK map"}
    try:
        subs = get(submissions_url(cik)).json()
    except Exception as exc:
        return {**base, "status": DATA_MISSING, "reason": f"SEC submissions failed ({type(exc).__name__})"}
    filings = recent_form4s(subs, today, int(c["window_days"]), int(c["max_filings"]))
    buys, failed = [], 0
    for f in filings:
        url = ARCHIVE.format(cik=int(cik), acc=f["accession"].replace("-", ""), doc=f["doc"])
        try:
            form = parse_form4(get(url).text)
        except Exception as exc:
            failed += 1
            log.info("Form 4 %s for %s unreadable: %s", f["accession"], t, type(exc).__name__)
            continue
        if form["issuer_cik"] and int(form["issuer_cik"]) != int(cik):
            continue  # the company's own filings as a reporting owner of another issuer
        buys += purchases(form)
    out = cluster(t, buys, today, c)
    out.update(form4_checked=len(filings), form4_failed=failed)
    if out["status"] != HIT:  # a cluster already covers it: one alert per ticker
        out["single_large"] = single_large(t, buys, today, c)
    if filings and failed == len(filings):
        return {**out, "status": DATA_MISSING, "reason": f"all {failed} Form 4 documents unreadable"}
    if failed:
        log.warning("[WARN] %s: %d of %d Form 4 documents unreadable; verdict uses the rest", t, failed, len(filings))
        out["reason"] = f"{out.get('reason') or ''} ({failed}/{len(filings)} Form 4s unreadable)".strip()
    return out
