"""Trailing revenue baseline from SEC XBRL companyfacts, for the revenue-impact band.

  https://data.sec.gov/api/xbrl/companyfacts/CIK{cik.zfill(10)}.json
  * declared User-Agent (SEC_USER_AGENT secret), explicit rate limiter (< 8 requests/s)
  * reads facts["us-gaap"][tag]["units"]["USD"] only, trying in order:
      Revenues -> RevenueFromContractWithCustomerExcludingAssessedTax -> SalesRevenueNet
  * keeps facts with a start and end date, filed within the last 18 months
  * classifies by period length: 80-100 days = standalone quarter, 350-380 days = fiscal year
  * dedupes by (start, end), keeping the most recently filed value (restatements win)
  * TTM = the latest annual figure, unless 4 distinct, non-overlapping standalone quarters
    ending after that annual period exist, in which case it is their sum. Quarters that a
    newer annual filing already covers are never added on top of it.
Result tagged SEC_VERIFIED. Foreign filers (no USD units) and London `.L` listings fall back
to `trailing_revenue` in universe.yaml, tagged CONFIG_ESTIMATE; nothing at all = DATA_MISSING.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta
from functools import lru_cache
from typing import Callable, Optional

from .. import http
from ..config import env

log = logging.getLogger(__name__)

TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet")
SEC_VERIFIED, CONFIG_ESTIMATE, DATA_MISSING = "SEC_VERIFIED", "CONFIG_ESTIMATE", "DATA_MISSING"
QUARTER, ANNUAL = (80, 100), (350, 380)
MIN_INTERVAL = 0.15  # seconds between SEC requests: ~6.7/s, under the 10/s fair-access limit and < 8/s


class RateLimiter:
    def __init__(self, min_interval: float = MIN_INTERVAL, clock: Callable = time.monotonic,
                 sleep: Callable = time.sleep):
        self.min_interval, self.clock, self.sleep = min_interval, clock, sleep
        self._last = None
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            if self._last is not None:
                gap = self.min_interval - (now - self._last)
                if gap > 0:
                    self.sleep(gap)
                    now = self.clock()
            self._last = now


# The process-wide SEC limiter: a thread-safe token bucket, 7.5/s with no burst, so any 1-second window
# holds at most 8 requests however many worker threads share it (scanner.limits). RateLimiter above is
# kept for callers that want a simple minimum-gap limiter.
from ..limits import SEC_RATE, TokenBucket  # noqa: E402

LIMITER = TokenBucket(SEC_RATE)


def headers() -> dict:
    return {"User-Agent": env("SEC_USER_AGENT") or "SocialArbitrageScanner/1.0 scanner-bot@example.com",
            "Accept-Encoding": "gzip, deflate"}


def facts_url(cik: int | str) -> str:
    return f"https://data.sec.gov/api/xbrl/companyfacts/CIK{str(int(cik)).zfill(10)}.json"


@lru_cache(maxsize=1)
def cik_map() -> dict[str, int]:
    LIMITER.wait()
    data = http.get("https://www.sec.gov/files/company_tickers.json", headers=headers(), timeout=20).json()
    return {row["ticker"].upper(): int(row["cik_str"]) for row in data.values()}


def fetch_facts(cik: int | str) -> Optional[dict]:
    LIMITER.wait()
    try:
        return http.get(facts_url(cik), headers=headers(), timeout=20).json()
    except Exception as exc:
        log.warning("[WARN] SEC companyfacts failed for CIK %s: %s", cik, str(exc)[:100])
        return None


def _d(s: str) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None


def periods(rows: list[dict], today: date, max_age_days: int = 548) -> tuple[list[dict], list[dict]]:
    """Pure: (quarters, annuals), deduped by (start, end) keeping the latest `filed`,
    excluding facts filed more than `max_age_days` (~18 months) ago."""
    best: dict[tuple, dict] = {}
    for r in rows or []:
        s, e, f = _d(r.get("start")), _d(r.get("end")), _d(r.get("filed"))
        if not (s and e and f) or not isinstance(r.get("val"), (int, float)):
            continue
        if (today - f).days > max_age_days or e > today:
            continue
        k = (s, e)
        if k not in best or f > best[k]["filed"]:
            best[k] = {"start": s, "end": e, "filed": f, "val": float(r["val"]), "form": r.get("form")}
    q, a = [], []
    for p in best.values():
        days = (p["end"] - p["start"]).days
        if QUARTER[0] <= days <= QUARTER[1]:
            q.append(p)
        elif ANNUAL[0] <= days <= ANNUAL[1]:
            a.append(p)
    return sorted(q, key=lambda p: p["end"], reverse=True), sorted(a, key=lambda p: p["end"], reverse=True)


def ttm(quarters: list[dict], annuals: list[dict]) -> Optional[dict]:
    """Pure: latest annual figure, or the sum of 4 non-overlapping quarters newer than it."""
    annual = annuals[0] if annuals else None
    newer = [q for q in quarters if annual is None or q["end"] > annual["end"]]
    chosen: list[dict] = []
    for q in newer:  # newest first; skip any quarter overlapping one already chosen
        if all(q["end"] <= c["start"] or q["start"] >= c["end"] for c in chosen):
            chosen.append(q)
        if len(chosen) == 4:
            break
    if len(chosen) == 4 and (chosen[0]["end"] - chosen[-1]["start"]).days <= 380:
        return {"value": sum(c["val"] for c in chosen), "basis": "4Q",
                "start": chosen[-1]["start"].isoformat(), "end": chosen[0]["end"].isoformat(),
                "filed": max(c["filed"] for c in chosen).isoformat()}
    if annual:
        return {"value": annual["val"], "basis": "FY", "start": annual["start"].isoformat(),
                "end": annual["end"].isoformat(), "filed": annual["filed"].isoformat()}
    return None


def from_facts(facts: Optional[dict], today: date, max_age_days: int = 548) -> Optional[dict]:
    """Pure: first XBRL tag (in TAGS order) with a valid, fresh USD trailing figure."""
    gaap = ((facts or {}).get("facts") or {}).get("us-gaap") or {}
    for tag in TAGS:
        rows = ((gaap.get(tag) or {}).get("units") or {}).get("USD")
        if not rows:
            continue
        q, a = periods(rows, today, max_age_days)
        t = ttm(q, a)
        if t:
            return {**t, "tag": tag, "currency": "USD", "source": SEC_VERIFIED}
    return None


def trailing_revenue(company: dict, today: date, max_age_days: int = 548,
                     facts_fn: Callable = fetch_facts, cik_fn: Callable = cik_map) -> dict:
    t = company["ticker"].upper()
    if not t.endswith(".L"):
        try:
            cik = cik_fn().get(t)
        except Exception as exc:
            log.warning("[WARN] SEC ticker map failed: %s", str(exc)[:100])
            cik = None
        if cik:
            got = from_facts(facts_fn(cik), today, max_age_days)
            if got:
                return got
    if company.get("trailing_revenue"):
        return {"value": float(company["trailing_revenue"]), "currency": company["trailing_revenue_currency"],
                "source": CONFIG_ESTIMATE, "basis": "config"}
    return {"value": None, "currency": None, "source": DATA_MISSING, "basis": None}


def band(revenue_usd: Optional[float], bands: list[dict]) -> str:
    """Pure: smaller companies get a bigger impact from one breakout product."""
    if revenue_usd is None:
        return DATA_MISSING
    for b in bands:
        if revenue_usd <= float(b["max_usd"]):
            return b["band"]
    return "TOO_LARGE"
