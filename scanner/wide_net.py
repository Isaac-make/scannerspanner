"""Wide-Net Discovery Engine: `python -m scanner watch-widenet [--dry-run]` (widenet.yml, every 2 h at :15).

Looks beyond config/universe.yaml for early, not-yet-priced signals in free public data (no SerpApi;
only SEC_USER_AGENT and the optional BLUESKY_* secrets). Three modules, each alerting on its own type:

  [PRE-JUMP | WIDENET_SOCIAL]    Reddit (r/wallstreetbets, r/stocks, r/investing, r/BuyItForLife,
                                 r/gaming, r/SkincareAddiction) via the Arctic Shift mirror, because
                                 reddit.com's own JSON answers 403 to keyless clients. A ticker (cashtag
                                 checked against SEC's list) or a universe brand whose unique-author
                                 mentions in the last 24 h are >= +300% over its 14-day daily baseline
                                 (at least min_mentions authors; >= 7 days of history first). Bluesky
                                 (authenticated with BLUESKY_*; the public search answers 403) counts
                                 the spiking names' 24 h authors as confirmation, never as a gate.
  [PRE-JUMP | WIDENET_CATALYST]  Apple App Store top grossing (RSS) and Steam most-played (its own
                                 last_week_rank) rank jumps of >= 20 places for an app or game whose
                                 developer / publisher is a listed company; Polymarket and Kalshi
                                 markets naming a listed company whose probability moved >= 15 points
                                 in 24 h and is still between 5% and 95% (a market resolving or passing
                                 its deadline is not news); the stock impact's direction is not inferred.
  [PRE-JUMP | WIDENET_FILING]    USAspending.gov new federal contract awards >= 10% of the recipient's
                                 trailing revenue, and SEC EDGAR 8-K Item 1.01 filings naming a commercial
                                 agreement (supply / distribution / licence / collaboration ...) or Item
                                 1.01 / 7.01 filings raising guidance, read in the 8-K and its EX-99 press
                                 releases only (never contract boilerplate), for market caps <= $10B. Universe tickers' 8-Ks are left
                                 to MATERIAL_8K so one filing never votes twice in confluence.

Every hit must still be un-run: 30-day return <= +20% (DATA_MISSING without price history), price
>= $1. New TYPE:ticker alerts are deduplicated for 14 days.

Size floor (size_gate, every module: SOCIAL, CATALYST, FILING, 13D, 13G, RVOL, and the poller's
8-K / Form 4 / 13D / 13G): last close >= $5.00 and market cap >= $300M (London: >= 400p and
>= £236M, Yahoo's London caps being in GBP); an unknown cap fails. Below it nothing is logged.

Confluence-only mode (trade_mode, ledger columns trade_mode / mode_reason): every row is still
logged and scored, but only a TRADE row is a virtual £1,000 trade (Scoreboard, Open Trades,
learnings; scorecard.trade_rows):
  WATCH  squeeze-tension tag (crowded shorts: the Short-Squeeze Tension Multiplier now penalises)
  TRADE  another engine alerted the ticker in the 45 days up to the alert (confluence), or a
         verified 8-K guidance raise / commercial contract (edgar_8k WIDENET_FILING) on a company
         with market cap >= $500M and price >= $5.00
  WATCH  anything else (a solo Wide-Net signal: NO EDGE on its own)

Files: data/widenet_state.json (dedupe stamps, mention history, chart snapshots, seen filings /
awards, last run) and data/widenet_ledger.csv (scorecard-ready: date, alert_utc, ticker, entry_price),
both written atomically, merged by merge3.py on concurrent pushes. --dry-run writes and sends nothing.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Optional

from . import config, http, timing
from .catalysts import DATA_MISSING, HIT, NO_SIGNAL, squeeze, store
from .sources.text import normalize

log = logging.getLogger(__name__)

WIDENET = timing.WIDENET
SOCIAL, CATALYST, FILING = timing.WIDENET_SOCIAL, timing.WIDENET_CATALYST, timing.WIDENET_FILING
OWN_13D, OWN_13G, RVOL = timing.WIDENET_13D, timing.WIDENET_13G, timing.WIDENET_RVOL
TYPES = (SOCIAL, CATALYST, FILING, OWN_13D, OWN_13G, RVOL)
DEDUP_DAYS = 14
STATE_FILE, LEDGER_FILE = "widenet_state.json", "widenet_ledger.csv"
LEDGER_FIELDS = ["date", "run_utc", "alert_utc", "ticker", "type", "engine", "signal_detail", "source", "url",
                 "entry_price", "move_30d_pct", "market_cap_usd", "short_float", "days_to_cover", "squeeze",
                 "days_to_earnings", "timing", "alerted", "trade_mode", "mode_reason"]
MIN_PRICE_USD, MIN_CAP_USD = 5.0, 300e6       # size floor, every Wide-Net module
GBPUSD = 1.27                                 # approximate: London floors in GBP / pence
MIN_PRICE_UK_PENCE = 400.0                    # ~$5 (Yahoo quotes London in pence)
TRADE_8K_CAP_USD = 500e6                      # a verified 8-K trades solo only at >= $500M ...
TRADE_8K_PRICE_USD = 5.0                      # ... and >= $5.00
CONFIRM_DAYS = 45                             # confluence window (as scanner/confluence)
TRADE, WATCH = "TRADE", "WATCH"
DEFAULTS = {
    "subreddits": ["wallstreetbets", "stocks", "investing", "BuyItForLife", "gaming", "SkincareAddiction"],
    "reddit_pages": 3, "spike_pct": 300.0, "min_mentions": 8, "baseline_days": 14, "min_baseline_days": 7,
    "bluesky_max_queries": 20,
    "min_rank_jump": 20, "apple_limit": 200, "steam_max_details": 15,
    "min_prob_shift": 0.15, "prob_band": [0.20, 0.85], "polymarket_limit": 500, "polymarket_min_volume_24h": 10000.0,
    "kalshi_categories": ["Companies", "Financials", "Science and Technology", "Entertainment"],
    "kalshi_pages": 5, "kalshi_min_volume_24h": 100.0,
    "max_market_cap_usd": 10e9, "min_award_share": 0.10, "min_award_usd": 5e6, "award_lookback_days": 14,
    "award_pages": 3, "edgar_pages": 3, "max_8k_texts": 30,
    "max_return_30d_pct": 20.0, "min_price": 1.0, "timeout": 30,
    "max_alerts_per_day": 5,
}
# catalyst strength for the daily cap (higher logs first): 8-K guidance / contract > insider buy /
# federal award > activist 13D > RVOL > prediction market / chart jump > 13G stake / social spike
SOURCE_STRENGTH = {"edgar_8k": 5.0, "edgar_form4": 4.5, "usaspending": 4.5}
TYPE_STRENGTH = {timing.WIDENET_13D: 4.0, timing.WIDENET_RVOL: 3.0, timing.WIDENET_CATALYST: 2.5,
                 timing.WIDENET_13G: 2.0, timing.WIDENET_SOCIAL: 2.0}
MIN_BIOTECH_CAP_USD = 250e6
BIOTECH_NAME_RE = re.compile(r"therapeutic|pharma|\bbio(?:tech\w*|scien\w*|pharm\w*|logic\w*|\b)|oncolog|genomic|vaccin",
                             re.I)
CLINICAL_RE = re.compile(r"\bclinical[- ](?:trials?|stud(?:y|ies)|stage|data|hold|programs?)\b"
                         r"|\bphase\s*(?:1|2|3|i{1,3})[ab]?\b|\bFDA\b|\btopline\b|\bPDUFA\b|\bpivotal (?:trial|study)\b"
                         r"|\bdrug candidates?\b|\bpatients? (?:were |was )?(?:dosed|enrolled)\b", re.I)
ARCTIC = "https://arctic-shift.photon-reddit.com/api/posts/search"
ARCTIC_BREAK = 2   # consecutive subreddits failing = the mirror is down: skip the rest of this run
APPLE_TOP_GROSSING = "https://itunes.apple.com/us/rss/topgrossingapplications/limit={n}/json"
STEAM_MOST_PLAYED = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/"
STEAM_APP = "https://store.steampowered.com/api/appdetails"
POLYMARKET = "https://gamma-api.polymarket.com/markets"
KALSHI_EVENTS = "https://api.elections.kalshi.com/trade-api/v2/events"
USASPENDING = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
JSON_HEADERS = {"User-Agent": http.BOT_UA, "Accept": "application/json"}

# cashtags that are funds, indices, currencies or chatter, never a company signal
NOT_COMPANIES = {"SPY", "QQQ", "IWM", "DIA", "VOO", "VTI", "TQQQ", "SQQQ", "UVXY", "VIX", "VXX", "ARKK", "SOXL",
                 "SOXS", "TLT", "GLD", "SLV", "USO", "SPX", "NDX", "BTC", "ETH", "USD", "EUR", "GBP", "YOLO",
                 "CEO", "IPO", "ATH", "DD", "FD", "EPS", "GDP", "CPI", "FOMC", "SEC", "ETF", "AI", "IMO"}
# one-word company names that are also everyday words: not matched in free text
COMMON_WORDS = {"target", "visa", "block", "match", "gap", "best", "general", "national", "american", "united",
                "first", "global", "international", "energy", "capital", "financial", "digital", "health", "trust",
                "growth", "value", "power", "world", "group", "systems", "solutions", "technologies", "partners",
                "resources", "brands", "foods", "apple", "amazon", "meta", "alphabet", "oracle", "shell", "lucid",
                "rivian", "coinbase", "robinhood", "carvana", "chewy", "roblox", "unity", "snap", "pinterest"}
# company names that are everyday English words: a bare "next" / "gap" / "open" in a prediction-market
# question or a post is NOT the company. They count only as the full name ("Next plc", "Gap Inc") or
# in ticker form ($NXT, (NXT), (NXT.L)).
COMMON_TICKER_WORDS = {"next", "all", "now", "gap", "best", "true", "play", "love", "cash", "fast", "real", "open",
                       "post", "big", "one", "two", "five"}
EXPLICIT_SUFFIX = r"(?:plc|inc\.?|incorporated|corp\.?|corporation|co\.?|company|ltd\.?|limited|group|holdings)"
SUFFIX_RE = re.compile(r"\b(the|inc|incorporated|corp|corporation|co|company|companies|ltd|limited|llc|plc|lp|"
                       r"holdings?|group|sa|nv|ag|se|de|class [a-c]|ord|ordinary shares?|common stock|new|/\w\w)\b")
PLAIN_TICKER_RE = re.compile(r"^[A-Z]{1,5}$")
CASHTAG_RE = re.compile(r"(?<![\w$])\$([A-Za-z]{1,5})(?![A-Za-z0-9])")
_POOL = cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="widenet")
WORKERS = 8  # parallel lookups (Yahoo context, 8-K texts); SEC calls still share the <= 8/s limiter


def prefetch(fn: Callable, items) -> list:
    """fn over items on up to WORKERS threads (order kept). A separate short-lived pool, so a fn that
    itself waits on _POOL (context) can never deadlock it. Exceptions propagate per item."""
    items = list(items)
    if len(items) <= 1:
        return [fn(i) for i in items]
    with cf.ThreadPoolExecutor(max_workers=min(WORKERS, len(items)), thread_name_prefix="widenet-pf") as ex:
        return list(ex.map(fn, items))


def _f(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def _get_json(url: str, **kw) -> Any:
    r = http.get(url, headers=JSON_HEADERS, timeout=kw.pop("timeout", 30), **kw)
    r.raise_for_status()
    return r.json()


def _post_json(url: str, payload: dict) -> Any:
    r = http.session().post(url, json=payload, headers=JSON_HEADERS, timeout=40)
    r.raise_for_status()
    return r.json()


def _sec_get(url: str):
    from .catalysts.insider import _sec_get as get  # SEC limiter + SEC_USER_AGENT
    r = get(url)
    r.raise_for_status()
    return r


def _default_send(title: str, body: str) -> int:
    from .notify import _send
    return _send(title, body)


# ---------------------------------------------------------------- who is this? (pure)

def norm_name(name: str) -> str:
    """'Playtika Holding Corp.' -> 'playtika'; 'AeroVironment, Inc.' -> 'aerovironment'."""
    s = normalize(str(name or "").replace("&", " and ")).replace("'", "")
    return re.sub(r"\s+", " ", SUFFIX_RE.sub(" ", s)).strip()


class Resolver:
    """Text -> tickers, from config/universe.yaml (names + brands) and SEC's company_tickers.json."""

    def __init__(self, companies: list[dict], sec_rows: list[dict]):
        self.universe = {c["ticker"].upper(): c for c in companies}
        self.sec = {r["ticker"].upper() for r in sec_rows}
        self.cik_ticker: dict[int, str] = {}
        self.alias: dict[str, str] = {}      # normalised universe name / brand -> ticker (free text ok)
        self.names: dict[str, str] = {}      # normalised SEC title -> ticker (exact company names)
        sec_rows = [r for r in sec_rows if PLAIN_TICKER_RE.match(str(r.get("ticker") or "").upper())]
        self.sec = {r["ticker"].upper() for r in sec_rows}
        for r in sec_rows:                    # SEC lists the primary share class first
            self.cik_ticker.setdefault(int(r["cik"]), r["ticker"].upper())
            n = norm_name(r.get("title"))
            if len(n) >= 4:
                self.names.setdefault(n, r["ticker"].upper())
        for t, c in self.universe.items():
            for a in [c.get("name")] + list(c.get("brands") or []):
                n = norm_name(a)
                if len(n) >= 3 and n not in COMMON_WORDS:
                    self.alias.setdefault(n, t)
                    self.names.setdefault(n, t)
        self.max_words = max([len(k.split()) for k in list(self.alias) + list(self.names)] or [1])

    def known(self, ticker: str) -> bool:
        t = ticker.upper()
        return t not in NOT_COMPANIES and (t in self.sec or t in self.universe)

    def cashtags(self, text: str) -> set[str]:
        """$TICKER: a listed US ticker, else a London universe name by its root ($NXT -> NXT.L)."""
        roots = {t.split(".")[0]: t for t in self.universe if t.endswith(".L")}
        out = set()
        for m in CASHTAG_RE.findall(text or ""):
            m = m.upper()
            if self.known(m):
                out.add(m)
            elif m in roots and m not in NOT_COMPANIES:
                out.add(roots[m])
        return out

    def find(self, text: str, sec_names: bool = False, proper: bool = False) -> set[str]:
        """Cashtags, universe names / brands, and (sec_names) listed company names in free text.
        proper: a one-word name only counts when the text capitalises it (a proper noun)."""
        found = self.cashtags(text)
        words = norm_name(text).split()
        for n in range(1, min(self.max_words, 5) + 1):
            for i in range(len(words) - n + 1):
                g = " ".join(words[i:i + n])
                t = self.alias.get(g)
                if t is None and sec_names and g in self.names and (n > 1 or (len(g) >= 5 and g not in COMMON_WORDS)):
                    t = self.names[g]
                if t and n == 1 and g in COMMON_TICKER_WORDS and not _explicit(text, g, t):
                    continue  # "the next James Bond song" is not Next plc
                if t and (n > 1 or not proper or _capitalised(text, g)):
                    found.add(t)
        return found

    def company(self, name: str) -> Optional[str]:
        """The listed company with exactly this name (suffixes ignored), else None."""
        n = norm_name(name)
        return self.alias.get(n) or self.names.get(n)


