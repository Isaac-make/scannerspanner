"""Wide-Net RVOL module: unusual volume on quiet news, US and London.

  [PRE-JUMP | WIDENET_RVOL]  a liquid stock (US >= $3.00, London >= 75p; 20-session average daily
                             value >= $5M / £4M) is up +4% to +18% today (a controlled breakout, not
                             an already-chased +60% spike) on >= 3.0x its 20-session average volume
                             (today's volume so far / the 20 sessions before today), was flat-ish
                             before (-15% to +15% over the 30 days to yesterday's close: neither
                             already run nor a collapse bouncing), closes in the top 25% of today's
                             high-low range (no fading rejection wick) above its 50-day moving
                             average (not a bounce inside a broken downtrend), and
                             the news is quiet (<= 2 Yahoo Finance headlines in the last 48 h): money
                             is moving before a story explains it.

Candidates come from Yahoo Finance's screener (yfinance.screen: today's gainers +4% to +18% with a
price floor, one request per region), pre-filtered on the screener's own volume / 3-month average, then
confirmed on daily history from the shared run cache (scanner.marketdata). Runs while that market is
open (US 09:30-16:00 New York, London 08:00-16:30 London), inside the Wide-Net job; writes only
Wide-Net's files.
"""
from __future__ import annotations

import logging
from datetime import datetime, time as dtime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from . import timing
from .catalysts import DATA_MISSING, HIT, NO_SIGNAL

log = logging.getLogger(__name__)

RVOL = timing.WIDENET_RVOL
MIN_PCT, MAX_PCT, MIN_MULT, MAX_NEWS_48H = 4.0, 18.0, 3.0, 2
MIN_RUN_30D, MAX_RUN_30D = -15.0, 15.0        # 30-day return to yesterday's close
MIN_CLOSE_POS, MA_DAYS = 0.75, 50             # close in the top 25% of today's range; above the 50-day SMA
MIN_PRICE = {"US": 3.0, "UK": 75.0}          # London quotes are in pence on Yahoo (75p)
MIN_ADV = {"US": 5_000_000.0, "UK": 4_000_000.0}  # $ / £ (London: pence x volume / 100; £4M ~ $5M)
PRESCREEN_MULT = 2.0                          # screener volume / 3-month average, before the exact check
MAX_CANDIDATES = 40
HOURS = {"US": (ZoneInfo("America/New_York"), dtime(9, 30), dtime(16, 0)),
         "UK": (ZoneInfo("Europe/London"), dtime(8, 0), dtime(16, 30))}
RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}"


def open_regions(now: datetime) -> list[str]:
    """Pure: the markets in session at `now` (weekdays only)."""
    out = []
    for region, (tz, start, end) in HOURS.items():
        local = now.astimezone(tz)
        if local.weekday() < 5 and start <= local.time() <= end:
            out.append(region)
    return out


def rvol_stats(rows: list[tuple], region: str = "US") -> dict:
    """Pure: [(date, close, volume, high, low)] (last row = today; high / low optional) -> today's move,
    RVOL vs the 20 sessions before today, the 30-day run to yesterday's close, the average daily traded
    value, where today closed in its high-low range (0 = low, 1 = high) and the 50-day SMA (incl. today)."""
    full = [r for r in rows if r[1] and r[1] > 0 and r[2] is not None and r[2] == r[2]]
    hl = full[-1][3:5] if full and len(full[-1]) >= 5 else (None, None)
    rows = [(d, c, v) for d, c, v, *_ in full]
    if len(rows) < 22:
        return {"error": f"only {len(rows)} sessions of history"}
    hi, lo = hl
    pos = None
    if hi is not None and lo is not None and hi == hi and lo == lo and hi >= lo:
        pos = round((rows[-1][1] - lo) / (hi - lo), 3) if hi > lo else 1.0
    sma = round(sum(c for _, c, _ in rows[-MA_DAYS:]) / MA_DAYS, 4) if len(rows) >= MA_DAYS else None
    d_last, close, vol = rows[-1]
    prior = rows[-21:-1]
    avg = sum(v for *_, v in prior) / len(prior)
    adv = sum(c * v for _, c, v in prior) / len(prior) / (100.0 if region == "UK" else 1.0)
    prev_d, prev_close = rows[-2][0], rows[-2][1]
    base = [c for d, c, _ in rows[:-1] if d <= prev_d - timedelta(days=30)]
    return {"close": close, "pct_1d": round((close / prev_close - 1) * 100, 2), "volume": vol,
            "avg_vol20": avg, "rvol": round(vol / avg, 2) if avg > 0 else None, "adv": adv,
            "ret30_prior": round((prev_close / base[-1] - 1) * 100, 2) if base else None,
            "close_pos": pos, "sma50": sma,
            "session": d_last.isoformat() if hasattr(d_last, "isoformat") else str(d_last)}


