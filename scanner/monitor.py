"""Exit monitor for positions you hold (watchlist.json at the repo root).

Fires, once per event (state kept in data/monitor_state.json):
  SELL_SIGNAL         information parity reached / trend exhaustion / +40% parabolic move
  PRE_EARNINGS_ALERT  earnings within 48 hours
  POST_EARNINGS_EXIT  earnings day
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
from .sources import ebay, fundamentals, retail, trends
from .sources.ratelimit import RateLimited

log = logging.getLogger(__name__)

WATCHLIST = ROOT / "watchlist.json"
STATE = DATA_DIR / "monitor_state.json"

SELL = "SELL_SIGNAL"
PRE = "PRE_EARNINGS_ALERT"
POST = "POST_EARNINGS_EXIT"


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
def check_position(pos: dict, ctx: Context | None = None) -> dict[str, Any]:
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

    # 3. Earnings window
    nxt = fundamentals.next_earnings(ticker, today - timedelta(days=1))
    out["next_earnings"] = nxt.isoformat() if nxt else None
    ev = earnings_event(nxt, today)
    if ev == PRE:
        fire(PRE, f"pre:{nxt}", f"{ticker} reports earnings {nxt} (within 48h). Decide: lock in profits "
             f"before the print? Position {gain:+.1f}%." if gain is not None else f"{ticker} reports {nxt}.")
    elif ev == POST:
        fire(POST, f"post:{nxt}", f"{ticker} reports earnings today ({nxt}). Exit reminder: the surge is "
             "now in the official numbers.")

    # 4. Parabolic move
    if gain is not None and gain >= cfg["parabolic_gain_pct"]:
        fire(SELL, "parabolic", f"Parabolic: {ticker} is {gain:+.1f}% from your ${entry_price} entry "
             f"(target +{cfg['parabolic_gain_pct']}%) with {out['financial_mentions']} financial-news mentions.")
    return out


def run_monitor(positions: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Returns (all position reports, NEW events not alerted before)."""
    positions = load_positions() if positions is None else positions
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    reports, new_events = [], []
    for pos in positions:
        try:
            rep = check_position(pos)
        except Exception as exc:
            log.exception("monitor failed for %s", pos)
            rep = {"ticker": pos.get("ticker"), "product": pos.get("product"), "error": str(exc), "events": []}
        reports.append(rep)
        pkey = f"{rep['ticker']}|{rep['product']}"
        seen = state.setdefault(pkey, {})
        for e in rep["events"]:
            if e["key"] not in seen:
                seen[e["key"]] = datetime.now(timezone.utc).date().isoformat()
                new_events.append({**e, "ticker": rep["ticker"], "product": rep["product"],
                                   "price": rep.get("price"), "gain_pct": rep.get("gain_pct")})
    # forget state for positions no longer held
    held = {f"{p['ticker'].upper()}|{p['product']}" for p in positions}
    state = {k: v for k, v in state.items() if k in held}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return reports, new_events