def _explicit(text: str, word: str, ticker: str) -> bool:
    """A common-word company name used unmistakably: "Next plc", "$NXT", "(NXT)" or "(NXT.L)"."""
    root = re.escape(ticker.split(".")[0])
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(word)}\s+{EXPLICIT_SUFFIX}(?![A-Za-z])", text or "", re.I)
                or re.search(rf"(?:\${root}(?![A-Za-z0-9])|\({root}(?:\.L)?\))", text or "", re.I))


def _capitalised(text: str, word: str) -> bool:
    """`word` appears in `text` starting with a capital letter (Tesla, NVIDIA), not as a plain word."""
    return any(m.group(0)[:1].isupper()
               for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", text, re.I))


@lru_cache(maxsize=1)
def sec_companies() -> list[dict]:
    data = _sec_get(SEC_TICKERS).json()
    return [{"ticker": r["ticker"], "cik": int(r["cik_str"]), "title": r.get("title", "")} for r in data.values()]


# ---------------------------------------------------------------- price / size context

def market(ticker: str) -> dict:
    """yfinance: last close, 30-day return, market cap (USD for US listings). Network: tests replace it."""
    from . import marketdata  # run-wide cache: shares history / info downloads with every engine
    from .catalysts.options_flow import return_30d
    closes = [(d, _f(c)) for d, c, _ in marketdata.daily(ticker, marketdata.SESSIONS_3MO) if _f(c)]
    try:
        cap = _f(marketdata.info(ticker).get("marketCap"))
    except Exception:
        cap = None
    return {"close": closes[-1][1] if closes else None,
            "ret30": return_30d(closes, closes[-1][0]) if closes else None, "market_cap": cap}


def context(ticker: str, market_fn: Callable, cache: dict, timeout: float) -> dict:
    """Never raises; cached per run."""
    if ticker not in cache:
        try:
            cache[ticker] = _POOL.submit(market_fn, ticker).result(timeout=timeout) or {}
        except Exception as exc:
            cache[ticker] = {"error": type(exc).__name__}
    return cache[ticker]


def lag_gate(m: dict, c: dict, max_cap: Optional[float] = None) -> Optional[str]:
    """Pure: why this ticker can't be a pre-jump signal (None = it can)."""
    if m.get("error"):
        return f"price data error: {m['error']}"
    if m.get("ret30") is None or not m.get("close"):
        return "no 30-day price history"
    if m["close"] < c["min_price"]:
        return f"price ${m['close']:.2f} < ${c['min_price']:.2f}"
    if m["ret30"] > c["max_return_30d_pct"]:
        return f"already ran {m['ret30']:+.1f}% in 30d (> +{c['max_return_30d_pct']:g}%)"
    if max_cap is not None:
        if m.get("market_cap") is None:
            return "market cap unknown"
        if m["market_cap"] > max_cap:
            return f"market cap ${m['market_cap'] / 1e9:,.1f}B > ${max_cap / 1e9:,.0f}B"
    return None


def size_gate(ticker: str, close: Optional[float], cap: Optional[float]) -> Optional[str]:
    """Pure: why this stock is below Wide-Net's size floor (None = it is not)."""
    uk = (ticker or "").upper().endswith(".L")
    pmin = MIN_PRICE_UK_PENCE if uk else MIN_PRICE_USD
    cmin = MIN_CAP_USD / GBPUSD if uk else MIN_CAP_USD
    floor = f"{pmin:g}p" if uk else f"${pmin:,.2f}"
    cfloor = f"£{cmin / 1e6:,.0f}M" if uk else f"${cmin / 1e6:,.0f}M"
    if not close:
        return f"no price (size floor {floor})"
    if close < pmin:
        return f"price {f'{close:,.2f}p' if uk else f'${close:,.2f}'} < {floor} (size floor)"
    if cap is None:
        return f"market cap unknown (size floor {cfloor})"
    if cap < cmin:
        return f"market cap {'£' if uk else '$'}{cap / 1e6:,.0f}M < {cfloor} (size floor)"
    return None


def trade_mode(ticker: str, typ: str, source: Optional[str], close: Optional[float], cap: Optional[float],
               squeeze_text: Optional[str], confirmed: list[str]) -> tuple[str, str]:
    """Pure: (TRADE | WATCH, why) for one logged Wide-Net row (see the module docstring)."""
    if "SQUEEZE_TENSION" in str(squeeze_text or "").upper():
        return WATCH, "squeeze-tension tag: crowded short, watch only"
    if confirmed:
        return TRADE, f"confluence: {', '.join(confirmed)} within {CONFIRM_DAYS}d"
    if (typ == FILING and source == "edgar_8k" and not (ticker or "").upper().endswith(".L")
            and close and close >= TRADE_8K_PRICE_USD and cap and cap >= TRADE_8K_CAP_USD):
        return TRADE, "verified 8-K guidance raise / commercial contract, market cap >= $500M, price >= $5.00"
    return WATCH, f"solo Wide-Net (confluence-only mode): no second engine within {CONFIRM_DAYS}d"


def confirmations(ticker: str, day: date, data_dir=None, days: int = CONFIRM_DAYS) -> list[str]:
    """The other engines (not Wide-Net, not CONFLUENCE) that alerted `ticker` in the `days` days up
    to and including `day`, from their ledgers as on disk."""
    from . import csvlog, scorecard
    base, out = store._dir(data_dir), []
    for name, fname, col in scorecard.LEDGERS:
        if name in ("WIDENET", "CONFLUENCE"):
            continue
        try:
            rows = csvlog.read(base / fname)[1]
        except OSError:
            continue
        for r in rows:
            if str(r.get("ticker") or "").upper() != (ticker or "").upper():
                continue
            try:
                d2 = date.fromisoformat(str(r.get(col) or "")[:10])
            except ValueError:
                continue
            if 0 <= (day - d2).days <= days:
                out.append(scorecard.ENGINE_NAME.get(name, name))
                break
    return out


# ---------------------------------------------------------------- 1. social velocity

def reddit_posts(subs: list[str], since: datetime, pages: int, fetch_json: Optional[Callable] = None) -> tuple[list[dict], list[str]]:
    """Posts since `since` per subreddit via Arctic Shift: ([{author, text, sub}], failed subs).
    After ARCTIC_BREAK subreddits fail in a row the mirror is treated as down: the remaining ones
    are skipped (listed as failed) and one warning is logged, not one per subreddit."""
    if fetch_json is None:
        from .sources.reddit import _fetch_json as fetch_json  # backoff + polite spacing
    posts, failed = [], []
    streak, last = 0, ""
    for i, sub in enumerate(subs):
        if streak >= ARCTIC_BREAK:
            failed += subs[i:]
            log.warning("[WARN] Arctic Shift down (%s): skipped r/%s", last, ", r/".join(failed))
            break
        before = None
        try:
            for _ in range(pages):
                params = {"subreddit": sub, "after": int(since.timestamp()), "limit": 100, "sort": "desc",
                          "fields": "author,title,selftext,created_utc"}
                if before:
                    params["before"] = before
                batch = fetch_json("Arctic Shift", ARCTIC, params).get("data") or []
                posts += [{"author": "reddit:" + str(p.get("author") or "?"), "sub": sub,
                           "text": f"{p.get('title') or ''} {p.get('selftext') or ''}"} for p in batch
                          if p.get("author") not in (None, "[deleted]", "AutoModerator")]
                if len(batch) < 100:
                    break
                before = int(min(float(p["created_utc"]) for p in batch))
            streak = 0
        except Exception as exc:
            failed.append(sub)
            streak, last = streak + 1, str(exc)[:80]
            log.info("Arctic Shift r/%s failed: %s", sub, last)
    else:
        if failed:
            log.warning("[WARN] Arctic Shift unavailable for r/%s", ", r/".join(failed))
    return posts, failed


def mention_counts(posts: list[dict], resolver: Resolver) -> dict[str, dict]:
    """Pure: ticker -> {"authors": n unique, "subs": [..]} over the posts."""
    authors: dict[str, set] = {}
    subs: dict[str, set] = {}
    for p in posts:
        for t in resolver.find(p["text"]):
            authors.setdefault(t, set()).add(p["author"])
            subs.setdefault(t, set()).add(p["sub"])
    return {t: {"authors": len(a), "subs": sorted(subs[t])} for t, a in authors.items()}


def baseline(history: dict, run_days: list[str], today: date, days: int) -> tuple[Optional[float], int]:
    """Pure: mean daily authors over the run days in the `days` before today (a run day with no
    mention counts as 0), and how many run days that is."""
    window = [d for d in run_days if 0 < (today - date.fromisoformat(d)).days <= days]
    if not window:
        return None, 0
    return sum(int((history or {}).get(d, 0)) for d in window) / len(window), len(window)


def velocity(ticker: str, count: int, history: dict, run_days: list[str], today: date, c: dict) -> dict:
    """Pure: one ticker's 24 h authors vs its baseline -> HIT / NO_SIGNAL / DATA_MISSING (warming up)."""
    base, n = baseline(history, run_days, today, int(c["baseline_days"]))
    out = {"ticker": ticker, "type": SOCIAL, "mentions_24h": count, "baseline": None if base is None else round(base, 2)}
    if n < int(c["min_baseline_days"]):
        return {**out, "status": DATA_MISSING, "reason": f"baseline warming up ({n}/{c['min_baseline_days']} days)"}
    need = (1 + c["spike_pct"] / 100) * max(base, 1.0)
    pct = (count / max(base, 1.0) - 1) * 100
    out.update(spike_pct=round(pct), closeness=min(count / need, count / c["min_mentions"]))
    if count >= need and count >= c["min_mentions"]:
        return {**out, "status": HIT, "reason": f"{count} authors in 24h vs {base:.1f}/day baseline ({pct:+.0f}%)"}
    why = f"{count} authors vs {base:.1f}/day ({pct:+.0f}%; needs +{c['spike_pct']:g}% and {c['min_mentions']}+)"
    return {**out, "status": NO_SIGNAL, "reason": why}


def bluesky_authors(query: str, bsky: Callable) -> Optional[int]:
    posts, why = bsky(query, 1)
    if posts is None:
        return None
    return len({p["author"] for p in posts})


def social_module(st: dict, resolver: Resolver, now: datetime, c: dict, posts_fn: Callable,
                  bsky: Callable) -> tuple[list[dict], list[str]]:
    today = now.date()
    posts, failed = posts_fn(c["subreddits"], now - timedelta(hours=24), int(c["reddit_pages"]))
    errors = [f"Arctic Shift unavailable: r/{', r/'.join(failed)}"] if failed else []   # one entry per outage
    if len(failed) == len(c["subreddits"]):
        return [], errors
    counts = mention_counts(posts, resolver)
    hist = st.setdefault("mentions", {})
    run_days = st.setdefault("social_days", [])
    results = []
    for t, v in sorted(counts.items(), key=lambda x: -x[1]["authors"]):
        r = velocity(t, v["authors"], hist.get(t) or {}, run_days, today, c)
        results.append({**r, "subs": ",".join(v["subs"]), "source": "reddit"})
    # Bluesky: confirmation count for the spiking names only (a search per name, capped)
    for r in [r for r in results if r["status"] == HIT][: int(c["bluesky_max_queries"])]:
        u = resolver.universe.get(r["ticker"])
        q = (u.get("brands") or [u.get("name")])[0] if u else f"${r['ticker']}"
        n = bluesky_authors(q, bsky)
        r["bluesky_24h"] = n
        r["reason"] += f"; Bluesky {n} authors" if n is not None else "; Bluesky unavailable"
    # history: today's latest 24 h count per name (pruned to the baseline window)
    tday = today.isoformat()
    for t, v in counts.items():
        hist.setdefault(t, {})[tday] = v["authors"]
    if tday not in run_days:
        run_days.append(tday)
    keep = {d for d in run_days if (today - date.fromisoformat(d)).days <= int(c["baseline_days"])}
    st["social_days"] = sorted(keep)
    st["mentions"] = {t: {d: n for d, n in h.items() if d in keep} for t, h in hist.items()}
    st["mentions"] = {t: h for t, h in st["mentions"].items() if h}
    return results, errors


# ---------------------------------------------------------------- 2. charts + prediction markets

def parse_apple(feed: dict) -> list[dict]:
    """Pure: legacy iTunes RSS JSON -> [{id, name, developer, rank}]."""
    out = []
    for i, e in enumerate(((feed or {}).get("feed") or {}).get("entry") or [], start=1):
        out.append({"id": str(((e.get("id") or {}).get("attributes") or {}).get("im:id") or (e.get("im:name") or {}).get("label")),
                    "name": (e.get("im:name") or {}).get("label", ""), "developer": (e.get("im:artist") or {}).get("label", ""),
                    "rank": i})
    return out


def rank_jumps(prev: dict, cur: list[dict], min_jump: int, outside: int) -> list[dict]:
    """Pure: entries that climbed >= min_jump places since `prev` ({id: rank}); an entry absent from
    the previous chart counts as ranked `outside` (just below the chart)."""
    out = []
    for e in cur:
        before = int(prev.get(e["id"], outside))
        if before - e["rank"] >= min_jump:
            out.append({**e, "prev_rank": before if e["id"] in prev else None, "jump": before - e["rank"]})
    return out


def chart_history(st: dict, chart: str, today: date, ranks: dict) -> dict:
    """Store today's ranks; return the most recent earlier day's ranks ({} if none)."""
    h = st.setdefault("charts", {}).setdefault(chart, {})
    earlier = sorted(d for d in h if d < today.isoformat())
    prev = h[earlier[-1]] if earlier else {}
    h[today.isoformat()] = ranks
    for d in list(h):
        if (today - date.fromisoformat(d)).days > 3:
            del h[d]
    return prev


def _live(price: Optional[float], c: dict) -> bool:
    """Still a live question: inside the probability band (default 20-85%; a market collapsing toward
    0% or jumping past 85% is usually resolving or a deadline passing, not new information)."""
    lo, hi = c["prob_band"]
    return price is not None and lo <= price <= hi


def prob_shift_polymarket(markets: list[dict], c: dict) -> list[dict]:
    """Pure: markets whose odds ROSE >= min_prob_shift (probability points) in 24 h on real volume and
    still sit inside prob_band. Bullish only: a drop (e.g. a merger market -48 pts) never fires."""
    out = []
    for m in markets or []:
        ch, vol = _f(m.get("oneDayPriceChange")), _f(m.get("volume24hr")) or 0
        last = _f(m.get("lastTradePrice"))
        if ch is None or ch < c["min_prob_shift"] or vol < c["polymarket_min_volume_24h"] or not _live(last, c):
            continue
        out.append({"source": "polymarket", "text": f"{m.get('question') or ''} {m.get('groupItemTitle') or ''}",
                    "question": m.get("question") or "", "shift": ch, "price": _f(m.get("lastTradePrice")),
                    "url": f"https://polymarket.com/market/{m.get('slug')}"})
    return out


def prob_shift_kalshi(events: list[dict], c: dict) -> list[dict]:
    """Pure: as prob_shift_polymarket (bullish jumps only, inside prob_band) for Kalshi markets."""
    out = []
    for e in events or []:
        if e.get("category") not in c["kalshi_categories"]:
            continue
        for m in e.get("markets") or []:
            last, prev = _f(m.get("last_price_dollars")), _f(m.get("previous_price_dollars"))
            vol = _f(m.get("volume_24h_fp")) or 0
            if (last is None or prev is None or round(last - prev, 4) < c["min_prob_shift"]
                    or vol < c["kalshi_min_volume_24h"] or not _live(last, c)):
                continue
            out.append({"source": "kalshi", "text": f"{e.get('title') or ''} {m.get('title') or ''} {m.get('yes_sub_title') or ''}",
                        "question": m.get("title") or e.get("title") or "", "shift": round(last - prev, 4), "price": last,
                        "url": f"https://kalshi.com/markets/{(e.get('series_ticker') or '').lower()}"})
    return out


def fetch_apple(c: dict, get: Callable = _get_json) -> list[dict]:
    return parse_apple(get(APPLE_TOP_GROSSING.format(n=int(c["apple_limit"]))))


def fetch_steam(c: dict, get: Callable = _get_json) -> list[dict]:
    """Most-played chart rows whose weekly rank climbed >= min_rank_jump, with their publishers."""
    ranks = ((get(STEAM_MOST_PLAYED) or {}).get("response") or {}).get("ranks") or []
    out = []
    for r in ranks:
        lw, now_ = r.get("last_week_rank"), r.get("rank")
        if not now_:
            continue
        before = int(lw) if lw else len(ranks) + 1
        if before - int(now_) >= int(c["min_rank_jump"]):
            out.append({"id": str(r["appid"]), "rank": int(now_), "prev_rank": int(lw) if lw else None,
                        "jump": before - int(now_)})
    for g in out[: int(c["steam_max_details"])]:
        try:
            d = (get(STEAM_APP, params={"appids": g["id"], "cc": "us", "l": "english"}) or {}).get(g["id"], {})
            data = d.get("data") or {}
            g.update(name=data.get("name", g["id"]), developer="; ".join((data.get("publishers") or []) + (data.get("developers") or [])))
        except Exception as exc:
            log.warning("[WARN] Steam appdetails %s failed: %s", g["id"], type(exc).__name__)
    return out


def fetch_polymarket(c: dict, get: Callable = _get_json) -> list[dict]:
    return get(POLYMARKET, params={"active": "true", "closed": "false", "limit": int(c["polymarket_limit"]),
                                   "order": "volume24hr", "ascending": "false"}) or []


def fetch_kalshi(c: dict, get: Callable = _get_json) -> list[dict]:
    events, cursor = [], None
    for _ in range(int(c["kalshi_pages"])):
        p = {"status": "open", "limit": 200, "with_nested_markets": "true"}
        if cursor:
            p["cursor"] = cursor
        d = get(KALSHI_EVENTS, params=p) or {}
        events += d.get("events") or []
        cursor = d.get("cursor")
        if not cursor:
            break
    return events


def catalyst_module(st: dict, resolver: Resolver, now: datetime, c: dict, fetchers: dict) -> tuple[list[dict], list[str]]:
    results, errors = [], []

    def run(name, fn):
        try:
            return fn(c)
        except Exception as exc:
            errors.append(f"{name} unavailable ({type(exc).__name__})")
            log.warning("[WARN] Wide-Net %s failed: %s", name, str(exc)[:120])
            return None

    apple = run("Apple top grossing", fetchers["apple"])
    if apple is not None:
        prev = chart_history(st, "apple_top_grossing", now.date(), {e["id"]: e["rank"] for e in apple})
        jumps = rank_jumps(prev, apple, int(c["min_rank_jump"]), int(c["apple_limit"]) + 1) if prev else []
        for j in jumps:
            results.append(_chart_result(j, "apple", resolver))
    steam = run("Steam most played", fetchers["steam"])
    for j in steam or []:
        results.append(_chart_result(j, "steam", resolver))
    for name, key, parse in (("Polymarket", "polymarket", prob_shift_polymarket), ("Kalshi", "kalshi", prob_shift_kalshi)):
        raw = run(name, fetchers[key])
        for m in parse(raw or [], c):
            for t in sorted(resolver.find(m["text"], sec_names=True, proper=True)):
                results.append({"ticker": t, "type": CATALYST, "status": HIT, "source": key, "url": m["url"],
                                "closeness": min(m["shift"] / c["min_prob_shift"], 1.0),
                                "reason": f"{name}: \"{m['question'][:120]}\" moved {m['shift'] * 100:+.0f} pts in 24h"
                                          f" (now {m['price'] * 100:.0f}%)" if m["price"] is not None else
                                          f"{name}: \"{m['question'][:120]}\" moved {m['shift'] * 100:+.0f} pts in 24h"})
    return results, errors


def _chart_result(j: dict, chart: str, resolver: Resolver) -> dict:
    devs = [d.strip() for d in re.split(r";", j.get("developer") or "") if d.strip()]
    t = next((x for x in (resolver.company(d) for d in devs) if x), None)
    where = "App Store top grossing" if chart == "apple" else "Steam most played (weekly)"
    prev = f"#{j['prev_rank']}" if j.get("prev_rank") else "outside the chart"
    reason = f"{where}: {j.get('name') or j['id']} {prev} -> #{j['rank']} (+{j['jump']}), by {j.get('developer') or '?'}"
    url = (f"https://apps.apple.com/us/app/id{j['id']}" if chart == "apple"
           else f"https://store.steampowered.com/app/{j['id']}")
    if not t:
        return {"ticker": None, "type": CATALYST, "status": NO_SIGNAL, "source": chart, "url": url,
                "reason": reason + " (publisher not a listed company)"}
    return {"ticker": t, "type": CATALYST, "status": HIT, "source": chart, "url": url, "reason": reason, "closeness": 1.0}


# ---------------------------------------------------------------- 3. contracts + material 8-Ks

def award_rows(results: list[dict]) -> list[dict]:
    """Pure: USAspending rows -> [{award_id, recipient, parent, amount, agency, date, description}]."""
    out = []
    for r in results or []:
        amt = _f(r.get("Award Amount"))
        if not r.get("Award ID") or amt is None:
            continue
        out.append({"award_id": r["Award ID"], "recipient": r.get("Recipient Name") or "",
                    "parent": r.get("Parent Recipient Name") or "", "amount": amt,
                    "agency": r.get("Awarding Agency") or "", "date": r.get("Base Obligation Date") or r.get("Start Date"),
                    "description": (r.get("Description") or "")[:140],
                    "url": f"https://www.usaspending.gov/award/{r.get('generated_internal_id')}" if r.get("generated_internal_id") else ""})
    return out


def fetch_awards(c: dict, now: datetime, post: Callable = _post_json) -> list[dict]:
    end = now.date()
    rows = []
    for page in range(1, int(c["award_pages"]) + 1):
        d = post(USASPENDING, {
            "filters": {"time_period": [{"start_date": (end - timedelta(days=int(c["award_lookback_days"]))).isoformat(),
                                         "end_date": end.isoformat(), "date_type": "new_awards_only"}],
                        "award_type_codes": ["A", "B", "C", "D"], "award_amounts": [{"lower_bound": c["min_award_usd"]}]},
            "fields": ["Award ID", "Recipient Name", "Parent Recipient Name", "Award Amount", "Awarding Agency",
                       "Start Date", "Base Obligation Date", "Description"],
            "sort": "Award Amount", "order": "desc", "limit": 100, "page": page}) or {}
        rows += award_rows(d.get("results") or [])
        if not (d.get("page_metadata") or {}).get("hasNext"):
            break
    return rows


def fetch_8ks(c: dict, get: Callable = None) -> list[dict]:
    from .catalysts.fast_watch import CURRENT, parse_atom
    get = get or _sec_get
    out = []
    for i in range(int(c["edgar_pages"])):
        out += parse_atom(get(CURRENT.format(form="8-K", start=i * 100)).text)
    return out


AGREEMENT_RE = re.compile(
    r"\b(?:supply|distribution|licen[cs]e|licensing|collaboration|co-?branding|wholesale|retail|reseller|"
    r"manufacturing|customer|channel|offtake|master services)\s+(?:and\s+\w+\s+)?agreement\b"
    r"|\bstrategic (?:partnership|alliance|collaboration)\b", re.I)
DOC_RE = re.compile(r"<DOCUMENT>(.*?)</DOCUMENT>", re.S | re.I)
DOC_TYPE_RE = re.compile(r"<TYPE>\s*([^\s<]+)", re.I)


def filing_body(raw: str) -> str:
    """Pure: the parts of an EDGAR .txt submission that speak for the company: the 8-K itself and its
    EX-99 press releases. Contract exhibits (EX-2 purchase agreements, EX-10 contracts) are left out:
    their legal boilerplate lists every kind of agreement ("joint development agreement, partnership
    agreement, ...") and is not the news. Tags stripped; the whole text if there are no documents."""
    import html
    docs = DOC_RE.findall(raw or "")
    keep = [d for d in docs if (DOC_TYPE_RE.search(d) or [None, ""])[1].upper().startswith(("8-K", "EX-99"))] if docs else [raw or ""]
    text = " ".join(keep)
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text[:3_000_000])
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