def rvol_signal(ticker: str, stats: dict, news_48h: Optional[int], region: str = "US",
                min_pct: float = MIN_PCT, min_mult: float = MIN_MULT, max_run: float = MAX_RUN_30D,
                max_news: int = MAX_NEWS_48H, max_pct: float = MAX_PCT, min_run: float = MIN_RUN_30D,
                min_close_pos: float = MIN_CLOSE_POS) -> dict:
    """Pure: HIT when every gate passes; NO_SIGNAL names the first that fails; DATA_MISSING without data."""
    base = {"ticker": ticker, "type": RVOL, "source": f"yahoo_screener_{region.lower()}"}
    if not stats or stats.get("error"):
        return {**base, "status": DATA_MISSING, "reason": f"RVOL: {(stats or {}).get('error') or 'no history'}"}
    price = f"{stats['close']:,.2f}p" if region == "UK" else f"${stats['close']:,.2f}"
    floor = f"{MIN_PRICE[region]:g}p" if region == "UK" else f"${MIN_PRICE[region]:,.2f}"
    why = None
    if stats["close"] < MIN_PRICE[region]:
        why = f"price {price} < {floor}"
    elif stats["adv"] < MIN_ADV[region]:
        why = f"avg daily value {'£' if region == 'UK' else '$'}{stats['adv']:,.0f} < {MIN_ADV[region]:,.0f}"
    elif stats["pct_1d"] < min_pct:
        why = f"up {stats['pct_1d']:+.1f}% (< +{min_pct:g}%)"
    elif stats["pct_1d"] > max_pct:
        why = f"up {stats['pct_1d']:+.1f}% today: an already-chased spike (> +{max_pct:g}%)"
    elif stats["rvol"] is None or stats["rvol"] < min_mult:
        why = f"volume {stats['rvol'] or 0:.1f}x 20-day average (< {min_mult:g}x)"
    elif stats.get("ret30_prior") is None:
        why = "no 30-day history"
    elif stats["ret30_prior"] > max_run:
        why = f"already ran {stats['ret30_prior']:+.1f}% in 30d (> +{max_run:g}%)"
    elif stats["ret30_prior"] < min_run:
        why = f"fell {stats['ret30_prior']:+.1f}% in 30d: a dead-cat bounce, not a base (< {min_run:g}%)"
    elif stats.get("close_pos") is None:
        return {**base, "status": DATA_MISSING, "reason": "RVOL: today's high / low unavailable (close-in-range check)"}
    elif stats["close_pos"] < min_close_pos:
        why = (f"closed at {stats['close_pos']:.0%} of today's range: a fading wick "
               f"(needs the top {100 - min_close_pos * 100:.0f}%)")
    elif stats.get("sma50") is None:
        why = f"no {MA_DAYS}-day moving average (under {MA_DAYS} sessions of history)"
    elif stats["close"] <= stats["sma50"]:
        why = f"close {price} at or below its {MA_DAYS}-day average {stats['sma50']:,.2f}: a broken downtrend"
    elif news_48h is None:
        return {**base, "status": DATA_MISSING, "reason": "RVOL: news feed unavailable (quiet-news check)"}
    elif news_48h > max_news:
        why = f"{news_48h} headlines in 48h: the move has a story (> {max_news})"
    detail = f"{stats['pct_1d']:+.1f}% on {stats['rvol'] or 0:.1f}x 20-day volume, last {price}"
    market = {"close": stats["close"], "ret30": stats.get("ret30_prior"), "market_cap": None}
    if why:
        return {**base, "status": NO_SIGNAL, "reason": f"{detail}: {why}", "market": market}
    return {**base, "status": HIT, "market": market, "rvol": stats["rvol"], "pct_1d": stats["pct_1d"],
            "reason": f"{detail}, {news_48h} headline(s) in 48h (quiet news); 30d run {stats['ret30_prior']:+.1f}%; "
                      f"closed at {stats['close_pos']:.0%} of the day's range, above the {MA_DAYS}-day average"}


