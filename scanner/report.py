"""Writes scan logs into the repo (data/) and renders Markdown summaries."""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .models import ALERTABLE, LATE_ENTRY, Evaluation

NO_SIGNAL = "No undeniable signals today"
CSV_FIELDS = ["date", "verdict", "ticker", "current_price", "market_cap", "viral_product", "surge_30d_pct",
              "scarcity_proof", "mass_market_proof", "next_earnings", "financial_news_mentions", "flags", "as_of"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _json_default(o: Any):
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if isinstance(o, set):
        return sorted(o)
    return str(o)


def row(ev: Evaluation) -> dict:
    m = ev.metrics
    return {
        "date": _now().date().isoformat(),
        "verdict": ev.verdict,
        "ticker": ev.candidate.ticker or "",
        "current_price": m.get("price"),
        "market_cap": m.get("market_cap_fmt"),
        "viral_product": ev.candidate.product,
        "surge_30d_pct": m.get("surge_pct"),
        "scarcity_proof": m.get("scarcity_proof"),
        "mass_market_proof": m.get("mass_market_proof"),
        "next_earnings": m.get("next_earnings"),
        "financial_news_mentions": m.get("financial_news_mentions"),
        "flags": ",".join(ev.flags),
        "as_of": ev.as_of or "live",
    }


def table(evals: list[Evaluation]) -> str:
    head = ("| Verdict | Ticker | Price | Market Cap | Viral Product | 30-Day Surge | Scarcity / Resale Proof "
            "| Next Earnings | Fin. News Mentions |\n|---|---|---|---|---|---|---|---|---|\n")
    lines = []
    for ev in evals:
        r = row(ev)
        lines.append(f"| **{r['verdict']}** | {r['ticker']} | ${r['current_price']} | {r['market_cap']} | "
                     f"{r['viral_product']} | +{r['surge_30d_pct']}% | {r['scarcity_proof'] or '—'} | "
                     f"{r['next_earnings']} | {r['financial_news_mentions']} |")
    return head + "\n".join(lines) + "\n"


def gate_report(ev: Evaluation) -> str:
    icon = {"PASS": "✅", "FAIL": "❌", "NO_DATA": "⚠️"}
    c = ev.candidate
    out = [f"### {c.product} → {c.ticker or 'no public parent'} — **{ev.verdict}**"
           + (f" (as of {ev.as_of})" if ev.as_of else ""), ""]
    if ev.flags:
        out.append(f"Flags: `{', '.join(ev.flags)}`\n")
    out.append("| Gate | Result | Detail |\n|---|---|---|")
    for g in ev.gates:
        out.append(f"| {g.name} | {icon.get(g.status, g.status)} {g.status} | {g.summary.replace('|', '/')} |")
    return "\n".join(out) + "\n"


def forward_report(fwd: dict) -> str:
    if "error" in fwd:
        return f"_Forward returns unavailable: {fwd['error']}_\n"
    lines = [f"**What happened next** (entry {fwd['entry_date']} @ ${fwd['entry_price']})", "",
             "| Horizon | Return | Peak gain | Max drawdown | Note |", "|---|---|---|---|---|"]
    for h, v in fwd["horizons"].items():
        lines.append(f"| {h} | {v.get('return_pct', '—')}% | {v.get('peak_gain_pct', '—')}% | "
                     f"{v.get('max_drawdown_pct', '—')}% | {v.get('note', '') or 'through ' + v.get('through', '')} |")
    if fwd.get("next_earnings"):
        lines.append(f"\nNext earnings after as-of: **{fwd['next_earnings']}** → return at first close after "
                     f"report: **" + (f"{fwd['return_at_earnings_pct']}%" if fwd.get("return_at_earnings_pct") is not None
                                    else "pending") + "**")
    return "\n".join(lines) + "\n"


def _prepend(path: Path, header: str, block: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else header
    body = old[len(header):] if old.startswith(header) else old
    path.write_text(header + block + body, encoding="utf-8")


def _append_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def write_scan(evals: list[Evaluation], monitor_reports: list[dict], new_events: list[dict],
               meta: dict) -> dict:
    ts = _now()
    alert = [e for e in evals if e.verdict in ALERTABLE]
    late = [e for e in evals if e.verdict == LATE_ENTRY]

    run_path = DATA_DIR / "runs" / f"{ts:%Y-%m-%d}.json"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    run_path.write_text(json.dumps({"timestamp": ts.isoformat(), "meta": meta,
                                    "evaluations": [e.to_dict() for e in evals],
                                    "positions": monitor_reports, "exit_events": new_events},
                                   indent=2, default=_json_default), encoding="utf-8")

    block = [f"## {ts:%Y-%m-%d %H:%M} UTC\n"]
    if alert:
        block.append(f"**{len(alert)} signal(s) passed every gate.**\n\n" + table(alert))
    else:
        block.append(f"{NO_SIGNAL}.\n")
    reasons: dict[str, int] = {}
    for e in evals:
        f = e.first_failure
        if f:
            reasons[f.name] = reasons.get(f.name, 0) + 1
    block.append(f"\nScanned {len(evals)} candidate(s) "
                 f"({meta.get('universe', 0)} universe, {meta.get('discovered', 0)} discovered). "
                 + ("Stopped at: " + ", ".join(f"{k} ×{v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1]))
                    if reasons else "") + "\n")
    if late:
        block.append(f"\nSuppressed as LATE_ENTRY (price already ran): "
                     f"{', '.join(f'{e.candidate.ticker}/{e.candidate.product}' for e in late)}\n")
    retry = [e for e in evals if e.needs_retry]
    if retry:
        block.append(f"\n`DATA_UNAVAILABLE_RETRY` ({len(retry)}): rate-limited after backoff, NOT rejected — "
                     f"re-checked on the next run: "
                     f"{', '.join(f'{e.candidate.ticker}/{e.candidate.product}' for e in retry)}\n")
    if meta.get("deferred_for_time"):
        block.append(f"\nDeferred for time budget: {meta['deferred_for_time']}\n")
    if monitor_reports:
        block.append(f"\nPositions monitored: {len(monitor_reports)}; new exit events: {len(new_events)}"
                     + "".join(f"\n- **{e['type']}** {e['ticker']}: {e['message']}" for e in new_events) + "\n")
    block.append(f"\n[full detail](runs/{run_path.name})\n\n---\n\n")
    _prepend(DATA_DIR / "scan_log.md", "# Scan log (newest first)\n\n", "".join(block))
    _append_csv(DATA_DIR / "signals.csv", [row(e) for e in alert + late])
    from .site import safe_build
    safe_build()
    return {"run_file": str(run_path), "alerts": len(alert), "late": len(late)}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def write_lookup(ev: Evaluation, kind: str = "lookup", forward: dict | None = None) -> Path:
    ts = _now()
    path = DATA_DIR / f"{kind}s" / f"{ts:%Y-%m-%d-%H%M%S}-{slug(ev.candidate.product)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"timestamp": ts.isoformat(), "kind": kind, **ev.to_dict(),
                                "forward": forward}, indent=2, default=_json_default), encoding="utf-8")
    line = (f"| {ts:%Y-%m-%d %H:%M} | {ev.candidate.product} | {ev.candidate.ticker} | "
            f"{ev.as_of or 'live'} | **{ev.verdict}** | "
            f"{(ev.first_failure.name if ev.first_failure else 'all gates passed')} | "
            + (f"{forward['horizons'].get('90d', {}).get('return_pct', '—')}% |" if forward and 'horizons' in forward
               else "— |")
            + f" [json]({kind}s/{path.name}) |\n")
    header = (f"# {kind.title()} log (newest first)\n\n| When | Product | Ticker | As of | Verdict | First failed gate "
              f"| 90d return | Detail |\n|---|---|---|---|---|---|---|---|\n")
    _prepend(DATA_DIR / f"{kind}_log.md", header, line)
    from .site import safe_build
    safe_build()
    return path