GUIDANCE_RE = re.compile(r"\b(?:rais|increas|boost|lift)\w*\s+(?:[\w'-]+\s+){0,4}?(?:guidance|outlook|forecast)\b"
                         r"|\b(?:guidance|outlook|forecast)\s+(?:[\w'-]+\s+){0,3}?(?:raised|increased)\b", re.I)


def classify_filing(text: str, items: list[str]) -> dict:
    """Pure: the Wide-Net reading of an 8-K, stricter than MATERIAL_8K's (which also needs a +5% move
    on 2x volume): Item 1.01 must name a commercial agreement (supply / distribution / licence /
    collaboration ...; not a partnership or operating agreement or financing), and any filing may name
    raised guidance (Item 7.01 needs it). Read it on filing_body(): the 8-K and its press releases."""
    from .catalysts.fast_watch import COMMERCIAL_8K_RE, ROUTINE_8K_RE
    t = re.sub(r"\s+", " ", text or "")
    if len(t) < 200:
        return {"status": DATA_MISSING, "reason": "8-K text unavailable"}
    g = GUIDANCE_RE.search(t)
    if g:
        return {"status": HIT, "catalyst": g.group(0)[:80]}
    if "1.01" in items:
        m = AGREEMENT_RE.search(t)
        if m:
            return {"status": HIT, "catalyst": m.group(0)[:80]}
    loose = COMMERCIAL_8K_RE.search(t)
    if loose:
        return {"status": NO_SIGNAL, "near": True,
                "reason": f"'{loose.group(0)[:40]}' only (needs a 1.01 commercial agreement or raised guidance)"}
    r = ROUTINE_8K_RE.search(t)
    return {"status": NO_SIGNAL, "reason": f"routine 8-K ({r.group(0)[:60]})" if r else "no commercial catalyst named"}


