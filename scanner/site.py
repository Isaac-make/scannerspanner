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
        ranked = d.get("ranked") or []
        alert_min = settings()["rank"]["alert_min_score"]
        if d.get("mode") == "rank":  # tag ranker run
            row = {"candidates": len(d.get("scored", [])), "top_score": ranked[0]["score"] if ranked else None,
                   "alerts": sum(r["score"] >= alert_min and not {"LATE", "NO_PRICE_DATA"} & set(r.get("flags") or [])
                                 for r in ranked),
                   "late": sum("LATE" in (r.get("flags") or []) for r in ranked),
                   "retry": sum(c.get("DATA_MISSING", 0) for c in ((d.get("meta") or {}).get("source_status") or {}).values())}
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
                      "ranked": [_compact_ranked(r) for r in ranked],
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
                  "rank_weights": cfg["rank"]["weights"], "rank_top_n": cfg["rank"]["top_n"],
                  "rank_late": cfg["rank"]["late_move_pct"], "rank_alert": cfg["rank"]["alert_min_score"],
                  "rank_prior_years": cfg["rank"]["seasonal_prior_years"], "rank_recent_weeks": cfg["rank"]["recent_weeks"],
                  "peak_days": v["max_peak_age_days"], "plateau_days": v["plateau_max_peak_age_days"],
                  "plateau_lift": v["plateau_min_window_lift_pct"],
                  "serpapi_per_run": cfg["serpapi"]["max_calls_per_run"]},
        "serpapi": _serpapi_usage(),
        "universe": {"built": uni.get("built"), "count": uni.get("count"),
                     "by_region": _regions(uni.get("stocks", []))} if uni else None,
        "latest": latest, "history": history, "signals": signals, "positions": positions,
        "backtests": _logged("backtest"), "lookups": _logged("lookup"), "dossiers": _dossiers(),
    }
    SITE.parent.mkdir(parents=True, exist_ok=True)
    SITE.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    return SITE


def _compact_ranked(r: dict) -> dict:
    """Ranked tag without bulky evidence (top posts, per-year series)."""
    def src(x: dict) -> dict:
        return {k: v for k, v in x.items() if k not in ("top", "examples", "geos", "via")}
    return {"rank": r.get("rank"), "tag": r["tag"], "type": r["type"], "score": r["score"], "coverage": r["coverage"],
            "flags": r.get("flags", []), "primary_ticker": r.get("primary_ticker"), "tickers": r["tickers"],
            "components": r["components"], "sources": {k: src(v) for k, v in r["sources"].items()},
            "search_geos": {g: {k: v for k, v in m.items() if k in ("ratio", "yoy_ratio", "years_used", "reason", "note")}
                            for g, m in (r["sources"]["google_trends"].get("geos") or {}).items()}}


def _dossiers(limit: int = 40) -> list[dict]:
    out = []
    for p in sorted((DATA_DIR / "dossiers").glob("*.json"), reverse=True)[:limit]:
        d = _read(p)
        if d:
            out.append({"file": f"dossiers/{p.name}", "generated": d.get("generated"), "tag": d.get("tag"),
                        "ticker": d.get("ticker"), "score": (d.get("anomaly") or {}).get("score"),
                        "coverage": (d.get("anomaly") or {}).get("coverage"), "flags": d.get("flags", []),
                        "earnings": d.get("earnings"), "move_30d_pct": d.get("move_30d_pct"),
                        "verdict": (d.get("gates") or {}).get("verdict"),
                        "sources": {k: v.get("status") for k, v in ((d.get("anomaly") or {}).get("sources") or {}).items()}})
    return out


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
