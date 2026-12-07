"""Commerce-first discovery ladder for every company in config/universe.yaml.

Per ticker (never dropped silently: every ticker ends with a recorded outcome):
  Layer A  channel SHOPIFY -> storefront stockouts (DTC_STOCKOUT). Store unreadable ->
           INVENTORY_UNAVAILABLE, and the ticker is routed to Layer B.
  Layer B  WHOLESALE_ONLY (or routed): EVERY ticker, EVERY run, from free sources only
           (Google Autocomplete, Google News RSS, Bluesky; YouTube once another source hit).
           >= min_sources agreeing -> SEARCH_SURGE (autocomplete among them) or SPILLOVER.
           Recall / delay chatter -> REJECTED_SOCIAL. No paid credit is ever on this path.
  Layer C  social confirmation (recalls / delays / discontinued discard) for Layer A finalists;
           Layer B names already carry it.
Finalists pass the Wall Street lag gate (30-day return <= +15%, volume <= 1.8x, thin news) and
the revenue scale gate, get an earnings countdown and a target size, and become WATCH entries
in data/state.json. Only then does SerpApi Google Trends run, as non-blocking ENRICHMENT on WATCH
finalists (<= 3/run, <= 100/month, least recently checked first): it ranks finalists and never
changes an outcome. A push goes out once per WATCH entry (14-day TTL); new entries are logged to
the paper ledger. Dry run: same scan, nothing written, nothing sent, no SerpApi credit spent.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from .. import ledger, state, timing
from ..catalysts import squeeze
from ..config import settings
from . import demand, earnings, lag, search, sec_revenue, shopify, sizing, social

log = logging.getLogger(__name__)

DTC_STOCKOUT, SEARCH_SURGE, SPILLOVER = "DTC_STOCKOUT", "SEARCH_SURGE", "SPILLOVER"
NOT_CHECKED = "NOT_CHECKED"
NOT_SPENT = "NOT_SPENT"  # Layer B: autocomplete hit, but rejected by a free check before Trends


def market_rows(tickers: list[str], today: date) -> dict[str, list]:
    """{ticker: [(day, close, volume)]} from one batched yfinance download (3 months)."""
    out = {t: [] for t in tickers}
    if not tickers:
        return out
    try:
        import yfinance as yf
        df = yf.download(tickers, period="4mo", interval="1d", group_by="ticker", progress=False,
                         auto_adjust=False, threads=True, timeout=20)
    except Exception as exc:
        log.warning("price download failed: %s", exc)
        return out
    for t in tickers:
        try:
            sub = df[t] if t in getattr(df.columns, "levels", [[]])[0] else df
            sub = sub[["Close", "Volume"]].dropna(subset=["Close"])
            out[t] = [(ts.date(), float(r["Close"]), float(r["Volume"]) if r["Volume"] == r["Volume"] else None)
                      for ts, r in sub.iterrows()]
        except Exception:
            continue
    return out


def reported_currency(ticker: str) -> Optional[str]:
    try:
        import yfinance as yf
        return yf.Ticker(ticker).fast_info.get("currency")
    except Exception:
        return None


@dataclass
class Deps:
    """Every network touch point, swappable in tests."""
    layer_a: Callable = shopify.layer_a
    prescreen: Callable = search.prescreen_company  # Layer B free source 1 (autocomplete)
    news_demand: Callable = demand.news_demand       # Layer B free source 2 (Google News RSS)
    layer_c: Callable = social.layer_c                # Layer B free source 3 (Bluesky / YouTube) + Layer C
    trends: Callable = search.trends_check           # enrichment only, WATCH finalists (SerpApi, budgeted)
    market: Callable = market_rows
    currency: Callable = reported_currency
    news: Callable = lag.thin_news
    revenue: Callable = sec_revenue.trailing_revenue
    earnings: Callable = earnings.next_earnings
    gbpusd: Callable = sizing.live_gbpusd
    clock: Callable = time.time


def _cfg() -> dict:
    return settings()["commerce"]


def discover(co: dict, st: dict, today: date, cfg: dict, deps: Deps) -> dict:
    """Layers A -> B -> C for one company. Returns its full outcome record."""
    t = co["ticker"]
    rec = {"ticker": t, "name": co["name"], "channel": co["channel"], "layer_a": None, "layer_b": None,
           "layer_c": None, "discovery": None, "detail": None, "sources_ok": 0, "outcome": None}
    routed_from_a = False
    if co["channel"] == "SHOPIFY":
        a = deps.layer_a(co, (st.get("shopify") or {}).get(t) or {}, today, cfg["shopify"])
        rec["layer_a"] = {k: a[k] for k in ("status", "reason", "products")} | {"events": a["events"]}
        if a["status"] == "OK":
            rec["sources_ok"] += 1
            st.setdefault("shopify", {})[t] = a["state"]
            if a["events"]:
                e = a["events"][0]
                rec["discovery"] = DTC_STOCKOUT
                rec["detail"] = f"{e['kind']} {e['title']}" + (f" / {e['variant']}" if e.get("variant") else "") \
                    + f" out {e['runs']} runs at {e['price']}"
                return rec
            rec["outcome"] = "NO_STOCKOUT"
            return rec
        routed_from_a = True  # INVENTORY_UNAVAILABLE: never drop, fall through to Layer B
    ev = demand.evaluate(co, {**cfg["search"], **cfg.get("demand", {})}, cfg["social"], prescreen=deps.prescreen,
                         news_fn=deps.news_demand, social_fn=deps.layer_c)
    b, c = ev["layer_b"], ev["layer_c"]
    rec["layer_b"], rec["layer_c"], rec["routed_from_a"] = b, c, routed_from_a
    rec["sources_ok"] += sum(s != demand.DATA_MISSING for s in b["sources"].values())
    pre = (shopify.INVENTORY_UNAVAILABLE + " -> " if routed_from_a else "")
    if b["status"] == demand.NEGATIVE:
        rec["outcome"] = f"REJECTED_SOCIAL: {b['reason']}" + (" (store unreadable; routed to Layer B)" if routed_from_a else "")
        return rec
    if b["status"] == demand.SIGNAL:
        rec["discovery"] = SEARCH_SURGE if "autocomplete" in b["hits"] else SPILLOVER
        rec["detail"] = demand_detail(b, c)
        return rec
    rec["outcome"] = pre + f"SEARCH {b['status']} ({b['reason']})"
    return rec


def demand_detail(b: dict, c: dict) -> str:
    bits = []
    if "autocomplete" in b["hits"]:
        bits.append("autocomplete: " + "; ".join((b.get("prescreen") or {}).get("matched", [])[:2]))
    if "news" in b["hits"]:
        bits.append(f"{b['news']['outlets']} news outlets: " + " | ".join(b["news"].get("headlines", [])[:1]))
    if "social" in b["hits"]:
        bits.append(f"{c.get('positive_authors')} independent buyers on social")
    return f"'{b['term']}' {b['geo']} " + " · ".join(bits)


def prune_removed(st: dict, tickers: set) -> list[str]:
    """Drop WATCH entries and Shopify streaks for tickers no longer in universe.yaml (a removed
    ticker must not stay on the WATCH list or re-alert). Returns the WATCH tickers dropped."""
    dropped = sorted(t for t in (st.get("watch") or {}) if t not in tickers)
    for t in dropped:
        del st["watch"][t]
    for t in [t for t in (st.get("shopify") or {}) if t not in tickers]:
        del st["shopify"][t]
    return dropped


def enrich_trends(watch: list[dict], by_t: dict, st: dict, today: date, cfg: dict, deps: Deps) -> None:
    """SerpApi Google Trends on WATCH finalists only: a tie-breaker, never a gate. Least recently
    checked first; sources.serpapi enforces <= 3 calls/run and <= 100/month. Outcomes don't change."""
    checked = st.setdefault("trends_checked", {})
    for r in sorted(watch, key=lambda r: (checked.get(r["ticker"], ""), r["ticker"])):
        co = by_t[r["ticker"]]
        term = (r.get("layer_b") or {}).get("term") or search.terms_for(co)[0]
        try:
            tr = deps.trends(co, term, cfg["search"])
        except Exception as exc:
            log.exception("trends enrichment failed for %s", r["ticker"])
            tr = {"status": search.DATA_MISSING, "trends": None, "reason": f"error: {type(exc).__name__}", "spent": False}
        if tr.get("spent"):
            checked[r["ticker"]] = today.isoformat()
        r["trends"] = {"status": tr["status"], "term": term, "ratio": (tr.get("trends") or {}).get("ratio"),
                       "reason": tr.get("reason"), "spent": bool(tr.get("spent"))}


