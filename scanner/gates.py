"""The gates. Each takes (candidate, context, evaluation) and returns a GateResult.

Fail-closed: when the data needed to PROVE a gate is unavailable the gate is
NO_DATA, which counts as a failure. Thresholds live in config/settings.yaml.
"""
from __future__ import annotations

import logging
import re
from datetime import date

from .context import Context, short_company
from .models import CONTRARIAN_TURNAROUND, FAIL, NO_DATA, PASS, PRICE_GUARDRAIL, Candidate, Evaluation, GateResult
from .models import DATA_UNAVAILABLE_RETRY as RETRY
from .sources import ebay, keepa, msrp as msrp_src, news, retail, serpapi, trends, youtube
from .sources.ratelimit import RateLimited
from .sources.stockouts import restock_episodes
from .sources.text import mentions_phrase, velocity

log = logging.getLogger(__name__)

G_OWNERSHIP = "Ownership & licensing"
G_MCAP = "Market cap range"
G_CATALYST = "Earnings catalyst window"
G_VELOCITY = "Multi-channel velocity"
G_HEALTH = "Fundamental health"
G_SCARCITY = "Scarcity / resale proof"
G_MASS = "Mass-market volume"
G_PARITY = "Information parity (Wall St silence)"

GUIDANCE_CUT_RE = re.compile(
    r"\b(cut|cuts|lower|lowers|lowered|slash|slashes|slashed|reduce|reduces|reduced|withdraw|withdraws|"
    r"pulls?|trims?|trimmed)\b.{0,40}\b(guidance|outlook|forecast|full[- ]year)\b", re.I)
STOCK_RE = re.compile(r"\b(stock|stocks|shares|investors?|analysts?|price target|earnings|wall street|"
                      r"rating|upgrade[sd]?|downgrade[sd]?|nasdaq|nyse)\b", re.I)
ANALYST_RE = re.compile(r"\b(analyst|price target|upgrade[sd]?|downgrade[sd]?|initiat\w+ coverage|"
                        r"overweight|outperform|buy rating|reiterat\w+)\b", re.I)


def _fmt_money(x) -> str:
    if x is None:
        return "n/a"
    return f"${x / 1e9:.2f}B" if x >= 1e9 else f"${x / 1e6:.0f}M"