def biotech_microcap(text: str, name: str, market_cap: Optional[float],
                     min_cap: float = MIN_BIOTECH_CAP_USD) -> Optional[str]:
    """Pure: why an 8-K catalyst is clinical-trial roulette (None = it is not): a biotech / pharma
    (by name, or clinical-trial language in the filing) under min_cap market cap, or of unknown cap."""
    m = BIOTECH_NAME_RE.search(name or "") or CLINICAL_RE.search(text or "")
    if not m:
        return None
    if market_cap is None:
        return f"biotech/pharma ('{m.group(0)}') of unknown market cap (needs >= ${min_cap / 1e6:,.0f}M)"
    if market_cap < min_cap:
        return f"biotech/pharma ('{m.group(0)}') micro-cap ${market_cap / 1e6:,.0f}M < ${min_cap / 1e6:,.0f}M"
    return None


def strength(s: dict) -> float:
    """Pure: catalyst strength of a Wide-Net HIT for the daily cap (SOURCE_STRENGTH / TYPE_STRENGTH),
    ties broken by how far past the trigger it is (RVOL multiple, 13G raise, closeness)."""
    base = SOURCE_STRENGTH.get(s.get("source") or "", 4.0) if s.get("type") == FILING else TYPE_STRENGTH.get(s.get("type"), 1.0)
    tie = min(float(s.get("rvol") or 0), 10.0) / 100 if s.get("type") == RVOL else min(float(s.get("closeness") or 0), 1.0) / 100
    return round(base + tie, 4)


