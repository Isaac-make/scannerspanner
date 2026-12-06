"""Tag-first anomaly ranker: every tag in config/tags.yaml gets a 0-100 score.

Components (weights in settings.yaml `rank.weights`, default 40/25/20/15):
  search     Google Trends, last `recent_weeks` COMPLETE weeks vs the same weeks in each of
             the previous `seasonal_years` years (5-year weekly pull). Seasonal, so a normal
             Christmas or summer bump is not an anomaly. Best of the US / UK.
  social     Reddit mentions + velocity, YouTube uploads + velocity (best of the two).
  retail     Retail friction: sell-out / restock chatter naming retailers, and sold-out/back-ordered
             retailer pages when a tag lists retailer_urls.
  consensus  Consensus lag: how little finance press / analyst coverage links the tag to its
             ticker. It only counts in proportion to the demand evidence (search or social),
             so silence about a dead tag earns nothing.

Every source reports one status:
  SIGNAL        data came back and shows an anomaly
  WEAK          data came back and shows little or nothing   (weak demand)
  DATA_MISSING  no data: not configured, request failed, or rate-limited   (NOT weak demand)
  NOT_CHECKED   skipped for the time budget
A missing component adds 0 points but is listed, and `coverage` says how many of the 100
possible points had data, so a 35/100 with 40% coverage reads differently from 35/100 with 100%.

Two stages keep the run well under the time budget:
  1. search for every tag (rotating start point, Trends circuit breaker on repeated 429s)
  2. social / retail / consensus for the most promising tags until the soft deadline
     (search SIGNAL first, then tags whose search data is missing, then the rest)
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
from statistics import mean
from typing import Any, Optional

from . import tags as tagmod
from .config import DATA_DIR, settings, universe
from .context import Context, short_company
from .sources import fundcache, news, retail, serpapi, trends, youtube
from .sources.ratelimit import RateLimited

log = logging.getLogger(__name__)

SIGNAL = "SIGNAL"
WEAK = "WEAK"
DATA_MISSING = "DATA_MISSING"
NOT_CHECKED = "NOT_CHECKED"
STATUSES = (SIGNAL, WEAK, DATA_MISSING, NOT_CHECKED)
SOURCES = ("google_trends", "reddit", "youtube", "retail", "finance_press")
COMPONENT_SOURCES = {"search": ("google_trends",), "social": ("reddit", "youtube"),
                     "retail": ("retail",), "consensus": ("finance_press",)}
LATE = "LATE"
NO_PRICE = "NO_PRICE_DATA"
STATE = DATA_DIR / "cache" / "rank_state.json"
SIGNAL_AT = 0.5  # a source sub-score >= this is a SIGNAL
PULL_DAYS = 5 * 365 - 7  # 5-year weekly Trends pull


def _cfg() -> dict:
    return settings()["rank"]


# ---------------------------------------------------------------------------
# Pure maths (unit-tested)
# ---------------------------------------------------------------------------
def drop_incomplete_weeks(series: list[tuple[date, float]], today: date) -> list[tuple[date, float]]:
    """Weekly Trends points are dated by the week's first day. A week is complete only once
    all 7 days are before `today`; the current week reads low and would fake a collapse."""
    return sorted((d, v) for d, v in series if d + timedelta(days=6) < today)


def seasonal_comparison(series: list[tuple[date, float]], today: date, recent_weeks: int = 4,
                        years: int = 4) -> dict:
    """Last `recent_weeks` complete weeks vs the same calendar weeks in each prior year.

    Prior-year windows are shifted by whole weeks (364 days), so each holds the same number
    of weekly points. Each year is averaged first, then the years are averaged, so every
    year counts equally. baseline is floored at 0.5 (Trends reports integers, 0 = <1).
    """
    pts = drop_incomplete_weeks(series, today)
    if len(pts) < recent_weeks + 52:
        return {"ok": False, "reason": f"only {len(pts)} complete weeks (need {recent_weeks + 52})"}
    recent = pts[-recent_weeks:]
    start, end = recent[0][0], recent[-1][0]
    per_year = []
    for y in range(1, years + 1):
        lo, hi = start - timedelta(days=364 * y), end - timedelta(days=364 * y)
        vals = [v for d, v in pts if lo <= d <= hi]
        if len(vals) >= max(1, recent_weeks // 2):
            per_year.append(round(mean(vals), 2))
    if not per_year:
        return {"ok": False, "reason": "no prior-year weeks to compare with"}
    recent_avg = mean(v for _, v in recent)
    baseline = max(mean(per_year), 0.5)
    last_year = max(per_year[0], 0.5)
    return {"ok": True, "recent_avg": round(recent_avg, 2), "seasonal_baseline": round(baseline, 2),
            "ratio": round(recent_avg / baseline, 2), "yoy_ratio": round(recent_avg / last_year, 2),
            "years_used": len(per_year), "per_year": per_year,
            "weeks": [start.isoformat(), end.isoformat()]}


def ratio_score(ratio: float, full_at: float = 8.0) -> float:
    """0 at 1x (no change), 1.0 at `full_at`x or more, log-scaled in between."""
    if ratio is None or ratio <= 1:
        return 0.0
    return round(min(1.0, math.log(ratio) / math.log(full_at)), 3)


def count_velocity_score(count: int, enough: int, velocity: Any) -> float:
    """Half volume (count vs 2x the minimum), half acceleration (velocity 1x -> 0, 3x -> 1).
    An unknown velocity ("n/a ...") scores volume only."""
    vol = min(1.0, count / max(2 * enough, 1))
    if isinstance(velocity, (int, float)):
        acc = min(1.0, max(0.0, (velocity - 1.0) / 2.0))
        return round(0.5 * vol + 0.5 * acc, 3)
    if velocity == "new":
        return round(0.5 * vol + 0.5, 3)
    return round(vol, 3)


def source(status: str, score: Optional[float] = None, reason: Optional[str] = None, **detail) -> dict:
    return {"status": status, "score": score, "reason": reason, **detail}


def graded(score: float, **detail) -> dict:
    return source(SIGNAL if score >= SIGNAL_AT else WEAK, score, **detail)


def missing(reason: str, **detail) -> dict:
    return source(DATA_MISSING, None, reason, **detail)


def search_source(geo_results: dict[str, dict]) -> dict:
    """Best region wins. Missing only when NO region returned data."""
    have = {g: r for g, r in geo_results.items() if r.get("ok")}
    if not have:
        reasons = sorted({r.get("reason", "no data") for r in geo_results.values()})
        status = NOT_CHECKED if all(r.get("status") == NOT_CHECKED for r in geo_results.values()) else DATA_MISSING
        return source(status, None, "; ".join(reasons), geos=geo_results)
    best_geo = max(have, key=lambda g: have[g]["ratio"])
    return graded(ratio_score(have[best_geo]["ratio"]), best_geo=best_geo, geos=geo_results)


def component(name: str, sources: dict[str, dict]) -> dict:
    srcs = [sources[s] for s in COMPONENT_SOURCES[name] if s in sources]
    scored = [s["score"] for s in srcs if s.get("score") is not None]
    if not scored:
        st = NOT_CHECKED if srcs and all(s["status"] == NOT_CHECKED for s in srcs) else DATA_MISSING
        return {"status": st, "score": None}
    sc = max(scored)
    return {"status": SIGNAL if sc >= SIGNAL_AT else WEAK, "score": sc}


def combine(sources: dict[str, dict], weights: dict[str, float]) -> dict:
    """0-100 score + coverage. Consensus lag is scaled by the demand evidence."""
    comps = {name: component(name, sources) for name in COMPONENT_SOURCES}
    demand = max([c["score"] for n, c in comps.items() if n in ("search", "social") and c["score"] is not None],
                 default=0.0)
    points, covered = 0.0, 0.0
    for name, c in comps.items():
        if c["score"] is None:
            c["points"] = 0.0
            continue
        sc = c["score"] * demand if name == "consensus" else c["score"]
        c["points"] = round(weights[name] * sc, 1)
        points += c["points"]
        covered += weights[name]
    total = sum(weights.values()) or 1.0
    return {"score": round(100 * points / total, 1), "coverage": round(covered / total, 2), "components": comps}


def consensus_source(fm: Optional[dict]) -> dict:
    """Silence = 1.0. Any analyst note = 0. Mainstream stories: 0 -> 1, 1 -> .66, 2 -> .33, 3+ -> 0."""
    if fm is None:
        return missing("finance news search failed")
    stories, notes = fm["mainstream_stories"], len(fm["analyst_notes"])
    lag = 0.0 if notes else max(0.0, 1 - stories / 3)
    return graded(round(lag, 3), mainstream_stories=stories, analyst_notes=notes)


def tally(results: list[dict]) -> dict[str, dict[str, int]]:
    """Per-source status counts for the run state: {source: {SIGNAL: n, WEAK: n, ...}}."""
    out = {s: {st: 0 for st in STATUSES} for s in SOURCES}
    reasons: dict[str, dict[str, int]] = {s: {} for s in SOURCES}
    for r in results:
        for s in SOURCES:
            src = r["sources"].get(s) or {"status": NOT_CHECKED}
            out[s][src["status"]] += 1
            if src["status"] == DATA_MISSING:
                why = (src.get("reason") or "unknown").split(";")[0][:60]
                reasons[s][why] = reasons[s].get(why, 0) + 1
    return {s: {**out[s], "missing_reasons": reasons[s]} for s in SOURCES}


def pct_move(closes: list[tuple[date, float]], today: date, days: int = 30) -> Optional[float]:
    """% change from the last close on/before today-`days` to the last close on/before today."""
    pts = sorted((d, v) for d, v in closes if d <= today and v and v > 0)
    if not pts:
        return None
    then = [v for d, v in pts if d <= today - timedelta(days=days)]
    if not then:
        return None
    return round((pts[-1][1] / then[-1] - 1) * 100, 1)


def late_flag(move_pct: Optional[float], threshold: float) -> bool:
    return move_pct is not None and move_pct > threshold


def rank(results: list[dict], top_n: int) -> list[dict]:
    """Highest score first; ties go to better coverage, then name (stable output)."""
    ordered = sorted(results, key=lambda r: (-r["score"], -r["coverage"], r["tag"].lower()))
    return [{**r, "rank": i + 1} for i, r in enumerate(ordered[:top_n])]


def stage2_order(results: list[dict]) -> list[dict]:
    """Search SIGNAL first (strongest first), then missing search data (unknown is not weak),
    then WEAK by score."""
    def key(r):
        s = r["sources"]["google_trends"]
        tier = {SIGNAL: 0, DATA_MISSING: 1, NOT_CHECKED: 1, WEAK: 2}[s["status"]]
        return tier, -(s.get("score") or 0)
    return sorted(results, key=key)


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------
class Breaker:
    """Stop calling a source for the rest of the run after `limit` rate-limit failures."""

    def __init__(self, limit: int):
        self.limit, self.hits = limit, 0

    @property
    def open(self) -> bool:
        return self.hits >= self.limit

    def trip(self) -> None:
        self.hits += 1


def search_for(tag: str, ctx: Context, breaker: Breaker) -> dict:
    cfg = _cfg()
    geos = {}
    for geo in settings()["velocity"]["geos"]:
        if breaker.open:
            geos[geo] = {"ok": False, "status": DATA_MISSING, "reason": "rate_limited (circuit open)"}
            continue
        try:
            # just under 5 years: Google switches to monthly points above 5 years
            series = trends.interest_series(tag, geo, end=ctx.day, days=PULL_DAYS)
        except RateLimited:
            breaker.trip()
            geos[geo] = {"ok": False, "status": DATA_MISSING, "reason": "rate_limited"}
            continue
        if series is None:
            geos[geo] = {"ok": False, "status": DATA_MISSING, "reason": "request_failed"}
            continue
        if not any(v for _, v in series):
            # Google answered but the tag has too little volume to register: weak, not missing.
            geos[geo] = {"ok": True, "ratio": 0.0, "note": "no measurable search volume"}
            continue
        m = seasonal_comparison(series, ctx.day, cfg["recent_weeks"], cfg["seasonal_prior_years"])
        if not m["ok"]:
            geos[geo] = {"ok": False, "status": DATA_MISSING, "reason": f"insufficient_history: {m['reason']}"}
            continue
        geos[geo] = m
    return search_source(geos)


def reddit_for(tag: str, ctx: Context) -> dict:
    from .gates import reddit_verdict
    try:
        posts = ctx.reddit_posts(tag)
    except RateLimited:
        return missing("rate_limited")
    if posts is None:
        return missing("no_backend_covered_window")
    rc = ctx.cfg["reddit"]
    v = reddit_verdict(posts, rc, ctx.end_dt, ctx.cfg["discovery"]["uk_subreddits"])
    return graded(count_velocity_score(v["mentions_30d"], rc["min_mentions"], v["velocity_ratio"]),
                  mentions_30d=v["mentions_30d"], subreddits=v["subreddits"],
                  velocity_ratio=v["velocity_ratio"], via=v["via"], top=v["top"])


def youtube_for(tag: str, ctx: Context) -> dict:
    from .config import env
    if not env("YOUTUBE_API_KEY"):
        return missing("not_configured (YOUTUBE_API_KEY)")
    v = youtube.video_counts(tag, ctx.cfg["lookback"]["window_days"], end=ctx.end_dt)
    if v is None:
        return missing("request_failed")
    return graded(count_velocity_score(v["window_count"], ctx.cfg["youtube"]["min_videos_window"],
                                       v["_ratio_value"] if v["_ratio_value"] != float("inf") else "new"),
                  videos_30d=v["window_count"], velocity_ratio=v["velocity_ratio"])


def retail_for(entry: dict, ctx: Context) -> dict:
    tag = entry["tag"]
    reports = ctx.stockout_reports(tag)
    pages = [retail.availability(u) for u in (entry.get("retailer_urls") or [])]
    seen_pages = [p for p in pages if p.get("status") in ("in_stock", "scarce")]
    if reports is None and not seen_pages:
        return missing("rate_limited" if "reddit" in ctx.rate_limited else "request_failed")
    need = ctx.cfg["scarcity"]["min_stockout_reports"]
    chatter = min(1.0, len(reports or []) / max(2 * need, 1))
    if seen_pages:
        oos = sum(p["status"] == "scarce" for p in seen_pages) / len(seen_pages)
        sc = 0.7 * chatter + 0.3 * oos
    else:
        sc = chatter
    return graded(round(sc, 3), stockout_reports=len(reports or []),
                  retailers_named=sorted({r for x in (reports or []) for r in x["retailers"]}),
                  pages_scarce=sum(p.get("status") == "scarce" for p in pages), pages_checked=len(pages),
                  examples=[x["url"] for x in (reports or [])[:3]])


def company_name(ticker: str) -> str:
    co = next((c for c in universe() if c.get("ticker", "").upper() == ticker.upper()), None)
    return short_company(co.get("name")) if co else ""


def consensus_for(entry: dict, ctx: Context) -> dict:
    from .gates import financial_mentions
    prim = tagmod.primary_ticker(entry)
    fm = financial_mentions(entry["tag"], prim["ticker"], company_name(prim["ticker"]), ctx)
    return consensus_source(fm)


def price_moves(tickers: list[str], today: date, days: int = 30) -> dict[str, Optional[float]]:
    """30-day % moves for many tickers in one yfinance download."""
    out: dict[str, Optional[float]] = {t: None for t in tickers}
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
                close = df[t]["Close"].dropna()
            except KeyError:
                close = df["Close"].dropna()
            out[t] = pct_move([(ts.date(), float(v)) for ts, v in close.items()], today, days)
        except Exception:
            continue
    return out


def pct_move_for(ticker: str, today: date, days: int = 30) -> Optional[float]:
    return price_moves([ticker], today, days).get(ticker)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    except Exception:
        return {}


def resume_offset(state: dict, entries: list[dict]) -> int:
    """Pure: where today's search pass starts. The saved next tag NAME wins (it survives edits to
    tags.yaml); the numeric offset is the fallback for older state files or a removed tag."""
    n = max(len(entries), 1)
    name = (state.get("next_tag") or "").lower()
    if name:
        for i, e in enumerate(entries):
            if e["tag"].lower() == name:
                return i
    return int(state.get("offset", 0)) % n


def next_state(entries: list[dict], offset: int, reached: int) -> dict:
    """Pure: cursor to save after a run that searched `reached` tags starting at `offset`."""
    n = max(len(entries), 1)
    nxt = (offset + reached) % n
    return {"offset": nxt, "next_tag": entries[nxt]["tag"] if entries else None,
            "last_run_started_at": entries[offset]["tag"] if entries else None, "last_run_searched": reached}


def run(soft_deadline: float, hard_deadline: float, entries: Optional[list[dict]] = None,
        ctx: Optional[Context] = None) -> dict:
    cfg = _cfg()
    ctx = ctx or Context()
    entries = tagmod.load() if entries is None else entries
    entries = entries[: cfg["max_tags_per_run"]]
    state = _load_state()
    offset = resume_offset(state, entries)
    order = entries[offset:] + entries[:offset]  # yesterday's unfinished tags go first
    breaker = Breaker(cfg["trends_breaker_after"])
    weights = cfg["weights"]
    stage1_deadline = min(soft_deadline, time.time() + cfg["stage1_budget_minutes"] * 60)

    results = []
    reached = 0
    for e in order:
        not_checked = source(NOT_CHECKED, None, "time_budget")
        r = {"tag": e["tag"], "type": e["type"], "tickers": e["tickers"], "entry": e,
             "sources": {s: dict(not_checked) for s in SOURCES}}
        if time.time() < stage1_deadline:
            r["sources"]["google_trends"] = search_for(e["tag"], ctx, breaker)
            reached += 1
        results.append(r)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({**next_state(entries, offset, reached),
                                 "updated": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")

    for r in stage2_order(results):
        if time.time() >= soft_deadline:
            break
        e = r["entry"]
        # SerpApi credits only for tags already showing a search anomaly (and still capped per run).
        serpapi.set_priority(r["sources"]["google_trends"]["status"] == SIGNAL)
        try:
            r["sources"]["reddit"] = reddit_for(e["tag"], ctx)
            r["sources"]["youtube"] = youtube_for(e["tag"], ctx)
            r["sources"]["retail"] = retail_for(e, ctx)
            r["sources"]["finance_press"] = consensus_for(e, ctx)
        except Exception as exc:
            log.exception("stage 2 failed for %s", e["tag"])
            for s in ("reddit", "youtube", "retail", "finance_press"):
                if r["sources"][s]["status"] == NOT_CHECKED:
                    r["sources"][s] = missing(f"error: {str(exc)[:60]}")
        finally:
            serpapi.set_priority(False)

    for r in results:
        r.update(combine(r["sources"], weights))
        r.pop("entry", None)

    top = rank(results, cfg["top_n"])
    _finish(top, ctx, hard_deadline)
    return {"ranked": top, "scored": [_compact(r) for r in results], "source_status": tally(results),
            "tags_total": len(entries), "tags_search_checked": reached,
            "tags_fully_checked": sum(all(r["sources"][s]["status"] != NOT_CHECKED for s in SOURCES)
                                      for r in results)}


def _finish(top: list[dict], ctx: Context, hard_deadline: float) -> None:
    """LATE flags (one batched price download) + cached fundamentals for the top tags."""
    cfg = _cfg()
    tickers = sorted({t["ticker"] for r in top for t in r["tickers"]})
    moves = price_moves(tickers, ctx.day, 30)
    for r in top:
        prim = tagmod.primary_ticker({"tickers": r["tickers"]})["ticker"]
        enriched = []
        for t in r["tickers"]:
            mv = moves.get(t["ticker"])
            row = {**t, "move_30d_pct": mv, "late": late_flag(mv, cfg["late_move_pct"])}
            if time.time() < hard_deadline - 60:
                f = fundcache.get(t["ticker"])
                if f:
                    row.update({"company": f.get("name"), "market_cap": f.get("market_cap"),
                                "revenue_yoy_pct": f.get("revenue_yoy_pct"), "next_earnings": f.get("next_earnings")})
            enriched.append(row)
        r["tickers"] = enriched
        r["primary_ticker"] = prim
        p = next(t for t in enriched if t["ticker"] == prim)
        # No price = can't judge LATE (delisted, taken private, or a feed outage): say so.
        r["flags"] = [LATE] if p["late"] else ([NO_PRICE] if p["move_30d_pct"] is None else [])


def _compact(r: dict) -> dict:
    return {"tag": r["tag"], "type": r["type"], "score": r["score"], "coverage": r["coverage"],
            "tickers": [t["ticker"] for t in r["tickers"]],
            "status": {s: r["sources"][s]["status"] for s in SOURCES}}