def _rank(r: dict) -> tuple:
    """WATCH order: Trends-confirmed first, then by Trends ratio, then by number of free sources."""
    t = r.get("trends") or {}
    ratio = t.get("ratio")
    ratio = 99.0 if ratio == "new" else (ratio if isinstance(ratio, (int, float)) else 0.0)
    return (t.get("status") != search.SIGNAL, -ratio, -len((r.get("layer_b") or {}).get("hits") or []), r["ticker"])


def revenue_scale(co: dict, today: date, cfg: dict, deps: Deps, fx: tuple[float, str]) -> dict:
    rv = deps.revenue(co, today, int(cfg["revenue"]["max_age_days"]))
    usd = rv["value"] * (fx[0] if rv.get("currency") == "GBP" else 1.0) if rv.get("value") else None
    if rv.get("value") and rv.get("currency") not in ("USD", "GBP"):
        usd = None  # no FX path: band unknown rather than wrong
    return {**rv, "value_usd": usd, "band": sec_revenue.band(usd, cfg["revenue"]["bands"])}


def finalize(rec: dict, co: dict, pv: dict, today: date, now: datetime, cfg: dict, deps: Deps,
             fx: tuple[float, str]) -> dict:
    """Lag gate -> social confirmation -> revenue gate -> earnings -> sizing."""
    lc = cfg["lag"]
    g = lag.gate(lag.muted(pv, lc["max_move_30d_pct"], lc["max_volume_ratio"]),
                 lambda: deps.news(co, settings()["information_parity"]["outlets"], lc["max_mainstream_stories"]))
    rec["lag"] = g
    if g["status"] == lag.FAIL:
        rec["outcome"] = f"REJECTED_LAG: {g['reason']}"
        return rec
    if not rec.get("layer_c"):  # Layer B names already carry their social check
        rec["layer_c"] = deps.layer_c(co, cfg["social"])
    c = rec["layer_c"]
    if c["status"] == social.NEGATIVE:
        rec["outcome"] = "REJECTED_SOCIAL: recall / delay / discontinued chatter"
        return rec
    rec["revenue"] = revenue_scale(co, today, cfg, deps, fx)
    usd = rec["revenue"].get("value_usd")
    if rec["revenue"]["band"] == "TOO_LARGE":
        rec["outcome"] = f"REJECTED_SCALE: trailing revenue ${usd / 1e9:.1f}B too large to move"
        return rec
    rec["earnings"] = deps.earnings(co["ticker"], now)
    qc = sizing.quote_currency(co["ticker"], deps.currency(co["ticker"]), co.get("currency"))
    rec["sizing"] = sizing.size(co["ticker"], pv.get("price"), qc, cfg["sizing"]["target_position_gbp"], fx)
    rec["outcome"] = "WATCH"
    return rec