def max_alerts_per_day() -> int:
    try:
        return int((config.settings().get("widenet") or {}).get("max_alerts_per_day", DEFAULTS["max_alerts_per_day"]))
    except Exception:
        return int(DEFAULTS["max_alerts_per_day"])


def logged_today(ledger_path, today: date) -> list[str]:
    """Tickers Wide-Net's ledger already holds for `today` (UTC), in order."""
    from . import csvlog
    try:
        rows = csvlog.read(ledger_path)[1]
    except Exception:
        return []
    return list(dict.fromkeys(r.get("ticker") or "" for r in rows if str(r.get("date") or "")[:10] == today.isoformat()))


class DailyCap:
    """Hard Wide-Net quality cap: at most `max_n` ledger rows per UTC day, one per ticker. The batch
    job offers its HITs strongest first (strength), the warm-loop poller as they arrive; both start
    from the tickers the ledger already holds for today. Thread-safe."""

    def __init__(self, logged: list[str], max_n: int):
        import threading
        self.max_n, self.tickers, self._lock = int(max_n), list(dict.fromkeys(logged)), threading.Lock()

    def add(self, tickers: list[str]) -> None:
        with self._lock:
            self.tickers += [t for t in tickers if t not in self.tickers]

    def admit(self, s: dict) -> Optional[str]:
        """None = admitted (and counted); otherwise why it is not logged."""
        t = s.get("ticker") or ""
        with self._lock:
            if t in self.tickers:
                return f"{t} already logged by Wide-Net today (one alert per ticker per day)"
            if len(self.tickers) >= self.max_n:
                return f"daily cap reached ({self.max_n} Wide-Net alerts today)"
            self.tickers.append(t)
            return None


