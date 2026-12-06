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
# Marker-first runs (the daily scan)
# ---------------------------------------------------------------------------
def markers_table(hits: list[dict]) -> str:
    if not hits:
        return "_No medium- or high-confidence marker hits on this run._\n"
    out = ["| Ticker | Phrase | Confidence | Matched | Posts | Communities | Markers | Price | 30d move | Flags |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for h in hits:
        out.append(f"| {h['ticker']} | {h['phrase']} | **{h['confidence']}** | {h.get('alias')} | {h['posts']} | "
                   f"{len(h.get('communities') or [])} | {', '.join(h.get('markers') or [])} | {h.get('entry_price')} | "
                   f"{h.get('move_30d_pct')} | {' '.join(h.get('flags') or []) or '—'} |")
    return "\n".join(out) + "\n"


def status_table(counts: dict) -> str:
    out = ["| Source | Status | Documents | With markers | Why missing |", "|---|---|---|---|---|"]
    for s, c in counts.items():
        out.append(f"| {s} | {c['status']} | {c['docs']} | {c['marker_docs']} | {c.get('reason') or '—'} |")
    return "\n".join(out) + "\n"


def _short(x, n=60) -> str:
    return str(x or "—").replace("|", "/")[:n]


def commerce_table(com: dict) -> str:
    """Every ticker's outcome in the commerce ladder (none is dropped silently)."""
    out = ["## Commerce ladder (DTC stockouts → free demand sources, ≥ 2 of 3 → lag / revenue → WATCH)\n",
           f"Sources answered: {com['sources_ok']} · WATCH: {len(com['watch'])} · new alerts: {len(com['alerts'])} · "
           f"pruned stale WATCH: {', '.join(com['pruned']) or 'none'} · SerpApi {com['serpapi_month']['calls']}"
           f" calls in {com['serpapi_month']['month']} · GBPUSD {com['fx'][0]} ({com['fx'][1]}) · "
           f"Trends enrichment (WATCH only): "
           f"{', '.join(r['ticker'] + ' ' + str((r.get('trends') or {}).get('status')) for r in com['watch']) or 'none'}\n",
           "| Ticker | Channel | Layer A (DTC) | Layer B (search) | Layer C (social) | Discovery | Outcome |",
           "|---|---|---|---|---|---|---|"]
    for r in com["records"]:
        a, b, c = r.get("layer_a") or {}, r.get("layer_b") or {}, r.get("layer_c") or {}
        la = "—" if not a else (a["status"] + (f": {a['reason']}" if a.get("reason") else f" ({a.get('products')} products)"))
        lb = "—" if not b else f"{b.get('status')}" + (f": {b['reason']}" if b.get("reason") else "")
        lc = "—" if not c else f"{c.get('status')} ({c.get('positive_authors', 0)}+/{c.get('negative_authors', 0)}-)"
        out.append(f"| {r['ticker']} | {r.get('channel')} | {_short(la)} | {_short(lb)} | {_short(lc, 30)} | "
                   f"{r.get('discovery') or '—'} | {_short(r.get('outcome'), 80)} |")
    from .dashboard import commerce_sources
    out += ["", "### Commerce source status", "",
            "| Source | Layer | Status | Checked | Answered | Hits | Note |", "|---|---|---|---|---|---|---|"]
    for s in commerce_sources(com["records"]):
        out.append(f"| {s['source']} | {s['layer']} | {s['status']} | {s['checked']} | {s['answered']} | {s['hits']} | "
                   f"{_short(s['note'] or '—', 200)} |")
    for r in com["watch"]:
        from .commerce.run import alert_text
        title, body = alert_text(r)
        out.append(f"\n**{title}**{' (pushed)' if r.get('alert') else ' — ' + str(r.get('alert_skip'))}\n\n"
                   + "\n".join(f"- {line}" for line in body.splitlines()))
    return "\n".join(out) + "\n"


def write_markers(result: dict, ledger_rows: list[dict], monitor_reports: list[dict], new_events: list[dict],
                  meta: dict, commerce: dict | None = None) -> dict:
    ts = _now()
    run_path = DATA_DIR / "runs" / f"{ts:%Y-%m-%dT%H%M}.json"  # two runs a day: one file each
    run_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {**meta, "source_status": result["source_status"], "docs_with_markers": result["docs_with_markers"],
            "repeated_phrases": result["repeated_phrases"], "ledger_rows_added": len(ledger_rows)}
    from .state import atomic_write_text
    atomic_write_text(run_path, json.dumps({"timestamp": ts.isoformat(), "mode": "markers", "meta": meta,
                                            "hits": result["hits"], "dropped_low": result["dropped_low"],
                                            "unmatched_top": result["unmatched_top"],
                                            "commerce": commerce, "positions": monitor_reports,
                                            "exit_events": new_events}, indent=2, default=_json_default))
    block = [f"## {ts:%Y-%m-%d %H:%M} UTC — commerce ladder + buying-intent markers\n\n",
             commerce_table(commerce) if commerce else "", "\n", markers_table(result["hits"]),
             f"\nMarker pass: {result['docs_with_markers']} marker posts, {result['repeated_phrases']} repeated phrases, "
             f"{len(result['dropped_low'])} low-confidence matches dropped, {len(ledger_rows)} new paper-ledger row(s).\n\n",
             "Marker pass sources: " + " · ".join(f"{k} {v['status']}" for k, v in result["source_status"].items()) + "\n"]
    if monitor_reports:
        block.append(f"\nPositions monitored: {len(monitor_reports)}; new exit events: {len(new_events)}"
                     + "".join(f"\n- **{e['type']}** {e['ticker']}: {e['message']}" for e in new_events) + "\n")
    block.append(f"\n[full detail](runs/{run_path.name})\n\n---\n\n")
    _prepend(DATA_DIR / "scan_log.md", "# Scan log (newest first)\n\n", "".join(block))
    from .site import safe_build
    safe_build()
    return {"run_file": str(run_path), "hits": len(result["hits"])}