def scan(companies: list[dict], deadline: float, dry_run: bool = False, deps: Optional[Deps] = None,
         now: Optional[datetime] = None, state_path=None, ledger_paths: Optional[tuple] = None) -> dict:
    deps = deps or Deps()
    cfg = _cfg()
    now = now or datetime.now(timezone.utc)
    today = now.date()
    sp = state_path or state.PATH
    st = state.load(sp)
    pruned = state.prune_watch(st, today, cfg["watch_ttl_days"])
    pruned += prune_removed(st, {c["ticker"] for c in companies})
    st.setdefault("shopify", {})  # created up front: discovery threads only assign keys into it
    social.reset_run()  # fresh Bluesky session and Reddit circuit breaker for this run

    def one(co: dict) -> dict:
        if deps.clock() > deadline:
            return {"ticker": co["ticker"], "name": co["name"], "channel": co.get("channel"),
                    "discovery": None, "sources_ok": 0, "outcome": NOT_CHECKED + " (time budget)"}
        try:
            return discover(co, st, today, cfg, deps)
        except Exception as exc:  # one bad ticker never aborts the scan
            log.exception("discovery failed for %s", co["ticker"])
            return {"ticker": co["ticker"], "name": co["name"], "channel": co.get("channel"),
                    "discovery": None, "sources_ok": 0, "outcome": f"DATA_MISSING (error: {type(exc).__name__})"}

    workers = max(1, int(cfg.get("workers", 4)))
    if workers == 1:
        records = [one(co) for co in companies]
    else:  # free sources are network-bound: a few threads keep 100+ tickers inside the budget
        with ThreadPoolExecutor(max_workers=workers) as pool:
            records = list(pool.map(one, companies))  # same order as universe.yaml
    by_t = {c["ticker"]: c for c in companies}
    checked = st.setdefault("trends_checked", {})
    for k in [k for k in checked if k not in by_t]:
        del checked[k]  # bounded: only tickers still in the universe
    found = [r for r in records if r.get("discovery")]
    fx = (sizing.gbpusd(deps.gbpusd, cfg["sizing"]["fallback_gbpusd"]) if found
          else (cfg["sizing"]["fallback_gbpusd"], "CONFIG_FALLBACK"))
    mk = deps.market([r["ticker"] for r in found], today) if found else {}
    for r in found:
        try:
            finalize(r, by_t[r["ticker"]], lag.price_volume(mk.get(r["ticker"]) or [], today), today, now, cfg, deps, fx)
        except Exception as exc:
            log.exception("finalize failed for %s", r["ticker"])
            r["outcome"] = f"DATA_MISSING (error: {type(exc).__name__})"
    watch = [r for r in found if r.get("outcome") == "WATCH"]
    enrich_trends(watch, by_t, st, today, cfg, deps)  # after WATCH is decided: never a gate
    watch.sort(key=_rank)
    alerts = []
    for r in watch:
        b = r.get("layer_b") or {}
        # Layer B finalists are corroborated by >= min_sources free sources already; Layer A
        # stockouts need social confirmation (or no social data) before a push.
        confirmed = ((r.get("layer_c") or {}).get("status") in (social.CONFIRMED, social.DATA_MISSING)
                     or len(b.get("hits") or []) >= int(b.get("min_sources") or 2))
        new = not state.is_active_watch(st, r["ticker"])
        r["alert"] = bool(confirmed and new)
        r["alert_skip"] = None if r["alert"] else ("already alerted (active WATCH)" if not new
                                                   else "social UNCONFIRMED: watching, not pushed")
        state.upsert_watch(st, r["ticker"], today, r["discovery"], r["detail"], r["alert"])
        if r["alert"]:
            r["pre_earnings"] = timing.pre_earnings(timing.days_until(r.get("earnings"), today))
            r["squeeze"] = squeeze.check(r["ticker"])  # multiplier tag, never a gate
            alerts.append(r)
    rows = []
    st["runs"] = {"last": now.isoformat(timespec="seconds"), "dry_run": bool(dry_run)}
    if not dry_run:
        # SerpApi wrote its credit counter to the same file during this run: keep the on-disk
        # value, never the stale copy loaded at the start (that would reset the monthly cap).
        on_disk = state.load(sp).get("serpapi")
        if on_disk:
            st["serpapi"] = on_disk
        state.save(st, sp)
        lp = ledger_paths or (ledger.CSV_PATH, ledger.JSONL_PATH)
        at = now.astimezone(timezone.utc).isoformat(timespec="minutes")
        rows = ledger.append([{**ledger_hit(r), "alert_utc": at} for r in alerts], today, settings()["markers"]["ledger_cooldown_days"],
                             {r["ticker"] for r in alerts}, lp[0], lp[1])
    return {"records": records, "watch": watch, "alerts": alerts, "ledger_rows": rows, "pruned": pruned,
            "sources_ok": sum(r.get("sources_ok", 0) for r in records), "fx": fx,
            "serpapi_month": state.serpapi_usage(st)}