def award_signal(a: dict, ticker: str, revenue: Optional[float], c: dict) -> dict:
    """Pure: an award vs the winner's trailing revenue."""
    base = {"ticker": ticker, "type": FILING, "source": "usaspending", "url": a.get("url", ""), "award_id": a["award_id"]}
    who = a["parent"] or a["recipient"]
    desc = f"${a['amount'] / 1e6:,.1f}M {a['agency']} award to {who} ({a['date']}): {a['description']}"
    if not revenue:
        return {**base, "status": DATA_MISSING, "reason": desc + "; trailing revenue unknown"}
    share = a["amount"] / revenue
    base["closeness"] = min(share / c["min_award_share"], 1.0)
    if share >= c["min_award_share"]:
        return {**base, "status": HIT, "reason": f"{desc} = {share:.0%} of ${revenue / 1e6:,.0f}M trailing revenue"}
    return {**base, "status": NO_SIGNAL, "reason": f"{desc} = {share:.1%} of trailing revenue (< {c['min_award_share']:.0%})"}


def filing_module(st: dict, resolver: Resolver, now: datetime, c: dict, awards_fn: Callable, filings_fn: Callable,
                  text_fn: Callable, revenue_fn: Callable, ctx: Callable) -> tuple[list[dict], list[str]]:
    results, errors = [], []
    seen = st.setdefault("seen", {})
    today = now.date().isoformat()
    try:
        awards = awards_fn(c)
    except Exception as exc:
        awards = []
        errors.append(f"USAspending unavailable ({type(exc).__name__})")
        log.warning("[WARN] USAspending failed: %s", str(exc)[:120])
    picked = []
    for a in awards:
        k = "award:" + a["award_id"]
        if k in seen:
            continue
        t = resolver.company(a["parent"]) if a["parent"] else None
        t = t or resolver.company(a["recipient"])
        if not t:
            continue  # private or unlisted recipient: not a stock signal (not stamped: a later parent match may appear)
        seen[k] = today
        picked.append((a, t))
    prefetch(ctx, sorted({t for _, t in picked}))  # every price lookup at once (cached per run)
    for a, t in picked:
        why = lag_gate(ctx(t), c, c["max_market_cap_usd"])
        if why:
            results.append({"ticker": t, "type": FILING, "source": "usaspending", "status": NO_SIGNAL,
                            "reason": f"${a['amount'] / 1e6:,.1f}M award to {a['recipient']}; {why}"})
            continue
        results.append(award_signal(a, t, revenue_fn(t), c))
    try:
        filings = filings_fn(c)
    except Exception as exc:
        filings = []
        errors.append(f"EDGAR 8-K feed unavailable ({type(exc).__name__})")
        log.warning("[WARN] EDGAR current 8-K feed failed: %s", str(exc)[:120])
    cands = []
    for f in filings:
        k = "8k:" + f["accession"]
        items = sorted(set(f.get("items") or []) & {"1.01", "7.01"})
        t = resolver.cik_ticker.get(int(f["cik"]))
        if k in seen or f.get("role") != "Filer" or not items or not t:
            continue
        seen[k] = today
        if t in resolver.universe:
            continue  # MATERIAL_8K owns the universe's 8-Ks (one filing, one vote)
        cands.append((f, k, items, t))
    prefetch(ctx, sorted({t for *_, t in cands}))
    to_read = []
    for f, k, items, t in cands:
        url = f.get("link") or ""
        why = lag_gate(ctx(t), c, c["max_market_cap_usd"])
        if why:
            results.append({"ticker": t, "type": FILING, "source": "edgar_8k", "url": url, "status": NO_SIGNAL,
                            "reason": f"8-K Item {'/'.join(items)} ({f['name']}); {why}"})
            continue
        if len(to_read) >= int(c["max_8k_texts"]):
            del seen[k]  # retried next run
            continue
        to_read.append((f, k, items, t))
    # the 8-K texts in parallel: each request still waits its turn at the shared SEC limiter (<= 8/s)
    bodies = prefetch(lambda x: text_fn(x[0]["cik"], x[0]["accession"]), to_read)
    for (f, k, items, t), body in zip(to_read, bodies):
        url = f.get("link") or ""
        v = classify_filing(body, items)
        r = {"ticker": t, "type": FILING, "source": "edgar_8k", "url": url, "status": v["status"],
             "accession": f["accession"]}
        bio = biotech_microcap(body, f["name"], (ctx(t) or {}).get("market_cap")) if v["status"] == HIT else None
        if bio:
            r.update(status=NO_SIGNAL, reason=f"8-K Item {'/'.join(items)} ({f['name']}): {v['catalyst']}, but {bio}",
                     closeness=0.5)
        elif v["status"] == HIT:
            r["reason"] = f"8-K Item {'/'.join(items)} filed {f.get('filed')} by {f['name']}: {v['catalyst']}"
        else:
            r["reason"] = f"8-K Item {'/'.join(items)} ({f['name']}): {v['reason']}"
            r["closeness"] = 0.5 if v.get("near") else 0
            if v["status"] == DATA_MISSING:
                del seen[k]
        results.append(r)
    for k in [k for k, d in seen.items() if (now.date() - date.fromisoformat(d)).days > 30]:
        del seen[k]
    return results, errors


