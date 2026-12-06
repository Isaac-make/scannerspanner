"""Commerce-first discovery ladder for every company in config/universe.yaml.

Per ticker (never dropped silently: every ticker ends with a recorded outcome):
  Layer A  channel SHOPIFY -> storefront stockouts (DTC_STOCKOUT). Store unreadable ->
           INVENTORY_UNAVAILABLE, and the ticker is routed to Layer B.
  Layer B  WHOLESALE_ONLY (or routed) -> autocomplete pre-screen -> SerpApi 7-day trends
           (SEARCH_SURGE). Before a credit is spent, each autocomplete hit takes the free checks
           (muted 30-day price/volume, then revenue scale); a fail is rejected on the spot
           with no credit spent and never sits in the retry queue. Credits (<= 3/run) go to
           the survivors, least recently checked first.
  Layer C  radar for INVENTORY_UNAVAILABLE names when SerpApi can't be spent (SPILLOVER),
           and confirmation of every WATCH finalist (recalls / delays / discontinued discard).
Finalists pass the Wall Street lag gate (muted price/volume, then thin news) and the revenue
scale gate, get an earnings countdown and a target size, and become WATCH entries in
data/state.json. A push goes out once per WATCH entry (14-day TTL); new entries are logged to
the paper ledger. Dry run: same scan, nothing written, nothing sent, no SerpApi credit spent.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from .. import ledger, state
from ..config import settings
from . import earnings, lag, search, sec_revenue, shopify, sizing, social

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
    prescreen: Callable = search.prescreen_company  # Layer B free pass (autocomplete)
    trends: Callable = search.trends_check           # Layer B paid pass (SerpApi, budgeted)
    layer_c: Callable = social.layer_c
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
    b = deps.prescreen(co, cfg["search"])
    rec["layer_b"] = b
    rec["routed_from_a"] = routed_from_a
    if (b.get("prescreen") or {}).get("status") not in (None, search.DATA_MISSING):
        rec["sources_ok"] += 1
    if b["status"] == search.SIGNAL:
        rec["pending_trends"] = True  # credits are allocated across all pre-screen hits in scan()
        return rec
    rec["outcome"] = (shopify.INVENTORY_UNAVAILABLE + " -> " if routed_from_a else "") + f"SEARCH {b['status']}"
    return rec


def resolve_trends(rec: dict, co: dict, st: dict, today: date, cfg: dict, deps: Deps) -> dict:
    """Layer B paid pass for one pre-screen hit, then the Layer C radar if no credit was left."""
    b = rec["layer_b"]
    tr = deps.trends(co, b["term"], cfg["search"])
    b.update({"status": tr["status"], "trends": tr.get("trends"), "reason": tr.get("reason")})
    if tr.get("spent"):
        st.setdefault("trends_checked", {})[co["ticker"]] = today.isoformat()
    if tr["status"] == search.SIGNAL:
        rec["discovery"] = SEARCH_SURGE
        rec["detail"] = f"'{b['term']}' {b['geo']} 7-day trends x{tr['trends']['ratio']}; autocomplete: "             + "; ".join(b["prescreen"]["matched"][:2])
        return rec
    if rec.get("routed_from_a") and tr["status"] == search.SKIPPED:
        # SerpApi budget gone (or dry run): social spillover is the secondary radar.
        c = deps.layer_c(co, cfg["social"])
        rec["layer_c"] = c
        if c["status"] != social.DATA_MISSING:
            rec["sources_ok"] += 1
        if c["status"] == social.CONFIRMED:
            rec["discovery"] = SPILLOVER
            rec["detail"] = f"{c['positive_authors']} independent buyers/restock posts about {c['brand']}"
            return rec
    rec["outcome"] = (shopify.INVENTORY_UNAVAILABLE + " -> " if rec.get("routed_from_a") else "") + f"SEARCH {tr['status']}"
    return rec


def revenue_scale(co: dict, today: date, cfg: dict, deps: Deps, fx: tuple[float, str]) -> dict:
    rv = deps.revenue(co, today, int(cfg["revenue"]["max_age_days"]))
    usd = rv["value"] * (fx[0] if rv.get("currency") == "GBP" else 1.0) if rv.get("value") else None
    if rv.get("value") and rv.get("currency") not in ("USD", "GBP"):
        usd = None  # no FX path: band unknown rather than wrong
    return {**rv, "value_usd": usd, "band": sec_revenue.band(usd, cfg["revenue"]["bands"])}


def precheck(rec: dict, co: dict, pv: dict, today: date, cfg: dict, deps: Deps, fx: tuple[float, str]) -> bool:
    """Zero-cost gates for an autocomplete hit BEFORE a SerpApi Trends credit is spent.
    True = still eligible for a credit. A price that already ran (or a volume spike) or a
    company too large to move is rejected now: no credit, no retry queue. Missing price or
    revenue data is not a rejection (it stays eligible, flagged DATA_MISSING)."""
    lc = cfg["lag"]
    m = lag.muted(pv, lc["max_move_30d_pct"], lc["max_volume_ratio"])
    rec["lag_precheck"] = {"status": m["status"], "price_volume": pv, "news": None, "reason": m.get("reason")}
    b = rec["layer_b"]
    if m["status"] == lag.FAIL:
        rec["lag"] = dict(rec["lag_precheck"])
        b.update({"status": NOT_SPENT, "reason": f"rejected before Trends: {m['reason']}"})
        rec["outcome"] = f"REJECTED_LAG: {m['reason']} (checked before Trends; no credit spent)"
        return False
    rec["revenue"] = revenue_scale(co, today, cfg, deps, fx)
    if rec["revenue"]["band"] == "TOO_LARGE":
        b.update({"status": NOT_SPENT, "reason": "rejected before Trends: revenue too large"})
        rec["outcome"] = (f"REJECTED_SCALE: trailing revenue ${rec['revenue']['value_usd'] / 1e9:.1f}B too large to move "
                          "(checked before Trends; no credit spent)")
        return False
    return True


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
    if rec["discovery"] != SPILLOVER:  # SPILLOVER names were found by Layer C already
        rec["layer_c"] = deps.layer_c(co, cfg["social"])
    c = rec["layer_c"]
    if c["status"] == social.NEGATIVE:
        rec["outcome"] = "REJECTED_SOCIAL: recall / delay / discontinued chatter"
        return rec
    if not rec.get("revenue"):  # already fetched by precheck() for search hits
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
    records = []
    for co in companies:
        if deps.clock() > deadline:
            records.append({"ticker": co["ticker"], "name": co["name"], "channel": co.get("channel"),
                            "discovery": None, "sources_ok": 0, "outcome": NOT_CHECKED + " (time budget)"})
            continue
        try:
            records.append(discover(co, st, today, cfg, deps))
        except Exception as exc:  # one bad ticker never aborts the scan
            log.exception("discovery failed for %s", co["ticker"])
            records.append({"ticker": co["ticker"], "name": co["name"], "channel": co.get("channel"),
                            "discovery": None, "sources_ok": 0, "outcome": f"DATA_MISSING (error: {type(exc).__name__})"})
    by_t = {c["ticker"]: c for c in companies}
    # SerpApi credits go to pre-screen hits least recently checked first, so a ticker early in
    # universe.yaml can't take all 3 credits every day.
    checked = st.setdefault("trends_checked", {})
    for k in [k for k in checked if k not in by_t]:
        del checked[k]  # bounded: only tickers still in the universe
    pending = [r for r in records if r.get("pending_trends")]
    # Prices (one batched download) and FX are needed for the free pre-checks AND for finalists.
    need = [r for r in records if r.get("pending_trends") or r.get("discovery")]
    fx = (sizing.gbpusd(deps.gbpusd, cfg["sizing"]["fallback_gbpusd"]) if need
          else (cfg["sizing"]["fallback_gbpusd"], "CONFIG_FALLBACK"))
    mk = deps.market([r["ticker"] for r in need], today) if need else {}
    eligible = []
    for r in pending:  # free checks first: a stock that already ran never costs a credit
        try:
            if precheck(r, by_t[r["ticker"]], lag.price_volume(mk.get(r["ticker"]) or [], today), today, cfg, deps, fx):
                eligible.append(r)
            else:
                r.pop("pending_trends", None)
        except Exception as exc:
            log.exception("precheck failed for %s", r["ticker"])
            eligible.append(r)  # a failed free check never blocks the paid one
    eligible.sort(key=lambda r: (checked.get(r["ticker"], ""), r["ticker"]))  # least recently checked first
    for r in eligible:
        try:
            resolve_trends(r, by_t[r["ticker"]], st, today, cfg, deps)
        except Exception as exc:
            log.exception("trends failed for %s", r["ticker"])
            r["outcome"] = f"DATA_MISSING (error: {type(exc).__name__})"
        r.pop("pending_trends", None)
    found = [r for r in records if r.get("discovery")]
    for r in found:
        try:
            finalize(r, by_t[r["ticker"]], lag.price_volume(mk.get(r["ticker"]) or [], today), today, now, cfg, deps, fx)
        except Exception as exc:
            log.exception("finalize failed for %s", r["ticker"])
            r["outcome"] = f"DATA_MISSING (error: {type(exc).__name__})"
    watch = [r for r in found if r.get("outcome") == "WATCH"]
    alerts = []
    for r in watch:
        confirmed = (r.get("layer_c") or {}).get("status") in (social.CONFIRMED, social.DATA_MISSING)
        new = not state.is_active_watch(st, r["ticker"])
        r["alert"] = bool(confirmed and new)
        r["alert_skip"] = None if r["alert"] else ("already alerted (active WATCH)" if not new
                                                   else "social UNCONFIRMED: watching, not pushed")
        state.upsert_watch(st, r["ticker"], today, r["discovery"], r["detail"], r["alert"])
        if r["alert"]:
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
        rows = ledger.append([ledger_hit(r) for r in alerts], today, settings()["markers"]["ledger_cooldown_days"],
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
            "target_shares": s.get("shares"), "quote_currency": s.get("quoted_in")}


def alert_text(r: dict) -> tuple[str, str]:
    e, s, rv = r.get("earnings") or {}, r.get("sizing") or {}, r.get("revenue") or {}
    rev = f"{rv.get('band')} ({rv.get('source')}" + (f", ${rv['value_usd'] / 1e6:,.0f}M TTM" if rv.get("value_usd") else "") + ")"
    ern = (f"{e['earnings_utc'][:16]}Z, T-48h exit {e['t48_exit_utc'][:16]}Z" + (" (rolled back from weekend)" if e.get("rolled_from_weekend") else "")) \
        if e.get("status") == "OK" else f"DATA_MISSING ({e.get('reason')})"
    size = (f"{s['shares']} shares @ {s['price']} {s['currency']}"
            + (f" (quoted {s['quoted_in']})" if s.get("quoted_in") != s.get("currency") else "") + f" · {s['note']}") \
        if s.get("status") == "OK" else f"DATA_MISSING ({s.get('reason')})"
    title = f"WATCH {r['ticker']}: {r['discovery']}"
    body = "\n".join([f"{r['name']} ({r['ticker']}) · layer {r['discovery']}", f"Signal: {r['detail']}",
                      f"Revenue impact: {rev}", f"Next earnings: {ern}", f"Target size: {size}",
                      f"Social: {(r.get('layer_c') or {}).get('status')} · lag gate {r['lag']['status']}"])
    return title, body
