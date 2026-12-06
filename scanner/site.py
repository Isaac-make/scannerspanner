"""Builds data/site.json: one small file the GitHub Pages dashboard (index.html) reads.

Pages has no directory listings, so every scan / lookup / backtest refreshes this
index from the files already written under data/.
"""
from __future__ import annotations

import csv
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from .config import DATA_DIR, ROOT, settings

log = logging.getLogger(__name__)

SITE = DATA_DIR / "site.json"
KEEP_METRICS = ("price", "market_cap_fmt", "surge_pct", "next_earnings", "scarcity_proof", "mass_market_proof",
                "financial_news_mentions", "revenue_yoy_pct", "breakout_geos", "return_30d_pct", "msrp_source")


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("site: skipping %s (%s)", path.name, exc)
        return None


def compact(ev: dict) -> dict:
    """Keep what the page shows; drop bulky raw evidence."""
    cand, gates = ev.get("candidate", {}), ev.get("gates", [])
    first = next((g["name"] for g in gates if g["status"] != "PASS"), None)
    return {
        "verdict": ev.get("verdict"), "as_of": ev.get("as_of"), "flags": ev.get("flags", []),
        "ticker": cand.get("ticker"), "product": cand.get("product"), "company": cand.get("company"),
        "origin": cand.get("origin"), "msrp": cand.get("msrp"),
        "metrics": {k: ev.get("metrics", {}).get(k) for k in KEEP_METRICS},
        "gates": [{"name": g["name"], "status": g["status"], "summary": g["summary"]} for g in gates],
        "first_issue": first,
    }


def _logged(kind: str, limit: int = 40) -> list[dict]:
    out = []
    for p in sorted((DATA_DIR / f"{kind}s").glob("*.json"), reverse=True)[:limit]:
        d = _read(p)
        if d:
            out.append({"file": f"{kind}s/{p.name}", "timestamp": d.get("timestamp"), **compact(d),
                        "forward": d.get("forward")})
    return out