# ---------------------------------------------------------------- run

def in_poller_window(now: datetime) -> bool:
    """Weekdays 14:00-22:30 UTC: the watch-insiders loop's market-wide EDGAR pass (filing_poller) owns
    the 8-K / 13D / 13G feeds then, every 120 s; this 2-hourly job skips them (one filing, one alert)."""
    u = now.astimezone(timezone.utc)
    return u.weekday() < 5 and (14, 0) <= (u.hour, u.minute) < (22, 30)


def ownership_module(st: dict, resolver: "Resolver", now: datetime, c: dict, get: Optional[Callable] = None,
                     liq_fn: Optional[Callable] = None, parse_feed: Optional[Callable] = None) -> tuple[list[dict], list[str]]:
    """SCHEDULE 13D / 13G (filing_poller's parser and gates) for the hours the poller is not running."""
    from . import filing_poller as fp
    from .catalysts.fast_watch import CURRENT, parse_atom
    get, parse_feed = get or _sec_get, parse_feed or parse_atom
    entries, errors = [], []
    for kind in ("13D", "13G"):
        try:
            entries += [(kind, e) for e in parse_feed(get(CURRENT.format(form=fp.FEEDS[kind].replace(" ", "+"), start=0)).text)]
        except Exception as exc:
            errors.append(f"EDGAR {fp.FEEDS[kind]} feed unavailable ({type(exc).__name__})")
    seen = st.setdefault("seen", {})
    cands = fp.candidates(entries, seen, resolver.cik_ticker, resolver.universe)[: int(c.get("max_ownership_docs", 30))]
    res = prefetch(lambda x: fp.evaluate(x[0], x[1], x[2], get, liq_fn or fp._liquidity), cands)
    for (kind, e, _), r in zip(cands, res):
        if r["status"] != DATA_MISSING:
            seen[f"{kind.lower()}:{e['accession']}"] = now.date().isoformat()
    return res, errors


def rvol_module(st: dict, now: datetime, c: dict) -> tuple[list[dict], list[str]]:
    from . import rvol
    return rvol.module(st, now, c, prefetch=prefetch)


def default_extra_modules(st: dict, resolver: "Resolver", now: datetime, c: dict) -> dict:
    """The two Task-E modules. Tests replace this function (conftest), so no test reaches the network."""
    mods = {"rvol": lambda: rvol_module(st, now, c)}
    if not in_poller_window(now):
        mods["ownership"] = lambda: ownership_module(st, resolver, now, c)
    return mods


def alert_text(s: dict) -> tuple[str, str]:
    m = s.get("market") or {}
    lines = [s["reason"]]
    if s.get("url"):
        lines.append(s["url"])
    cap = f", market cap ${m['market_cap'] / 1e9:,.2f}B" if m.get("market_cap") else ""
    if m.get("ret30") is not None and m.get("close"):
        last = f"{m['close']:,.2f}p" if s["ticker"].upper().endswith(".L") else f"${m['close']:,.2f}"
        lines.append(f"30-day return {m['ret30']:+.1f}% (not yet priced in), last {last}{cap}")
    lines.append(timing.line(s.get("pre_earnings")))
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    return f"{timing.prefix(s['type'])} {s['ticker']}{squeeze.suffix(s.get('squeeze'))}", "\n".join(l for l in lines if l)


def _row(s: dict, ok: bool, today: date, run_utc: str, data_dir=None) -> dict:
    m, sq = s.get("market") or {}, s.get("squeeze") or {}
    pe = s.get("pre_earnings") or {}
    try:
        confirmed = confirmations(s["ticker"], today, data_dir)
    except Exception as exc:  # unreadable ledgers: no confirmation (fails to WATCH, never to TRADE)
        log.warning("[WARN] Wide-Net confluence lookup failed for %s: %s", s["ticker"], type(exc).__name__)
        confirmed = []
    mode, why = trade_mode(s["ticker"], s["type"], s.get("source"), m.get("close"), m.get("market_cap"),
                           squeeze.ledger_value(s.get("squeeze")), confirmed)
    return {"date": today.isoformat(), "run_utc": run_utc, "alert_utc": run_utc, "ticker": s["ticker"],
            "type": s["type"], "engine": WIDENET, "signal_detail": s["reason"][:300], "source": s.get("source"),
            "url": s.get("url"), "entry_price": m.get("close"), "move_30d_pct": m.get("ret30"),
            "market_cap_usd": round(m["market_cap"]) if m.get("market_cap") else None,
            "short_float": sq.get("short_pct"), "days_to_cover": sq.get("short_ratio"),
            "squeeze": squeeze.ledger_value(s.get("squeeze")), "days_to_earnings": pe.get("days_to_earnings"),
            "timing": pe.get("timing"), "alerted": ok, "trade_mode": mode, "mode_reason": why}


def _bsky(query: str, days: int):
    from .commerce import social
    return social.bluesky(query, days)


def _revenue(ticker: str, today: date) -> Optional[float]:
    from .commerce import sec_revenue
    r = sec_revenue.trailing_revenue({"ticker": ticker}, today)
    return r["value"] if r.get("value") and (r.get("currency") or "USD") == "USD" else None


def _text(cik, accession: str) -> str:
    """The 8-K body + EX-99 press releases of one submission; '' on any failure. Never raises."""
    try:
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}.txt"
        return filing_body(_sec_get(url).text or "")
    except Exception as exc:
        log.info("8-K text fetch failed for %s: %s", accession, type(exc).__name__)
        return ""