def count_recent(xml_text: str, now: datetime, hours: int = 48) -> int:
    """Pure: RSS <item>s published within `hours` of now."""
    import xml.etree.ElementTree as ET
    n = 0
    for it in ET.fromstring(xml_text).iter("item"):
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if timedelta(0) <= now - when <= timedelta(hours=hours):
            n += 1
    return n


# ---------------------------------------------------------------- network (injectable)

def news_count(ticker: str, now: datetime) -> Optional[int]:
    from . import http, limits
    try:
        limits.host("yahoo").wait()
        return count_recent(http.get(RSS_URL.format(ticker=ticker), headers={"User-Agent": http.BROWSER_UA},
                                     timeout=15).text, now)
    except Exception as exc:
        log.info("Yahoo RSS failed for %s: %s", ticker, type(exc).__name__)
        return None


def screen(region: str) -> list[dict]:
    """yfinance screener: today's +4% to +18% gainers above the price floor (one request per region)."""
    import yfinance as yf
    from yfinance import EquityQuery as Q
    from . import limits
    where = [Q("gt", ["percentchange", MIN_PCT]), Q("lte", ["percentchange", MAX_PCT]),
             Q("gte", ["intradayprice", MIN_PRICE[region]]),
             Q("gt", ["dayvolume", 100_000])]
    where.append(Q("eq", ["region", "us"]) if region == "US" else Q("eq", ["exchange", "LSE"]))
    limits.host("yahoo").wait()
    res = yf.screen(Q("and", where), size=250, sortField="percentchange", sortAsc=False) or {}
    out = []
    for q in res.get("quotes") or []:
        t = q.get("symbol") or ""
        if region == "UK" and not t.endswith(".L"):
            continue
        avg = q.get("averageDailyVolume3Month") or q.get("averageDailyVolume10Day") or 0
        out.append({"ticker": t, "pct": q.get("regularMarketChangePercent"), "volume": q.get("regularMarketVolume") or 0,
                    "avg3m": avg, "region": region})
    return out


def _daily(ticker: str) -> list[tuple]:
    """[(date, close, volume, high, low)] for the year (today's bar included while the market is open)."""
    from . import marketdata
    return [(b["date"], b["close"], b["volume"], b["high"], b["low"]) for b in marketdata.bars(ticker, ttl=300)]


def module(st: dict, now: datetime, c: dict, screen_fn: Callable = screen, daily_fn: Callable = _daily,
           news_fn: Callable = news_count, prefetch: Optional[Callable] = None) -> tuple[list[dict], list[str]]:
    """The Wide-Net RVOL module: (results, errors). Nothing runs while both markets are closed."""
    regions = c.get("rvol_regions") or open_regions(now)
    if not regions:
        return [], []
    pmap = prefetch or (lambda fn, xs: [fn(x) for x in xs])
    errors, cands = [], []
    for region in regions:
        try:
            rows = screen_fn(region)
        except Exception as exc:
            errors.append(f"Yahoo screener ({region}) unavailable ({type(exc).__name__})")
            continue
        for q in rows:
            if q.get("avg3m") and q["volume"] / q["avg3m"] >= PRESCREEN_MULT:
                cands.append(q)
    cands = sorted(cands, key=lambda q: -(q["volume"] / q["avg3m"]))[:MAX_CANDIDATES]

    def one(q: dict) -> dict:
        t, region = q["ticker"], q["region"]
        try:
            stats = rvol_stats(daily_fn(t), region)
        except Exception as exc:
            stats = {"error": f"history {type(exc).__name__}"}
        first = rvol_signal(t, stats, 0, region)  # every price / volume gate before spending a news request
        if first["status"] != HIT:
            return first
        return rvol_signal(t, stats, news_fn(t, now), region)

    return pmap(one, cands), errors
