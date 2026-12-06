"""Exit monitor for positions you hold (watchlist.json at the repo root).

Fires, once per event (state kept in data/monitor_state.json):
  SELL_SIGNAL         information parity reached / trend exhaustion / resale collapse
  STOP_WARNING        price <= entry - 15%
  STOP_LOSS           price <= entry - 20% (urgent)
  TRIM                price >= entry + 40%: sell 50% once; the remaining fraction is kept in state
  EXIT_T48            earnings within 48h AND (weak revenue / turnaround thesis OR market cap < $100M): full exit
  PRE_EARNINGS_ALERT  earnings within 48h, healthy revenue: reminder only, no exit
  POST_EARNINGS_EXIT  earnings-day reminder (name kept for compatibility; not an exit order)
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Any

from .config import DATA_DIR, ROOT, settings
from .context import Context, short_company
from .gates import financial_mentions, parity_broken
from .models import DATA_UNAVAILABLE_RETRY
from .sources import ebay, fundamentals, fundcache, retail, trends
from .sources.ratelimit import RateLimited

log = logging.getLogger(__name__)

WATCHLIST = ROOT / "watchlist.json"
STATE = DATA_DIR / "monitor_state.json"

SELL = "SELL_SIGNAL"
PRE = "PRE_EARNINGS_ALERT"
POST = "POST_EARNINGS_EXIT"
STOP_WARN = "STOP_WARNING"
STOP_LOSS = "STOP_LOSS"
TRIM = "TRIM"
EXIT_T48 = "EXIT_T48"
URGENT = {SELL, STOP_LOSS, EXIT_T48}


# ---------------------------------------------------------------------------
# watchlist.json I/O (also used by the UI and the "track position" workflow)
# ---------------------------------------------------------------------------
def load_positions(path: Path = WATCHLIST) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("positions", [])


def save_positions(positions: list[dict], path: Path = WATCHLIST) -> None:
    path.write_text(json.dumps({"positions": positions}, indent=2) + "\n", encoding="utf-8")


def upsert_position(pos: dict, path: Path = WATCHLIST) -> list[dict]:
    positions = [p for p in load_positions(path)
                 if not (p["ticker"].upper() == pos["ticker"].upper() and p["product"] == pos["product"])]
    positions.append(pos)
    save_positions(positions, path)
    return positions


def remove_position(ticker: str, product: str | None = None, path: Path = WATCHLIST) -> list[dict]:
    positions = [p for p in load_positions(path)
                 if not (p["ticker"].upper() == ticker.upper() and (product is None or p["product"] == product))]
    save_positions(positions, path)
    return positions


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------
def exhaustion_drop(series: list[tuple[date, float]], since: date, window: int = 14) -> dict | None:
    """Drop of the latest 14-day average vs. the highest 14-day average since `since`."""
    pts = sorted(series)
    vals = [v for _, v in pts]
    if len(vals) < window * 2:
        return None
    rolling = [(pts[i][0], mean(vals[i - window + 1:i + 1])) for i in range(window - 1, len(vals))]
    eligible = [r for r in rolling if r[0] >= since] or rolling
    peak_day, peak = max(eligible, key=lambda r: r[1])
    current = rolling[-1][1]
    if peak <= 0:
        return None
    return {"peak_14d_avg": round(peak, 2), "peak_date": peak_day.isoformat(),
            "current_14d_avg": round(current, 2), "drop_pct": round((peak - current) / peak * 100, 1)}


def earnings_event(next_earn: date | None, today: date) -> str | None:
    if not next_earn:
        return None
    days = (next_earn - today).days
    if days == 0:
        return POST
    if 1 <= days <= 2:
        return PRE
    return None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def weak_revenue(pos: dict, revenue_yoy_pct: float | None) -> bool:
    """Turnaround thesis: flagged on the position, or revenue not growing year on year."""
    return pos.get("thesis") == "turnaround" or (revenue_yoy_pct is not None and revenue_yoy_pct <= 0)


def t48_reasons(pos: dict, revenue_yoy_pct: float | None, market_cap: float | None, cfg: dict) -> list[str]:
    """Pure: why a position must be fully exited 48h before earnings (empty = hold through).
    Weak-revenue turnarounds, and micro-caps under `t48_exit_max_market_cap` (dilution risk)."""
    out = []
    if weak_revenue(pos, revenue_yoy_pct):
        out.append("weak-revenue turnaround")
    cap_limit = cfg.get("t48_exit_max_market_cap")
    if cap_limit and market_cap is not None and market_cap < cap_limit:
        out.append(f"micro-cap under ${cap_limit / 1e6:.0f}M (dilution risk)")
    return out


def position_rules(gain_pct: float | None, days_to_earnings: int | None, weak_rev: bool, held: dict,
                   cfg: dict, t48_reason: str = "weak-revenue turnaround") -> tuple[list[tuple[str, str, str]], dict]:
    """Pure: price and earnings exit rules for one position.

    `held` is the persisted partial-exit state ({"remaining": 1.0} = full position). It is never
    mutated. Returns ([(type, key, message)], new_state).
    """
    state = {"remaining": 1.0, **(held or {})}
    events: list[tuple[str, str, str]] = []
    if gain_pct is not None:
        if gain_pct <= cfg["stop_loss_pct"]:
            events.append((STOP_LOSS, f"stop:{cfg['stop_loss_pct']}",
                           f"Stop loss: {gain_pct:+.1f}% vs entry (limit {cfg['stop_loss_pct']}%). "
                           f"Exit the remaining {state['remaining']:.0%}."))
        elif gain_pct <= cfg["stop_warn_pct"]:
            events.append((STOP_WARN, f"stop:{cfg['stop_warn_pct']}",
                           f"Stop warning: {gain_pct:+.1f}% vs entry. The stop loss triggers at "
                           f"{cfg['stop_loss_pct']}%."))
        if gain_pct >= cfg["trim_gain_pct"] and not state.get("trimmed"):
            frac = float(cfg["trim_fraction"])
            remaining = round(state["remaining"] * (1 - frac), 4)
            state = {**state, "trimmed": True, "trim_gain_pct": gain_pct, "remaining": remaining}
            events.append((TRIM, "trim", f"Trim: {gain_pct:+.1f}% vs entry (target +{cfg['trim_gain_pct']}%). "
                           f"Sell {frac:.0%} of the position; {remaining:.0%} stays on."))
    if days_to_earnings is not None:
        if 1 <= days_to_earnings <= 2:
            if weak_rev or not cfg.get("t48_exit_weak_revenue_only", True):
                events.append((EXIT_T48, "t48", f"Earnings within 48h ({t48_reason}): exit the full remaining "
                               "position before the print."))
            else:
                events.append((PRE, "pre", "Earnings within 48h. Revenue is growing and the company is above the "
                               "micro-cap line, so there is no forced exit: hold unless another exit rule fires."))
        elif days_to_earnings == 0:
            events.append((POST, "post", "Earnings today. Reminder only: review the print against the thesis."))
    return events, state


def check_position(pos: dict, ctx: Context | None = None, held: dict | None = None) -> dict[str, Any]:
    cfg = settings()["exit"]
    ctx = ctx or Context()
    today = ctx.day
    ticker, product = pos["ticker"].upper(), pos["product"]
    entry_date = date.fromisoformat(pos.get("entry_date") or today.isoformat())
    entry_price = float(pos["entry_price"])
    snap = ctx.snapshot(ticker)
    company = short_company(snap.get("name"))
    px = fundamentals.close_on_or_before(ticker, today)
    price = px[1] if px else None
    gain = round((price / entry_price - 1) * 100, 1) if price else None
    out: dict[str, Any] = {"ticker": ticker, "product": product, "price": round(price, 2) if price else None,
                           "entry_price": entry_price, "gain_pct": gain, "events": []}

    def fire(kind: str, key: str, message: str, evidence: Any = None):
        out["events"].append({"type": kind, "key": key, "message": message, "evidence": evidence})

    # 1. Information parity reached
    lookback = max(cfg["parity_min_lookback_days"], (today - entry_date).days + 1)
    fm = financial_mentions(product, ticker, company, ctx, days=lookback)
    out["financial_mentions"] = (fm["mainstream_stories"] + len(fm["analyst_notes"])) if fm else None
    if fm and parity_broken(fm, cfg["parity_min_outlets"], cfg["parity_min_analyst_notes"]):
        fire(SELL, "parity", f"Information parity reached: {fm['mainstream_stories']} mainstream financial "
             f"story(ies), {len(fm['analyst_notes'])} analyst note(s) now link {product} to {ticker}.",
             (fm["outlet_articles"] + fm["analyst_notes"])[:5])

    # 2a. Trend exhaustion (search). A 429 just means "check again next run".
    for geo in settings()["velocity"]["geos"]:
        try:
            series = trends.interest_series(product, geo, end=today, days=120)
        except RateLimited:
            out[f"trend_{geo}"] = DATA_UNAVAILABLE_RETRY
            continue
        if not series:
            continue
        ex = exhaustion_drop(series, since=entry_date - timedelta(days=30))
        out[f"trend_{geo}"] = ex
        if ex and ex["drop_pct"] > cfg["trend_drop_pct"]:
            fire(SELL, f"exhaustion:{geo}", f"Demand fading: {geo} 14-day search average is down "
                 f"{ex['drop_pct']}% from its {ex['peak_date']} peak.", ex)
            break

    # 2b. Resale collapse + inventory back
    msrp = pos.get("msrp")
    if msrp:
        rm = ebay.resale_markup(product, float(msrp))
        out["resale"] = rm
        urls = pos.get("retailer_urls") or []
        pages = [retail.availability(u) for u in urls]
        out["retailer_pages"] = pages
        restocked = bool(pages) and all(p["status"] == "in_stock" for p in pages)
        if rm and rm.get("median_price") is not None and rm["median_price"] <= float(msrp) and restocked:
            fire(SELL, "resale_collapse", f"Resale ${rm['median_price']} is at/below ${msrp} MSRP and "
                 "retailers are back in stock.", {"resale": rm, "pages": pages})

    # 3. Stops / trim / earnings. The earnings date is fetched live: T-48h timing matters more
    #    than the weekly cache. Revenue (weak-turnaround test) comes from the weekly cache.
    nxt = fundamentals.next_earnings(ticker, today - timedelta(days=1))
    out["next_earnings"] = nxt.isoformat() if nxt else None
    fc = fundcache.get(ticker) or {}
    rev = fc.get("revenue_yoy_pct")
    out["revenue_yoy_pct"] = rev
    out["market_cap"] = fc.get("market_cap")
    out["weak_revenue"] = weak_revenue(pos, rev)
    reasons = t48_reasons(pos, rev, out["market_cap"], cfg)
    out["t48_exit_reasons"] = reasons
    events, new_state = position_rules(gain, (nxt - today).days if nxt else None, bool(reasons),
                                       held or {}, cfg, t48_reason=" + ".join(reasons) or "n/a")
    for kind, key, message in events:
        fire(kind, f"{key}:{nxt}" if kind in (PRE, POST, EXIT_T48) else key, f"{ticker}: {message}")
    out["position_state"] = new_state
    out["remaining_fraction"] = new_state["remaining"]
    return out


def migrate_state(v: dict) -> dict:
    """Old monitor_state.json entries were a flat {event_key: date} map."""
    if isinstance(v, dict) and "events" in v and "position" in v:
        return v
    return {"events": dict(v or {}), "position": {"remaining": 1.0}}


def run_monitor(positions: list[dict] | None = None, persist: bool = True) -> tuple[list[dict], list[dict]]:
    """Returns (all position reports, NEW events not alerted before). persist=False (dry run)
    leaves data/monitor_state.json untouched."""
    positions = load_positions() if positions is None else positions
    raw = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    state = {k: migrate_state(v) for k, v in raw.items()}
    reports, new_events = [], []
    for pos in positions:
        pkey = f"{pos['ticker'].upper()}|{pos['product']}"
        entry = state.setdefault(pkey, {"events": {}, "position": {"remaining": 1.0}})
        try:
            rep = check_position(pos, held=entry["position"])
            entry["position"] = rep["position_state"]
        except Exception as exc:
            log.exception("monitor failed for %s", pos)
            rep = {"ticker": pos.get("ticker"), "product": pos.get("product"), "error": str(exc), "events": []}
        reports.append(rep)
        seen = entry["events"]
        for e in rep["events"]:
            if e["key"] not in seen:
                seen[e["key"]] = datetime.now(timezone.utc).date().isoformat()
                new_events.append({**e, "ticker": rep["ticker"], "product": rep["product"],
                                   "price": rep.get("price"), "gain_pct": rep.get("gain_pct")})
    # forget state for positions no longer held
    held = {f"{p['ticker'].upper()}|{p['product']}" for p in positions}
    state = {k: v for k, v in state.items() if k in held}
    if persist:
        from .state import atomic_write_text
        atomic_write_text(STATE, json.dumps(state, indent=2) + "\n")
    return reports, new_events