# ---------------------------------------------------------------------------
# 3. Ownership / licensing trap / private
# ---------------------------------------------------------------------------
def ownership(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    if not c.ticker:
        return GateResult(G_OWNERSHIP, FAIL, "No public parent company (private or unmapped).")
    if c.relationship == "licensor":
        return GateResult(G_OWNERSHIP, FAIL, f"{c.ticker} only licenses the brand (royalty trap).")
    snap = ctx.snapshot(c.ticker)
    if not snap.get("quote_type") and snap.get("price") is None:
        return GateResult(G_OWNERSHIP, NO_DATA, f"Could not resolve {c.ticker} on any exchange.")
    if snap.get("quote_type") and snap["quote_type"] != "EQUITY":
        return GateResult(G_OWNERSHIP, FAIL, f"{c.ticker} is a {snap['quote_type']}, not an operating company.")
    if snap.get("licensing_flag") and c.relationship != "owner":
        return GateResult(G_OWNERSHIP, FAIL, "Business description reads as a royalty/licensing model.",
                          {"business_summary": snap["business_summary"][:300]})
    c.company = c.company or snap.get("name")
    return GateResult(G_OWNERSHIP, PASS, f"{snap.get('name') or c.ticker} sells the product directly.",
                      {"relationship": c.relationship, "industry": snap.get("industry")})


# ---------------------------------------------------------------------------
# 3. Market cap
# ---------------------------------------------------------------------------
def market_cap(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    m = ctx.cfg["materiality"]
    snap = ctx.snapshot(c.ticker)
    cap = snap.get("market_cap")
    ev.metrics.update(price=snap.get("price"), price_date=snap.get("price_date"), market_cap=cap,
                      market_cap_fmt=_fmt_money(cap))
    if cap is None or cap != cap:  # None or NaN
        return GateResult(G_MCAP, NO_DATA, "Market cap unavailable.")
    ok = m["min_market_cap"] <= cap <= m["max_market_cap"]
    return GateResult(G_MCAP, PASS if ok else FAIL,
                      f"{_fmt_money(cap)} vs band {_fmt_money(m['min_market_cap'])}–{_fmt_money(m['max_market_cap'])}",
                      {"market_cap": cap, "source": snap.get("market_cap_source")})


# ---------------------------------------------------------------------------
# 3. Catalyst window
# ---------------------------------------------------------------------------
def catalyst(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    m = ctx.cfg["materiality"]
    nxt = ctx.snapshot(c.ticker).get("next_earnings")
    ev.metrics["next_earnings"] = nxt
    if not nxt:
        return GateResult(G_CATALYST, NO_DATA, "Next earnings date unknown.")
    days = (date.fromisoformat(nxt) - ctx.day).days
    ev.metrics["days_to_earnings"] = days
    ok = m["earnings_min_days"] <= days <= m["earnings_max_days"]
    return GateResult(G_CATALYST, PASS if ok else FAIL,
                      f"Earnings {nxt} is {days} days out (need {m['earnings_min_days']}–{m['earnings_max_days']}).",
                      {"next_earnings": nxt, "days": days})


# ---------------------------------------------------------------------------
# 1. Multi-channel velocity
# ---------------------------------------------------------------------------
def _reddit_signal(product: str, ctx: Context) -> dict:
    """Lightweight, keyless Reddit check (SerpApi site:reddit.com / PullPush / Arctic Shift)."""
    try:
        posts = ctx.reddit_posts(product)
    except RateLimited:
        ctx.rate_limited.add("reddit")
        return {"status": RETRY, "detail": "Reddit mirrors rate-limited after backoff"}
    if posts is None:
        return {"status": NO_DATA}
    return reddit_verdict(posts, ctx.cfg["reddit"], ctx.end_dt, ctx.cfg["discovery"]["uk_subreddits"])


def reddit_verdict(posts: list[dict], cfg: dict, now, uk_subs: list[str]) -> dict:
    """Pure: enough mentions across enough communities, and (when dates are known) accelerating."""
    subs = {p["subreddit"].lower() for p in posts}
    # Velocity needs posts sampled evenly over the whole window. Arctic Shift only covers each
    # subreddit's newest posts (hours to days), which would fake "acceleration", and Google
    # results can be undated, so velocity is judged only on full-window, dated sources.
    dated = [p["created"] for p in posts if p["created"] is not None and p.get("source") != "arctic_shift"]
    v = velocity(dated, now=now) if dated else None
    judge_velocity = v is not None and len(dated) >= max(3, len(posts) // 2)
    count = v["window_count"] + (len(posts) - len(dated)) if v else len(posts)
    ok = (count >= cfg["min_mentions"] and len(subs) >= cfg["min_subreddits"]
          and (not judge_velocity or v["_ratio_value"] >= cfg["min_velocity_ratio"]))
    uk = {s.lower() for s in uk_subs}
    return {"status": PASS if ok else FAIL, "mentions_30d": count, "subreddits": len(subs),
            "velocity_ratio": v["velocity_ratio"] if judge_velocity else "n/a (undated)",
            "uk_subreddit_posts": sum(1 for p in posts if p["subreddit"].lower() in uk),
            "via": sorted({p["source"] for p in posts}),
            "top": [p["url"] for p in sorted(posts, key=lambda p: -(p["score"] or 0))[:3]]}


def _youtube_signal(product: str, ctx: Context) -> dict:
    v = youtube.video_counts(product, ctx.cfg["lookback"]["window_days"], end=ctx.end_dt)
    if v is None:
        return {"status": NO_DATA}
    cfg = ctx.cfg["youtube"]
    ok = v["window_count"] >= cfg["min_videos_window"] and v["_ratio_value"] >= cfg["min_velocity_ratio"]
    return {"status": PASS if ok else FAIL, **{k: v[k] for k in ("window_count", "recent_count", "velocity_ratio")}}


def _consumer_news_signal(product: str, ctx: Context) -> dict:
    outlets = ctx.cfg["information_parity"]["outlets"]
    stamps, sources, ok_any = [], set(), False
    for geo in ctx.cfg["velocity"]["geos"]:
        items = news.search(f'"{product}"', days=ctx.cfg["lookback"]["window_days"], geo=geo, end=ctx.news_end)
        if items is None:
            continue
        ok_any = True
        for it in items:
            if news.is_outlet(it, outlets) or not mentions_phrase(it["title"], product):
                continue
            if it["published"] and it["link"] not in sources:
                sources.add(it["link"])
                stamps.append(it["published"])
    if not ok_any:
        return {"status": NO_DATA}
    cfg = ctx.cfg["consumer_news"]
    v = velocity(stamps, now=ctx.end_dt)
    ok = v["window_count"] >= cfg["min_articles_window"] and v["_ratio_value"] >= cfg["min_velocity_ratio"]
    return {"status": PASS if ok else FAIL, "articles_30d": v["window_count"], "velocity_ratio": v["velocity_ratio"]}


SUSTAINED_PLATEAU_FLAG = "SUSTAINED_PLATEAU"


def trend_results(c: Candidate, ctx: Context) -> dict:
    """Per-region Google Trends verdicts, computed once per candidate and shared by the
    turnaround override and the velocity gate. A rate-limited result is not cached, so
    the velocity gate can retry it (by then a SerpApi credit may be allowed)."""
    key = f"trends:{c.product}"
    if key in ctx._cache:
        return ctx._cache[key]
    vc, lb = ctx.cfg["velocity"], ctx.cfg["lookback"]
    geo_results, any_data = {}, False
    for geo in vc["geos"]:
        try:
            series = trends.interest_series(c.product, geo, end=ctx.as_of,
                                            days=lb["window_days"] + lb["baseline_days"])
        except RateLimited:
            ctx.rate_limited.add("google_trends")
            geo_results[geo] = {"status": RETRY}
            continue
        if series is None:
            geo_results[geo] = {"status": NO_DATA}
            continue
        any_data = True
        m = trends.surge_metrics(series, ctx.day, lb)
        if not m.get("ok"):
            geo_results[geo] = {"status": FAIL, **m}
            continue
        breakout = vc.get("accept_breakout") and f"breakout:{geo}" in c.notes
        ok, route = trends.trend_passes(m, vc, bool(breakout))
        geo_results[geo] = {"status": PASS if ok else FAIL, "route": route, "breakout": bool(breakout), **m}
    res = {"geos": geo_results, "any_data": any_data,
           "surge_pct": max((g["surge_pct"] for g in geo_results.values() if "surge_pct" in g), default=None)}
    if not any(g["status"] == RETRY for g in geo_results.values()):
        ctx._cache[key] = res
    return res


def multi_channel_velocity(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    vc = ctx.cfg["velocity"]
    tr = trend_results(c, ctx)
    geo_results, any_data = tr["geos"], tr["any_data"]
    ev.metrics["surge_pct"] = tr["surge_pct"]
    ev.metrics["trends"] = geo_results
    statuses = [g["status"] for g in geo_results.values()]
    trends_ok, trends_pending = regional_breakout(statuses, vc.get("require_all_geos", False))
    passing = {g: r for g, r in geo_results.items() if r["status"] == PASS}
    ev.metrics["breakout_geos"] = list(passing)
    if passing and all(r.get("route") == trends.SUSTAINED_PLATEAU for r in passing.values()):
        ev.flags.append(SUSTAINED_PLATEAU_FLAG)
    if trends_pending:
        return GateResult(G_VELOCITY, RETRY, "Google Trends rate-limited (429) after backoff — queued for "
                          "re-check, not rejected.", {"trends": geo_results})
    if not any_data:
        return GateResult(G_VELOCITY, NO_DATA, "Google Trends returned no data — cannot prove surge.",
                          {"trends": geo_results})

    need = vc["min_independent_sources"]
    # Free confirmers first; Reddit may spend a SerpApi credit only if they fell short.
    signals = {"google_trends": PASS if trends_ok else FAIL,
               "youtube": _youtube_signal(c.product, ctx),
               "consumer_news": _consumer_news_signal(c.product, ctx)}

    def status(v):
        return v if isinstance(v, str) else v.get("status")

    def confirmed():
        return sum(1 for v in signals.values() if status(v) == PASS)

    with serpapi.only_if(trends_ok and confirmed() < need):
        signals["reddit"] = _reddit_signal(c.product, ctx)
    if trends_ok and confirmed() < need:
        sres = _scarcity_check(c, ctx)  # eBay resale / retailer stockouts also confirm demand
        signals["scarcity"] = {"status": sres.status, "proof": sres.summary}
    sig_status = {k: status(v) for k, v in signals.items()}
    n_sources = confirmed()
    ev.metrics["velocity_sources"] = sig_status

    def geo_txt(g, r):
        tag = " plateau" if r.get("route") == trends.SUSTAINED_PLATEAU else ""
        return f"{g} {r.get('surge_pct', 'n/a')}%{tag}"
    surge_txt = ", ".join(geo_txt(g, r) for g, r in geo_results.items())
    extra = {k: v for k, v in signals.items() if k != "google_trends"}
    ok = trends_ok and n_sources >= need
    if trends_ok and not ok and RETRY in sig_status.values():
        return GateResult(G_VELOCITY, RETRY,
                          f"Search surge [{surge_txt}] confirmed, but a social source was rate-limited "
                          f"({n_sources} confirming so far) — queued for re-check.", {"trends": geo_results, **extra})
    why = ""
    if not trends_ok:
        why = " " + _trend_miss(geo_results, vc)
    return GateResult(G_VELOCITY, PASS if ok else FAIL,
                      f"Search surge [{surge_txt}]; {n_sources} independent source(s) confirming "
                      f"(need a US or UK surge + {need - 1} more: Reddit, YouTube, consumer news or "
                      f"eBay/retail scarcity).{why}", {"trends": geo_results, **extra})


def _trend_miss(geo_results: dict, vc: dict) -> str:
    """Plain-English reason the best region missed the peak rules."""
    rows = [r for r in geo_results.values() if r.get("ok")]
    if not rows:
        return ""
    best = max(rows, key=lambda r: r["surge_pct"])
    if best["surge_pct"] <= vc["surge_min_pct"]:
        return f"Best surge {best['surge_pct']}% is under +{vc['surge_min_pct']}%."
    if best["peak_age_days"] > vc["plateau_max_peak_age_days"]:
        return f"Peak was {best['peak_age_days']} days ago (limit {vc['plateau_max_peak_age_days']})."
    return (f"Peak {best['peak_age_days']} days ago and the last 30 days averaged only "
            f"+{best['window_lift_pct']}% over baseline (plateau needs +{vc['plateau_min_window_lift_pct']}%).")


# ---------------------------------------------------------------------------
# 3. Fundamental health (+ Turnaround override)
# ---------------------------------------------------------------------------
def _guidance_cuts(company: str, ctx: Context) -> list[dict] | None:
    days = ctx.cfg["materiality"]["guidance_cut_lookback_days"]
    items = news.search(f'"{company}" (guidance OR outlook OR forecast)', days=days, end=ctx.news_end)
    if items is None:
        return None
    return [{"title": it["title"], "source": it["source"], "date": it["published"].date().isoformat()
             if it["published"] else None}
            for it in items if mentions_phrase(it["title"], company) and GUIDANCE_CUT_RE.search(it["title"])]


def fundamental_health(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    m, ta = ctx.cfg["materiality"], ctx.cfg["turnaround"]
    snap = ctx.snapshot(c.ticker)
    rev = snap.get("revenue")
    company = short_company(snap.get("name") or c.company)
    cuts = _guidance_cuts(company, ctx) if company else None
    ev.metrics["revenue_yoy_pct"] = rev.get("yoy_pct") if rev else None
    evidence = {"revenue": rev, "guidance_cut_headlines": cuts}

    if cuts is None:
        return GateResult(G_HEALTH, NO_DATA, "Could not check for guidance cuts.", evidence)
    growth_ok = rev is not None and rev["yoy_pct"] > 0

    if growth_ok and not cuts:
        return GateResult(G_HEALTH, PASS, f"Revenue +{rev['yoy_pct']}% YoY ({rev.get('period', 'MRQ')}), "
                          "no guidance cuts.", evidence)

    # Turnaround override: shrinking revenue, but stock crushed and the product surging.
    if ta.get("enabled") and not growth_ok and (not cuts or ta.get("waive_guidance_cut")):
        r6 = ctx.price_return(c.ticker, 182)
        surge = ev.metrics.get("surge_pct")
        if surge is None and r6 is not None and r6 < ta["max_6m_return_pct"]:
            surge = trend_results(c, ctx)["surge_pct"]  # health now runs before velocity
        evidence.update(six_month_return_pct=r6, surge_pct=surge)
        if r6 is not None and r6 < ta["max_6m_return_pct"] and surge is not None and surge > ta["min_surge_pct"]:
            ev.flags.append(CONTRARIAN_TURNAROUND)
            return GateResult(G_HEALTH, PASS,
                              f"TURNAROUND OVERRIDE: revenue {rev['yoy_pct'] if rev else 'n/a'}% YoY but stock "
                              f"{r6}% over 6 mo and search surging {surge}%.", evidence)

        # The surge needed for the override wasn't measurable because Trends was rate-limited.
        if surge is None and "google_trends" in ctx.rate_limited:
            return GateResult(G_HEALTH, RETRY, "Revenue shrinking; turnaround override needs the search surge, "
                              "which was rate-limited — queued for re-check.", evidence)

    if rev is None:
        return GateResult(G_HEALTH, NO_DATA, "Revenue history unavailable.", evidence)
    why = []
    if not growth_ok:
        why.append(f"revenue {rev['yoy_pct']}% YoY (falling knife)")
    if cuts:
        why.append(f"{len(cuts)} guidance-cut headline(s)")
    return GateResult(G_HEALTH, FAIL, "; ".join(why) + ".", evidence)


# ---------------------------------------------------------------------------
# 2. Scarcity / resale proof
# ---------------------------------------------------------------------------
def regional_breakout(statuses: list[str], require_all: bool = False) -> tuple[bool, bool]:
    """(passed, pending). Default: a surge in EITHER the US OR the UK is enough."""
    if require_all:
        ok = bool(statuses) and all(s == PASS for s in statuses)
        return ok, not ok and RETRY in statuses and all(s in (PASS, RETRY) for s in statuses)
    ok = PASS in statuses
    return ok, not ok and RETRY in statuses


def scarcity(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    res = _scarcity_check(c, ctx)
    ev.metrics["scarcity_proof"] = res.evidence.get("_proof")
    return res


def _scarcity_check(c: Candidate, ctx: Context) -> GateResult:
    return ctx.memo(f"scarcity:{c.product}:{c.msrp}", lambda: _scarcity_eval(c, ctx))


def _scarcity_eval(c: Candidate, ctx: Context) -> GateResult:
    sc = ctx.cfg["scarcity"]
    proofs, evidence, any_data = [], {}, False

    if ctx.live and not c.msrp and sc.get("msrp_discovery", True) and ebay.configured():
        found = msrp_src.discover(c.product, c.retailer_urls)
        evidence["msrp_discovery"] = found or "no reliable retail price found"
        if found:
            c.msrp, c.msrp_source = found["msrp"], "discovered"
    if c.msrp:
        evidence["msrp_used"] = {"msrp": c.msrp, "source": c.msrp_source}
    msrp_ok = c.msrp and (c.msrp_source != "llm_estimate" or sc.get("allow_estimated_msrp"))
    if ctx.live and msrp_ok:
        rm = ebay.resale_markup(c.product, float(c.msrp))
        evidence["resale"] = rm or "eBay unavailable (set EBAY_CLIENT_ID/SECRET)"
        if rm is not None:
            any_data = True
            if rm["listings"] >= sc["min_resale_listings"] and (rm["markup_pct"] or 0) >= sc["min_resale_markup_pct"]:
                proofs.append(f"eBay median ${rm['median_price']} = +{rm['markup_pct']}% over ${c.msrp} MSRP "
                              f"({rm['listings']} listings)")
    elif not ctx.live:
        evidence["resale"] = "not available historically"

    if ctx.live and c.retailer_urls:
        checks = [retail.availability(u) for u in c.retailer_urls]
        evidence["retailer_pages"] = checks
        if any(ch["status"] != "unknown" for ch in checks):
            any_data = True
        scarce = [ch for ch in checks if ch["status"] == "scarce"]
        if scarce:
            proofs.append(f"{len(scarce)} retailer page(s) show {', '.join(scarce[0]['detail'])}")

    if sc.get("allow_chatter_stockout_proof"):
        reports = ctx.stockout_reports(c.product)
        if reports is not None:
            any_data = True
            named = [r for r in reports if r["retailers"]]
            evidence["stockout_reports"] = named[:10]
            if len(named) >= sc["min_stockout_reports"]:
                rets = sorted({x for r in named for x in r["retailers"]})
                proofs.append(f"{len(named)} sell-out reports naming {', '.join(rets[:5])}")

    evidence["_proof"] = "; ".join(proofs) if proofs else None
    if proofs:
        return GateResult(G_SCARCITY, PASS, "; ".join(proofs), evidence)
    if "reddit" in ctx.rate_limited:
        return GateResult(G_SCARCITY, RETRY, "No proof yet, and Reddit sell-out reports were rate-limited — "
                          "queued for re-check.", evidence)
    if not any_data:
        return GateResult(G_SCARCITY, NO_DATA, "No scarcity data source reachable.", evidence)
    return GateResult(G_SCARCITY, FAIL, "No stockouts or 50%+ resale markup proven.", evidence)


# ---------------------------------------------------------------------------
# 7.1 Mass-market volume (no micro-drop flukes)
# ---------------------------------------------------------------------------
def mass_market(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    mm = ctx.cfg["mass_market"]
    evidence, any_data, proofs = {}, False, []

    for asin, geo in ((c.asin_us, "US"), (c.asin_uk, "GB")):
        if not asin:
            continue
        run = keepa.best_rank_run(asin, geo, ctx.day, ctx.cfg["lookback"]["window_days"], mm["top_rank"])
        evidence[f"keepa_{geo}"] = run or "Keepa unavailable (set KEEPA_API_KEY)"
        if run:
            any_data = True
            if run["longest_top_run_days"] >= mm["min_top_rank_days"]:
                proofs.append(f"Amazon {geo} top-{mm['top_rank']} for {run['longest_top_run_days']} straight days")

    reports = ctx.stockout_reports(c.product)
    if reports is not None:
        any_data = True
        mass = {r.lower() for r in mm["mass_retailers"]}
        mass_reports = [dict(r, retailers=[x for x in r["retailers"] if x.lower() in mass]) for r in reports]
        mass_reports = [r for r in mass_reports if r["retailers"]]
        eps = restock_episodes(mass_reports, mm["min_episode_gap_days"])
        rets = sorted({x for e in eps for x in e["retailers"]})
        evidence["restock_episodes"] = eps
        if len(eps) >= mm["min_restock_episodes"] and len(rets) >= mm["min_mass_retailers"]:
            proofs.append(f"{len(eps)} separate sell-out episodes across {', '.join(rets)}")

    ev.metrics["mass_market_proof"] = "; ".join(proofs) if proofs else None
    if proofs:
        return GateResult(G_MASS, PASS, "; ".join(proofs), evidence)
    if "reddit" in ctx.rate_limited:
        return GateResult(G_MASS, RETRY, "No proof yet, and Reddit restock reports were rate-limited — "
                          "queued for re-check.", evidence)
    if not any_data:
        return GateResult(G_MASS, NO_DATA, "No bestseller-rank or restock data available.", evidence)
    return GateResult(G_MASS, FAIL, "Looks like a niche/limited drop: no sustained top-100 rank or repeated "
                      "mass-retail sellouts.", evidence)


# ---------------------------------------------------------------------------
# 4. Information parity — and reused by the exit monitor
# ---------------------------------------------------------------------------
def financial_mentions(product: str, ticker: str, company: str, ctx: Context, days: int | None = None
                       ) -> dict | None:
    """Financial-press articles and analyst notes connecting product -> stock."""
    ip = ctx.cfg["information_parity"]
    days = days or ip["lookback_days"]
    queries = [f'"{product}" "{company}"', f'"{product}" stock', f'"{product}" {ticker}',
               f'"{product}" "{company}" (analyst OR "price target" OR upgrade OR downgrade)']
    seen, outlet_hits, analyst_hits, ok_any = set(), [], [], False
    for q in queries:
        items = news.search(q, days=days, end=ctx.news_end)
        if items is None:
            continue
        ok_any = True
        for it in items:
            if it["link"] in seen:
                continue
            seen.add(it["link"])
            text = f"{it['title']} {it.get('description', '')}"
            if not mentions_phrase(text, product):
                continue
            connects = (company and mentions_phrase(text, company)) or re.search(rf"\b{re.escape(ticker)}\b", text) \
                or STOCK_RE.search(text)
            if not connects:
                continue
            row = {"title": it["title"][:200], "source": it["source"], "url": it["link"],
                   "date": it["published"].date().isoformat() if it["published"] else None}
            if news.is_outlet(it, ip["outlets"]):
                outlet_hits.append(row)
            elif ANALYST_RE.search(text):
                analyst_hits.append(row)

    if ctx.live:  # Yahoo Finance's own ticker feed
        try:
            from .sources.fundamentals import _ticker
            for n in _ticker(ticker).news or []:
                content = n.get("content", n)
                text = f"{content.get('title', '')} {content.get('summary', '')}"
                if mentions_phrase(text, product):
                    outlet_hits.append({"title": content.get("title", "")[:200], "source": "Yahoo Finance feed",
                                        "url": (content.get("canonicalUrl") or {}).get("url", ""), "date": None})
            ok_any = True
        except Exception as exc:
            log.info("yfinance news failed: %s", exc)
    if not ok_any:
        return None
    outlets = {h["source"] for h in outlet_hits}
    # One story syndicated across several sites counts once.
    stories = {re.sub(r"\W+", " ", h["title"].lower()).split(" - ")[0].strip()[:80] for h in outlet_hits}
    return {"outlet_articles": outlet_hits, "analyst_notes": analyst_hits,
            "distinct_outlets": len(outlets), "mainstream_stories": len(stories),
            "total": len(outlet_hits) + len(analyst_hits)}


def parity_broken(fm: dict, articles_limit: int, analyst_limit: int) -> bool:
    """Shared by the entry gate and the exit monitor: Wall St knows once there are
    >= `articles_limit` distinct mainstream stories or >= `analyst_limit` analyst notes."""
    return fm["mainstream_stories"] >= articles_limit or len(fm["analyst_notes"]) >= analyst_limit


def information_parity(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    ip = ctx.cfg["information_parity"]
    company = short_company(c.company or ctx.snapshot(c.ticker).get("name"))
    fm = financial_mentions(c.product, c.ticker, company, ctx)
    if fm is None:
        return GateResult(G_PARITY, NO_DATA, "Financial news search failed — cannot prove silence.")
    ev.metrics["financial_news_mentions"] = fm["mainstream_stories"] + len(fm["analyst_notes"])
    broken = parity_broken(fm, ip["disqualify_at_articles"], ip["disqualify_at_analyst_notes"])
    if broken:
        return GateResult(G_PARITY, FAIL, f"Wall St already knows: {fm['mainstream_stories']} mainstream "
                          f"story(ies), {len(fm['analyst_notes'])} analyst note(s).", fm)
    return GateResult(G_PARITY, PASS,
                      "0 financial-press/analyst mentions linking product to stock." if fm["total"] == 0 else
                      f"Effectively silent: {fm['mainstream_stories']} minor mention, 0 analyst notes "
                      f"(disqualify at {ip['disqualify_at_articles']}+).", fm)


# ---------------------------------------------------------------------------
# 7.3 Don't-chase price guardrail
# ---------------------------------------------------------------------------
def price_guardrail(c: Candidate, ctx: Context, ev: Evaluation) -> GateResult:
    limit = ctx.cfg["price_guardrail"]["max_30d_gain_pct"]
    r30 = ctx.price_return(c.ticker, 30)
    ev.metrics["return_30d_pct"] = r30
    if r30 is None:
        return GateResult(PRICE_GUARDRAIL, NO_DATA, "30-day price history unavailable.")
    ok = r30 <= limit
    return GateResult(PRICE_GUARDRAIL, PASS if ok else FAIL,
                      f"Stock {r30:+.1f}% over 30 days (limit +{limit}%)." +
                      ("" if ok else " LATE_ENTRY — smart money already moved."), {"return_30d_pct": r30})


# Cheap, free gates first: the scan stops early on a proven failure, and only a
# candidate that passed all PRIORITY gates may spend SerpApi credits on the
# expensive social / resale checks that follow. The price guardrail stays last:
# its failure means LATE_ENTRY, which only makes sense once everything else passed.
PRIORITY = [ownership, market_cap, catalyst, fundamental_health, information_parity]
ORDER = PRIORITY + [multi_channel_velocity, scarcity, mass_market, price_guardrail]
PRIORITY_NAMES = {g.__name__ for g in PRIORITY}