def ledger_hit(r: dict) -> dict:
    e, s, rv = r.get("earnings") or {}, r.get("sizing") or {}, r.get("revenue") or {}
    pv = ((r.get("lag") or {}).get("price_volume") or {})
    return {"ticker": r["ticker"], "phrase": f"{r['discovery']}: {r['detail']}"[:160],
            "confidence": (r.get("layer_c") or {}).get("status"), "alias": r["name"], "posts": None,
            "communities": [], "markers": [], "sources": [r["discovery"]], "entry_price": pv.get("price"),
            "move_30d_pct": pv.get("move_30d_pct"), "flags": [], "layer": r["discovery"],
            "revenue_band": rv.get("band"), "revenue_source": rv.get("source"),
            "next_earnings": e.get("earnings_utc") or e.get("status"), "t48_exit": e.get("t48_exit_utc") or "DATA_MISSING",
            "target_shares": s.get("shares"), "quote_currency": s.get("quoted_in"),
            "squeeze": squeeze.ledger_value(r.get("squeeze"))}


def trends_line(t: dict | None) -> str:
    if not t:
        return "not run"
    if t.get("status") in (search.SIGNAL, search.WEAK):
        return f"{t['status']} x{t.get('ratio')} ('{t.get('term')}', 7 days)"
    return f"{t.get('status')} ({t.get('reason')})"