# ---------------------------------------------------------------------------
# Tag ranker runs (the daily scan)
# ---------------------------------------------------------------------------
RANK_CSV = ["date", "rank", "tag", "type", "score", "coverage", "primary_ticker", "exposure", "move_30d_pct",
            "flags", "search", "reddit", "youtube", "retail", "finance_press"]


def ranked_table(ranked: list[dict]) -> str:
    if not ranked:
        return "_No tags scored on this run._\n"
    out = ["| # | Tag | Score | Coverage | Tickers | Flags | Search | Social | Retail | Consensus |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for r in ranked:
        c = r["components"]
        tick = ", ".join(f"{t['ticker']} ({t['exposure']}"
                         + (f", {t['move_30d_pct']:+.1f}%" if t.get("move_30d_pct") is not None else "") + ")"
                         for t in r["tickers"])
        out.append(f"| {r['rank']} | {r['tag']} | **{r['score']}** | {r['coverage']:.0%} | {tick} | "
                   f"{' '.join(r.get('flags') or []) or '—'} | "
                   + " | ".join(f"{c[k]['status']} {c[k]['points']}" for k in ("search", "social", "retail", "consensus"))
                   + " |")
    return "\n".join(out) + "\n"


def status_table(counts: dict) -> str:
    out = ["| Source | SIGNAL | WEAK | DATA_MISSING | NOT_CHECKED | Why missing |", "|---|---|---|---|---|---|"]
    for s, c in counts.items():
        why = ", ".join(f"{k} ×{v}" for k, v in c.get("missing_reasons", {}).items()) or "—"
        out.append(f"| {s} | {c['SIGNAL']} | {c['WEAK']} | {c['DATA_MISSING']} | {c['NOT_CHECKED']} | {why} |")
    return "\n".join(out) + "\n"


def write_rank(result: dict, monitor_reports: list[dict], new_events: list[dict], meta: dict) -> dict:
    ts = _now()
    run_path = DATA_DIR / "runs" / f"{ts:%Y-%m-%d}.json"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {**meta, "source_status": result["source_status"], "tags_total": result["tags_total"],
            "tags_search_checked": result["tags_search_checked"],
            "tags_fully_checked": result["tags_fully_checked"]}
    run_path.write_text(json.dumps({"timestamp": ts.isoformat(), "mode": "rank", "meta": meta,
                                    "ranked": result["ranked"], "scored": result["scored"],
                                    "positions": monitor_reports, "exit_events": new_events},
                                   indent=2, default=_json_default), encoding="utf-8")
    block = [f"## {ts:%Y-%m-%d %H:%M} UTC — tag ranking\n\n", ranked_table(result["ranked"]),
             f"\n{result['tags_search_checked']}/{result['tags_total']} tags search-checked, "
             f"{result['tags_fully_checked']} fully checked.\n\n", status_table(result["source_status"])]
    if monitor_reports:
        block.append(f"\nPositions monitored: {len(monitor_reports)}; new exit events: {len(new_events)}"
                     + "".join(f"\n- **{e['type']}** {e['ticker']}: {e['message']}" for e in new_events) + "\n")
    block.append(f"\n[full detail](runs/{run_path.name})\n\n---\n\n")
    _prepend(DATA_DIR / "scan_log.md", "# Scan log (newest first)\n\n", "".join(block))

    rows = []
    for r in result["ranked"]:
        prim = next(t for t in r["tickers"] if t["ticker"] == r["primary_ticker"])
        rows.append({"date": ts.date().isoformat(), "rank": r["rank"], "tag": r["tag"], "type": r["type"],
                     "score": r["score"], "coverage": r["coverage"], "primary_ticker": prim["ticker"],
                     "exposure": prim["exposure"], "move_30d_pct": prim.get("move_30d_pct"),
                     "flags": " ".join(r.get("flags") or []),
                     "search": r["sources"]["google_trends"]["status"], "reddit": r["sources"]["reddit"]["status"],
                     "youtube": r["sources"]["youtube"]["status"], "retail": r["sources"]["retail"]["status"],
                     "finance_press": r["sources"]["finance_press"]["status"]})
    path = DATA_DIR / "rankings.csv"
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RANK_CSV)
        if new:
            w.writeheader()
        w.writerows(rows)
    from .site import safe_build
    safe_build()
    return {"run_file": str(run_path), "ranked": len(result["ranked"])}
