"""Manual verifier: one tag + one ticker -> one evidence dossier.

  python -m scanner verify --tag "Halo Glow" --ticker ELF
  (GitHub: Actions -> Verify tag -> Run workflow)

The dossier collects, live and in one place:
  * the tag mapping from config/tags.yaml (or a note that the pair is not mapped yet)
  * the ranker's anomaly score with every source and its status (SIGNAL / WEAK / DATA_MISSING)
  * live fundamentals (and a refreshed weekly-cache entry)
  * the earnings date, flagged PROVISIONAL_CHECK_IR when yfinance puts it near 14 days out
    (yfinance often shows estimates, and 14 days is where the catalyst window starts)
  * the 30-day price move and LATE flag
  * the full gate-by-gate check from the original screener, as extra evidence
Saved to data/dossiers/<date>-<tag>-<ticker>.json and .md.
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

from . import rank, tags as tagmod
from .config import DATA_DIR, settings
from .context import Context
from .sources import fundamentals, fundcache, serpapi

PROVISIONAL = "PROVISIONAL_CHECK_IR"
DOSSIERS = DATA_DIR / "dossiers"


def earnings_check(next_earn: Optional[date], today: date, center: int = 14, band: int = 4,
                   source: str = "yfinance") -> dict:
    """Pure: days to earnings, flagged when a yfinance date sits within `band` days of `center`."""
    if next_earn is None:
        return {"date": None, "days": None, "source": source, "flag": None,
                "note": "No upcoming earnings date found; check the company's IR page."}
    days = (next_earn - today).days
    flag = PROVISIONAL if source == "yfinance" and abs(days - center) <= band else None
    note = (f"yfinance date is {days} days out, within {band} days of the {center}-day line: "
            "confirm the date on the company's investor-relations page before acting.") if flag else None
    return {"date": next_earn.isoformat(), "days": days, "source": source, "flag": flag, "note": note}


def build(tag: str, ticker: str, ctx: Optional[Context] = None) -> dict[str, Any]:
    ctx = ctx or Context()
    ticker = ticker.upper().strip()
    today = ctx.day
    entry = tagmod.find(tag)
    mapped = bool(entry and any(t["ticker"] == ticker for t in entry["tickers"]))
    if not entry:
        entry = {"tag": tag.strip(), "type": "sku",
                 "tickers": [{"ticker": ticker, "role": "owner", "exposure": "medium"}]}
    elif not mapped:
        entry = {**entry, "tickers": [{"ticker": ticker, "role": "owner", "exposure": "medium"}]}

    # A deliberate manual check may spend SerpApi credits (still capped per run and per month).
    serpapi.set_priority(True)
    try:
        sources = {
            "google_trends": rank.search_for(entry["tag"], ctx, rank.Breaker(settings()["rank"]["trends_breaker_after"])),
            "reddit": rank.reddit_for(entry["tag"], ctx),
            "youtube": rank.youtube_for(entry["tag"], ctx),
            "retail": rank.retail_for(entry, ctx),
            "finance_press": rank.consensus_for(entry, ctx),
        }
    finally:
        serpapi.set_priority(False)
    score = rank.combine(sources, settings()["rank"]["weights"])

    snap = ctx.snapshot(ticker)
    fund = fundcache.get(ticker, force=True, fetch=lambda _t: fundcache.from_snapshot(snap))
    vc = settings()["verify"]
    earn = earnings_check(fundamentals.next_earnings(ticker, today), today,
                          vc["provisional_center_days"], vc["provisional_band_days"])
    if earn["date"] is None and fund and fund.get("next_earnings"):
        earn = earnings_check(date.fromisoformat(fund["next_earnings"]), today,
                              vc["provisional_center_days"], vc["provisional_band_days"])
    move = rank.pct_move_for(ticker, today)
    late = rank.late_flag(move, settings()["rank"]["late_move_pct"])

    from .pipeline import evaluate, resolve
    cand = resolve(entry["tag"], ticker=ticker, msrp=entry.get("msrp"), asin_us=entry.get("asin_us"),
                   retailer_urls=entry.get("retailer_urls") or None)
    ev = evaluate(cand, ctx, stop_early=False)

    flags = [f for f in (earn["flag"], rank.LATE if late else None) if f]
    if not mapped:
        flags.append("NOT_IN_TAGS_YAML")
    return {
        "generated": datetime.now(timezone.utc).isoformat(), "as_of": today.isoformat(),
        "tag": entry["tag"], "ticker": ticker, "type": entry["type"], "mapped_in_tags_yaml": mapped,
        "mapping": next((t for t in entry["tickers"] if t["ticker"] == ticker), None),
        "flags": flags, "anomaly": {**score, "sources": sources},
        "fundamentals": {"name": snap.get("name"), "price": snap.get("price"), "market_cap": snap.get("market_cap"),
                         "revenue": snap.get("revenue"), "industry": snap.get("industry"),
                         "licensing_flag": snap.get("licensing_flag")},
        "earnings": earn, "move_30d_pct": move, "late": late,
        "gates": {"verdict": ev.verdict, "flags": ev.flags,
                  "results": [{"name": g.name, "status": g.status, "summary": g.summary} for g in ev.gates]},
        "serpapi_credits_used": serpapi.run_calls(),
    }


def markdown(d: dict) -> str:
    a = d["anomaly"]
    lines = [f"## Dossier: {d['tag']} -> {d['ticker']} (as of {d['as_of']})", ""]
    if d["flags"]:
        lines += ["**Flags:** " + ", ".join(f"`{f}`" for f in d["flags"]), ""]
    lines += [f"**Anomaly score {a['score']}/100** (data coverage {a['coverage']:.0%})", "",
              "| Source | Status | Score | Detail |", "|---|---|---|---|"]
    for name, s in a["sources"].items():
        detail = s.get("reason") or ", ".join(f"{k}={v}" for k, v in s.items()
                                              if k not in ("status", "score", "reason", "geos", "top", "examples", "via"))
        lines.append(f"| {name} | {s['status']} | {s['score'] if s['score'] is not None else '-'} | {detail[:120]} |")
    e = d["earnings"]
    f = d["fundamentals"]
    lines += ["", f"- Company: {f.get('name')} · price {f.get('price')} · 30d move {d['move_30d_pct']}%"
              + (" · **LATE**" if d["late"] else ""),
              f"- Next earnings: {e['date']} ({e['days']} days, {e['source']})" + (f" · **{e['flag']}**: {e['note']}" if e["flag"] else ""),
              f"- Revenue: {(f.get('revenue') or {}).get('yoy_pct')}% YoY",
              "", f"### Gate check: {d['gates']['verdict']}", "", "| Gate | Result | Detail |", "|---|---|---|"]
    lines += [f"| {g['name']} | {g['status']} | {g['summary']} |" for g in d["gates"]["results"]]
    return "\n".join(lines) + "\n"


def save(d: dict) -> tuple[str, str]:
    from .report import slug
    DOSSIERS.mkdir(parents=True, exist_ok=True)
    stem = f"{d['as_of']}-{slug(d['tag'])}-{d['ticker'].lower()}"
    jp, mp = DOSSIERS / f"{stem}.json", DOSSIERS / f"{stem}.md"
    jp.write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
    mp.write_text(markdown(d), encoding="utf-8")
    from .site import safe_build
    safe_build()
    return str(jp), str(mp)