def alert_text(r: dict) -> tuple[str, str]:
    e, s, rv = r.get("earnings") or {}, r.get("sizing") or {}, r.get("revenue") or {}
    rev = f"{rv.get('band')} ({rv.get('source')}" + (f", ${rv['value_usd'] / 1e6:,.0f}M TTM" if rv.get("value_usd") else "") + ")"
    ern = (f"{e['earnings_utc'][:16]}Z, T-48h exit {e['t48_exit_utc'][:16]}Z" + (" (rolled back from weekend)" if e.get("rolled_from_weekend") else "")) \
        if e.get("status") == "OK" else f"DATA_MISSING ({e.get('reason')})"
    size = (f"{s['shares']} shares @ {s['price']} {s['currency']}"
            + (f" (quoted {s['quoted_in']})" if s.get("quoted_in") != s.get("currency") else "") + f" · {s['note']}") \
        if s.get("status") == "OK" else f"DATA_MISSING ({s.get('reason')})"
    pe = r.get("pre_earnings") or {}
    title = (f"{timing.PREFIX[timing.COMMERCE]} WATCH {r['ticker']}: {r['discovery']}" + (f" · {pe['timing']}" if pe.get("timing") else "")
             + squeeze.suffix(r.get("squeeze")))
    body = "\n".join([f"{r['name']} ({r['ticker']}) · layer {r['discovery']}", f"Signal: {r['detail']}",
                      f"Revenue impact: {rev}", f"Next earnings: {ern}"
                      + (f" · {pe['timing']}" if pe.get("timing") else
                         f" ({pe['days_to_earnings']}d away)" if pe.get("days_to_earnings") is not None else ""),
                      f"Target size: {size}",
                      f"Social: {(r.get('layer_c') or {}).get('status')} · lag gate {r['lag']['status']}",
                      f"Trends (enrichment): {trends_line(r.get('trends'))}"]
                     + ([squeeze.line(r["squeeze"])] if r.get("squeeze") else []))
    return title, body
