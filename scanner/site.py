"""Builds data/site.json: one small file the GitHub Pages dashboard (index.html) reads.

Pages has no directory listings, so every scan / lookup / backtest refreshes this
index from the files already written under data/.

payload() is pure apart from reading data/; build() validates it and writes it atomically.
The commerce ladder (every ticker in config/universe.yaml) becomes `commerce.cards`, see
scanner/dashboard.py. `python -m scanner site --check` builds and validates without writing.
"""
from __future__ import annotations

import csv
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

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


def _commerce_counts(com: Optional[dict]) -> dict:
    """History columns for a run with a commerce ladder (None for older runs)."""
    if not com:
        return {"commerce_found": None, "commerce_watch": None, "commerce_retry": None, "commerce_alerts": None,
                "commerce_saved": None}
    recs = com.get("records") or []
    return {"commerce_found": sum(bool(r.get("discovery")) for r in recs),
            "commerce_watch": len(com.get("watch") or []),
            "commerce_retry": sum((r.get("layer_b") or {}).get("status") == "SKIPPED" for r in recs),
            "commerce_saved": sum((r.get("layer_b") or {}).get("status") == "NOT_SPENT" for r in recs),
            "commerce_alerts": len(com.get("alerts") or [])}


def payload(commerce_run: Optional[dict] = None) -> dict:
    """Everything the page reads. `commerce_run` = an in-memory commerce.scan() result (the dry
    run uses it to check the payload without writing a run file); otherwise the newest run file
    that has a commerce ladder is used."""
    from . import dashboard, state
    from .config import universe as universe_cfg
    runs = sorted((DATA_DIR / "runs").glob("*.json"), reverse=True)
    history, latest, com_run = [], None, None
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
        if com_run is None and d.get("commerce"):
            com_run = (p.stem[:10], d.get("timestamp"), d)
        row.update(_commerce_counts(d.get("commerce")))
        # run files are YYYY-MM-DDTHHMM.json (twice daily); older ones YYYY-MM-DD.json
        history.append({"date": p.stem[:10], "run": p.stem, "timestamp": d.get("timestamp"), "mode": d.get("mode", "gates"), **row,
                        "exit_events": len(d.get("exit_events", [])),
                        "runtime_sec": (d.get("meta") or {}).get("runtime_sec")})
        if latest is None:
            latest = {"date": p.stem[:10], "run": p.stem, "timestamp": d.get("timestamp"), "mode": d.get("mode", "gates"),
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
    now = datetime.now(timezone.utc)
    if commerce_run is not None:
        com_run = (now.date().isoformat(), now.isoformat(), {"commerce": commerce_run, "meta": {"dry_run": True}})
    companies = universe_cfg()
    commerce = dashboard.commerce_block(com_run[2] if com_run else None, com_run[0] if com_run else None,
                                        com_run[1] if com_run else None, companies, state.load(state.PATH),
                                        cfg["commerce"], now.date())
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
                  "serpapi_per_run": max((cfg["serpapi"].get("run_caps_utc") or {}).values(),
                                         default=cfg["serpapi"]["max_calls_per_run"]),
                  "serpapi_run_caps": {f"{int(h):02d}:00": c for h, c in (cfg["serpapi"].get("run_caps_utc") or {}).items()},
                  "serpapi_per_month": cfg["serpapi"]["max_calls_per_month"],
                  "commerce": cfg["commerce"]},
        "commerce": commerce,
        "serpapi": _serpapi_usage(),
        "universe": {"built": uni.get("built"), "count": uni.get("count"),
                     "by_region": _regions(uni.get("stocks", []))} if uni else None,
        "latest": latest, "history": history, "signals": signals, "positions": positions,
        "backtests": _logged("backtest"), "lookups": _logged("lookup"), "ledger": _ledger(),
    }
    return dashboard.clean(json.loads(json.dumps(data, default=str)))


def check(commerce_run: Optional[dict] = None) -> tuple[dict, list[str]]:
    """Build the payload and list its problems; writes nothing."""
    from . import dashboard
    from .config import universe
    data = payload(commerce_run)
    expected = {c["ticker"] for c in universe()} if data.get("commerce") else None
    return data, dashboard.validate(data, expected)


def summary(data: dict, problems: list[str]) -> str:
    com = data.get("commerce") or {}
    counts = ", ".join(f"{k} {v}" for k, v in (com.get("counts") or {}).items() if v)
    return (f"dashboard payload: {len(com.get('cards') or [])} commerce cards ({counts or 'none'}), "
            f"{len(data.get('history') or [])} history rows, {(data.get('ledger') or {}).get('total', 0)} ledger rows, "
            f"{len(problems)} problem(s)" + "".join(f"\n  - {p}" for p in problems))


def build() -> Path:
    from . import dashboard
    from .state import atomic_write_text
    data = payload()
    problems = dashboard.validate(data)
    for p in problems:
        log.warning("site.json: %s", p)
    atomic_write_text(SITE, json.dumps(data, indent=1, allow_nan=False))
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