def scan(dry_run: bool = False, now: Optional[datetime] = None, cfg: Optional[dict] = None, data_dir=None,
         companies: Optional[list[dict]] = None, sec_rows: Optional[list[dict]] = None,
         posts_fn: Optional[Callable] = None, bsky: Callable = _bsky, fetchers: Optional[dict] = None,
         awards_fn: Optional[Callable] = None, filings_fn: Optional[Callable] = None, text_fn: Callable = _text,
         revenue_fn: Optional[Callable] = None, market_fn: Callable = market, send: Callable = _default_send,
         squeeze_fn: Callable = squeeze.check, earnings_fn: Optional[Callable] = None,
         extra_modules: Optional[dict] = None) -> dict:
    t0 = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    c = {**DEFAULTS, **(cfg if cfg is not None else (config.settings().get("widenet") or {}))}
    sp, lp = store._dir(data_dir) / STATE_FILE, store._dir(data_dir) / LEDGER_FILE
    st = store.load(sp)
    store.prune(st, today, DEDUP_DAYS)
    errors: list[str] = []
    try:
        rows = sec_rows if sec_rows is not None else sec_companies()
    except Exception as exc:
        rows = []
        errors.append(f"SEC company list unavailable ({type(exc).__name__}): cashtags and company names limited to the universe")
        log.warning("[WARN] SEC company_tickers.json failed: %s", str(exc)[:120])
    resolver = Resolver(companies if companies is not None else config.universe(), rows)
    cache: dict = {}
    ctx = lambda t: context(t, market_fn, cache, float(c["timeout"]))
    fetchers = {"apple": fetch_apple, "steam": fetch_steam, "polymarket": fetch_polymarket, "kalshi": fetch_kalshi,
                **(fetchers or {})}
    modules = {}
    jobs = [("social", lambda: social_module(st, resolver, now, c, posts_fn or reddit_posts, bsky)),
            ("catalyst", lambda: catalyst_module(st, resolver, now, c, fetchers)),
            ("filing", lambda: filing_module(st, resolver, now, c, awards_fn or (lambda c_: fetch_awards(c_, now)),
                                             filings_fn or fetch_8ks, text_fn,
                                             revenue_fn or (lambda t: _revenue(t, today)), ctx))]
    if filings_fn is None and in_poller_window(now):
        filings_fn = lambda c_: []  # noqa: E731  the warm-loop poller reads the 8-K feed every 120 s now
    if extra_modules is None:
        extra_modules = default_extra_modules(st, resolver, now, c)
    jobs += [(name, fn) for name, fn in extra_modules.items()]

    def run_module(job):
        name, fn = job
        try:
            return fn()
        except Exception as exc:  # one module failing never stops the others
            log.error("[ERROR] Wide-Net %s module failed: %s", name, exc)
            return [], [f"{name} module failed ({type(exc).__name__})"]

    # the modules run concurrently (each writes its own keys of the state); results keep module order
    outs = prefetch(run_module, jobs)
    for (name, _), (res, errs) in zip(jobs, outs):
        modules[name] = {"candidates": len(res), "hits": sum(1 for r in res if r["status"] == HIT), "errors": errs}
        errors += errs
        for r in res:
            r["module"] = name
        modules[name]["results"] = res
    results = [r for m in modules.values() for r in m.pop("results")]
    prefetch(ctx, sorted({r["ticker"] for r in results if r["status"] == HIT and r.get("ticker")}))
    # every HIT must still be un-run (social and catalyst; filing checked its own cap + lag already)
    for r in results:
        if r["status"] != HIT or not r.get("ticker") or r.get("module") in ("ownership", "rvol"):
            continue  # those two gate liquidity / the 30-day run themselves (before today's move)
        m = ctx(r["ticker"])
        r["market"] = m
        why = lag_gate(m, c)
        if why:
            r.update(status=NO_SIGNAL, reason=f"{r['reason']}; {why}", closeness=min(r.get("closeness") or 0, 0.7))
    for r in results:  # the size floor, every module: >= $5.00 and >= $300M (the module's own price first)
        if r["status"] != HIT or not r.get("ticker"):
            continue
        own, cx = r.get("market") or {}, ctx(r["ticker"])
        r["market"] = {**{k: v for k, v in cx.items() if k != "error"}, **{k: v for k, v in own.items() if v is not None}}
        why = size_gate(r["ticker"], r["market"].get("close"), r["market"].get("market_cap"))
        if why:
            r.update(status=NO_SIGNAL, reason=f"{r['reason']}; {why}", closeness=min(r.get("closeness") or 0, 0.7))
    hits, seen_keys = [], set()
    for r in results:  # one alert per TYPE:ticker per run (the strongest source first)
        if r["status"] == HIT and store.key(r) not in seen_keys:
            seen_keys.add(store.key(r))
            hits.append(r)
    def enrich(s: dict) -> None:
        s["squeeze"] = squeeze_fn(s["ticker"])
        try:
            days = (earnings_fn or timing.next_earnings_days)(s["ticker"], now)
        except Exception:
            days = None
        s["pre_earnings"] = timing.pre_earnings(days)

    # hard daily cap: the strongest new HITs first, <= max_alerts_per_day ledger rows per UTC day,
    # one per ticker (already-alerted ones are alert_new's duplicates: they write nothing, cost nothing)
    cap = DailyCap(logged_today(lp, today), int(c["max_alerts_per_day"]))
    fresh = [s for s in hits if not store.recently_alerted(st, store.key(s), today, DEDUP_DAYS)]
    capped = []
    for s in sorted(fresh, key=lambda s: -strength(s)):
        why = cap.admit(s)
        if why:
            s["capped"] = why
            capped.append(f"{store.key(s)}: {why}")
    hits = [s for s in hits if not s.get("capped")]
    # alert_new reports already-alerted ones as duplicates; don't spend their lookups
    prefetch(enrich, [s for s in hits if not store.recently_alerted(st, store.key(s), today, DEDUP_DAYS)])
    run_utc = now.isoformat(timespec="minutes")
    out = store.alert_new(hits, st, today, DEDUP_DAYS, dry_run, send, alert_text,
                          lambda s, ok: _row(s, ok, today, run_utc, data_dir), log)
    summary = {"run_utc": run_utc, "dry_run": dry_run, "tickers": len({r["ticker"] for r in results if r.get("ticker")}),
               "data_missing": sum(1 for r in results if r["status"] == DATA_MISSING),
               "hits": [store.key(s) for s in hits], "capped": capped, "errors": errors,
               "modules": modules, "runtime_sec": round(time.monotonic() - t0),
               **{k: v for k, v in out.items() if k != "rows"}}
    if not dry_run:
        st["last_run"] = summary
        store.append_ledger(out["rows"], lp, LEDGER_FIELDS)
        store.save(st, sp)
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Wide-Net {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''} ({s['runtime_sec']}s)"]
    for name, m in s["modules"].items():
        lines.append(f"  {name:8} candidates {m['candidates']:>4} | hits {m['hits']}"
                     + (f" | {'; '.join(m['errors'])}" if m["errors"] else ""))
    lines.append(f"  tickers {s['tickers']} | DATA_MISSING {s['data_missing']} | hits {s['hits'] or 'none'}")
    lines.append(f"  new {s['new'] or 'none'} | suppressed (14d) {s['duplicates_suppressed'] or 'none'} | "
                 f"pushes sent {s['pushes_sent']}")
    if s.get("capped"):
        lines.append(f"  daily cap: not logged {'; '.join(s['capped'])}"[:600])
    near = sorted((r for r in out["results"] if r["status"] != HIT and r.get("ticker") and r.get("closeness")),
                  key=lambda r: -r["closeness"])[:8]
    for r in near:
        lines.append(f"  near {r['ticker']:6} {r['type']:16} {r['closeness']:.0%} {r['reason'][:150]}")
    return "\n".join(lines)