def build() -> Path:
    runs = sorted((DATA_DIR / "runs").glob("*.json"), reverse=True)
    history, latest = [], None
    for i, p in enumerate(runs[:60]):
        d = _read(p)
        if not d:
            continue
        evs = d.get("evaluations", [])
        verdicts = [e.get("verdict") for e in evs]
        if d.get("mode") == "markers":  # marker-first run
            hits = d.get("hits") or []
            row = {"candidates": len(hits), "top_score": None,
                   "alerts": sum(h.get("confidence") == "high" and "NO_PRICE_DATA" not in (h.get("flags") or [])
                                 for h in hits),
                   "late": 0,
                   "retry": sum(v.get("status") == "DATA_MISSING"
                                for v in ((d.get("meta") or {}).get("source_status") or {}).values())}
        elif d.get("mode") == "rank":  # retired tag-ranker run (kept so old history still renders)
            ranked = d.get("ranked") or []
            row = {"candidates": len(d.get("scored", [])), "top_score": ranked[0]["score"] if ranked else None,
                   "alerts": None, "late": sum("LATE" in (r.get("flags") or []) for r in ranked),
                   "retry": None}
        else:  # older 9-gate screener run
            row = {"candidates": len(evs), "top_score": None,
                   "alerts": sum(v in ("UNDENIABLE", "CONTRARIAN_TURNAROUND") for v in verdicts),
                   "late": verdicts.count("LATE_ENTRY"), "retry": verdicts.count("DATA_UNAVAILABLE_RETRY")}
        history.append({"date": p.stem, "timestamp": d.get("timestamp"), "mode": d.get("mode", "gates"), **row,
                        "exit_events": len(d.get("exit_events", [])),
                        "runtime_sec": (d.get("meta") or {}).get("runtime_sec")})
        if latest is None:
            latest = {"date": p.stem, "timestamp": d.get("timestamp"), "mode": d.get("mode", "gates"),
                      "meta": d.get("meta", {}), "evaluations": [compact(e) for e in evs],
                      "hits": d.get("hits", []), "dropped_low": (d.get("dropped_low") or [])[:20],
                      "unmatched_top": (d.get("unmatched_top") or [])[:20],
                      "positions": d.get("positions", []), "exit_events": d.get("exit_events", [])}

    signals = []
    if (DATA_DIR / "signals.csv").exists():
        with open(DATA_DIR / "signals.csv", encoding="utf-8") as f:
            signals = list(csv.DictReader(f))[-100:][::-1]

    wl = ROOT / "watchlist.json"
    positions = (_read(wl) or {}).get("positions", []) if wl.exists() else []
    reports = {r.get("ticker"): r for r in (latest or {}).get("positions", [])}
    for pos in positions:
        pos["latest"] = reports.get(pos["ticker"])

    universe = DATA_DIR / "cache" / "universe.json"
    uni = _read(universe) if universe.exists() else None

    cfg = settings()
    m, v, ip = cfg["materiality"], cfg["velocity"], cfg["information_parity"]
    data = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "rules": {"cap_min": m["min_market_cap"], "cap_max": m["max_market_cap"],
                  "earnings_min": m["earnings_min_days"], "earnings_max": m["earnings_max_days"],
                  "surge_min": v["surge_min_pct"], "geos": v["geos"], "require_all_geos": v["require_all_geos"],
                  "resale_min": cfg["scarcity"]["min_resale_markup_pct"],
                  "parity_articles": ip["disqualify_at_articles"],
                  "max_30d_gain": cfg["price_guardrail"]["max_30d_gain_pct"],
                  "exit_trim": cfg["exit"]["trim_gain_pct"], "exit_trim_fraction": cfg["exit"]["trim_fraction"],
                  "exit_stop_warn": cfg["exit"]["stop_warn_pct"], "exit_stop_loss": cfg["exit"]["stop_loss_pct"],
                  "exit_trend_drop": cfg["exit"]["trend_drop_pct"],
                  "markers": cfg["markers"],
                  "peak_days": v["max_peak_age_days"], "plateau_days": v["plateau_max_peak_age_days"],
                  "plateau_lift": v["plateau_min_window_lift_pct"],
                  "serpapi_per_run": cfg["serpapi"]["max_calls_per_run"]},
        "serpapi": _serpapi_usage(),
        "universe": {"built": uni.get("built"), "count": uni.get("count"),
                     "by_region": _regions(uni.get("stocks", []))} if uni else None,
        "latest": latest, "history": history, "signals": signals, "positions": positions,
        "backtests": _logged("backtest"), "lookups": _logged("lookup"), "ledger": _ledger(),
    }
    SITE.parent.mkdir(parents=True, exist_ok=True)
    SITE.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    return SITE


def _ledger(limit: int = 200) -> dict:
    """Paper ledger rows (newest first) with 30/60/90-day forward results when the review exists."""
    from . import ledger
    review = _read(ledger.REVIEW_PATH) if ledger.REVIEW_PATH.exists() else None
    rows = (review or {}).get("rows") or ledger.read()
    return {"rows": rows[-limit:][::-1], "summary": (review or {}).get("summary"),
            "as_of": (review or {}).get("as_of"), "total": len(rows)}


def _serpapi_usage() -> dict:
    from .sources import serpapi
    u = serpapi.usage()
    return {"month": u["month"], "calls": u["calls"], "monthly_cap": settings()["serpapi"]["max_calls_per_month"]}


def _regions(stocks: list[dict]) -> dict:
    out: dict[str, int] = {}
    for s in stocks:
        out[s.get("region", "?")] = out.get(s.get("region", "?"), 0) + 1
    return out


def safe_build() -> None:
    """Never let the dashboard index break a scan."""
    try:
        build()
    except Exception:
        log.exception("site.json build failed")
