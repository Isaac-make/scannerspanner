"""`python -m scanner catalysts [--dry-run]`: PEAD + insider-cluster scan over the whole universe.

The two detectors share one evening job but nothing else: each has its own alert prefix, state
file and ledger (see store.py), and neither triggers or gates the other.

  [PRE-JUMP | INSIDER_CLUSTER]  -> data/insider_state.json + data/insider_ledger.csv
  [PRE-JUMP | INSIDER_SINGLE_LARGE] (one CEO/CFO/President/Director buying >= $250k; same files)
  [POST-JUMP | PEAD]            -> data/pead_state.json    + data/pead_ledger.csv
  [PRE-JUMP | MATERIAL_8K]      -> data/material_8k_state.json + data/material_8k_ledger.csv
                                   (material_fn: an 8-K Item 1.01 / 7.01 / 8.01 in the last 3 days and
                                   the latest session >= +5% on >= 2.0x average volume; the CLI wires
                                   fast_watch.material_check, a call without material_fn skips it)

New HITs not alerted in the last 30 days get one ntfy / webhook push each, a ledger row and a
de-duplication stamp. Insider hits also get the days to the next earnings date and, 7-45 days
out, the PRE_EARNINGS_WINDOW tag. --dry-run does every read and prints what it would send, but
writes no file and sends nothing.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from .. import config, timing
from . import (DATA_MISSING, HIT, INSIDER_CLUSTER, INSIDER_SINGLE_LARGE, MATERIAL_8K, PEAD_BREAKOUT, insider, pead,
               squeeze, store)

log = logging.getLogger(__name__)

DEDUP_DAYS = 30
SCANNER = {PEAD_BREAKOUT: timing.PEAD, INSIDER_CLUSTER: timing.INSIDER_CLUSTER,
           INSIDER_SINGLE_LARGE: timing.INSIDER_SINGLE_LARGE, MATERIAL_8K: timing.MATERIAL_8K}
PRE_JUMP_TYPES = (INSIDER_CLUSTER, INSIDER_SINGLE_LARGE, MATERIAL_8K)


def _default_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body)


def alert_text(s: dict) -> tuple[str, str]:
    """Pure: (title, body) of the push for one signal."""
    if s["type"] == MATERIAL_8K:
        from .fast_watch import material_alert
        return material_alert(s)
    if s["type"] == PEAD_BREAKOUT:
        lines = [f"EPS surprise {s['eps_surprise_pct']:+.1f}% | reaction {s['reaction_gain_pct']:+.1f}% | "
                 f"volume {s['volume_multiple']:.1f}x 30d avg",
                 f"Close {s['close']:,.2f} ({s['pct_below_high']:.1f}% below 52w high)",
                 f"Stop {s['stop_loss']:,.2f} (reaction-day low) | Exit {s['exit_date']} (60d drift)"]
    else:
        stop = f"Stop {s['stop_loss']:,.2f} (10% below avg buy {s['avg_price']:,.2f})" if s.get("stop_loss") else "Stop n/a"
        head = (f"Single insider bought ${s['total_usd']:,.0f} (open market, 30d)" if s["type"] == INSIDER_SINGLE_LARGE
                else f"{s['insider_count']} insiders bought ${s['total_usd']:,.0f} (open market, 30d)")
        lines = [head,
                 ", ".join(s.get("insiders", [])[:4]),
                 f"{stop} | Exit {s['exit_date']} (60d)"]
        if "days_to_earnings" in s:
            lines.append(timing.line(s))
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    tag = f" · {s['timing']}" if s.get("timing") else ""
    return (f"{timing.prefix(SCANNER[s['type']])} {s['ticker']}{tag}{squeeze.suffix(s.get('squeeze'))}",
            "\n".join(l for l in lines if l))


def ledger_row(s: dict, today: str, run_utc: str, alerted: bool) -> dict:
    fields = store.FIELDS.get(store.KIND.get(s.get("type")), store.LEDGER_FIELDS)
    return {**{k: s.get(k) for k in fields}, "date": today, "run_utc": run_utc, "alerted": alerted,
            "squeeze": squeeze.ledger_value(s.get("squeeze"))}


def _check_one(c: dict, now: datetime, cfg: dict, pead_fn: Callable, insider_fn: Callable,
               material_fn: Optional[Callable] = None) -> list[dict]:
    out = []
    jobs = [(pead_fn, (c, now, cfg.get("pead")), PEAD_BREAKOUT), (insider_fn, (c, now.date(), cfg.get("insider")),
                                                                  INSIDER_CLUSTER)]
    if material_fn:
        jobs.append((material_fn, (c, now.date()), MATERIAL_8K))
    for fn, args, typ in jobs:
        try:
            out.append(fn(*args))
        except Exception as exc:  # a detector must never take the run down
            log.exception("catalyst check failed for %s", c["ticker"])
            out.append({"ticker": c["ticker"], "type": typ, "status": DATA_MISSING,
                        "reason": f"error: {type(exc).__name__}"})
    return out


def tag_pre_earnings(s: dict, now: datetime, earnings_fn: Optional[Callable] = None) -> dict:
    """Adds days_to_earnings / timing to a PRE-JUMP signal. Never raises."""
    try:
        days = (earnings_fn or timing.next_earnings_days)(s["ticker"], now)
    except Exception as exc:
        log.info("next earnings failed for %s: %s", s["ticker"], type(exc).__name__)
        days = None
    s.update(timing.pre_earnings(days))
    return s


def scan(dry_run: bool = False, now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
         cfg: Optional[dict] = None, pead_fn: Callable = pead.check, insider_fn: Callable = insider.check,
         send: Callable = _default_send, data_dir=None, earnings_fn: Optional[Callable] = None,
         material_fn: Optional[Callable] = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    cfg = cfg if cfg is not None else (config.settings().get("catalysts") or {})
    companies = companies if companies is not None else config.universe()
    kinds = (store.INSIDER, store.PEAD) + ((store.MATERIAL,) if material_fn else ())
    states = {k: store.load(store.state_path(k, data_dir)) for k in kinds}
    for st in states.values():
        store.prune(st, today, DEDUP_DAYS)

    results: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=int(cfg.get("workers", 4))) as ex:
        for res in ex.map(lambda c: _check_one(c, now, cfg, pead_fn, insider_fn, material_fn), companies):
            results += res

    run_utc = now.isoformat(timespec="minutes")
    ins = states[store.INSIDER]
    # seed the intraday Form 4 watcher's rolling 30-day tracker (fast_watch.watch_insiders)
    for r in results:
        if r["type"] == INSIDER_CLUSTER and r["status"] != DATA_MISSING:
            if r.get("buys"):
                ins.setdefault("insider_buys", {})[r["ticker"]] = r["buys"]
            else:
                ins.setdefault("insider_buys", {}).pop(r["ticker"], None)
    results += [r["single_large"] for r in results if r.get("single_large")]  # only set when no cluster
    hits = [r for r in results if r["status"] == HIT]
    new, dupes, sent = [], [], 0
    rows = {k: [] for k in kinds}
    for s in hits:
        kind, k = store.KIND[s["type"]], store.key(s)
        st = states[kind]
        if store.recently_alerted(st, k, today, DEDUP_DAYS):
            dupes.append(k)
            continue
        if s["type"] in PRE_JUMP_TYPES:
            tag_pre_earnings(s, now, earnings_fn)
        s["squeeze"] = squeeze.check(s["ticker"])  # multiplier tag, never a gate
        new.append(s)
        title, body = alert_text(s)
        if dry_run:
            print(f"[dry-run] would push: {title}\n  " + body.replace("\n", "\n  "))
            continue
        try:
            n = send(title, body)
        except Exception as exc:  # the push is best-effort; the ledger row still lands
            log.error("catalyst alert failed for %s: %s", k, exc)
            n = 0
        sent += n
        st["alerted"][k] = today.isoformat()
        rows[kind].append(ledger_row(s, today.isoformat(), run_utc, bool(n)))

    by = lambda typ, status: sum(1 for r in results if r["type"] == typ and r["status"] == status)
    summary = {"run_utc": run_utc, "tickers": len(companies), "dry_run": dry_run,
               "pead": {"hits": by(PEAD_BREAKOUT, HIT), "data_missing": by(PEAD_BREAKOUT, DATA_MISSING)},
               "insider": {"hits": by(INSIDER_CLUSTER, HIT), "data_missing": by(INSIDER_CLUSTER, DATA_MISSING),
                           "single_large_hits": by(INSIDER_SINGLE_LARGE, HIT),
                           "form4_unreadable": sum(int(r.get("form4_failed") or 0) for r in results
                                                   if r["type"] == INSIDER_CLUSTER)},
               "new_signals": [store.key(s) for s in new], "duplicates_suppressed": dupes, "pushes_sent": sent}
    if material_fn:
        summary["material_8k"] = {"hits": by(MATERIAL_8K, HIT), "data_missing": by(MATERIAL_8K, DATA_MISSING)}
    if not dry_run:
        main_type = {store.INSIDER: INSIDER_CLUSTER, store.PEAD: PEAD_BREAKOUT, store.MATERIAL: MATERIAL_8K}
        for kind in kinds:
            typ = main_type[kind]
            states[kind]["last_run"] = {"run_utc": run_utc, "tickers": len(companies),
                                        "hits": by(typ, HIT), "data_missing": by(typ, DATA_MISSING),
                                        "new_signals": [store.key(s) for s in new if store.KIND[s["type"]] == kind]}
            store.append_ledger(rows[kind], store.ledger_path(kind, data_dir), store.FIELDS[kind])
            store.save(states[kind], store.state_path(kind, data_dir))
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Catalyst scan {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''}",
             f"  tickers {s['tickers']} | PEAD hits {s['pead']['hits']} (data missing {s['pead']['data_missing']}) | "
             f"insider hits {s['insider']['hits']} (data missing {s['insider']['data_missing']}) | "
             f"single large {s['insider'].get('single_large_hits', 0)} | "
             f"Form 4s unreadable {s['insider'].get('form4_unreadable', 0)}"
             + (f" | material 8-K hits {s['material_8k']['hits']} (data missing {s['material_8k']['data_missing']})"
                if s.get("material_8k") else ""),
             f"  new signals {s['new_signals'] or 'none'} | suppressed (30d dedupe) {s['duplicates_suppressed'] or 'none'}"
             f" | pushes sent {s['pushes_sent']}"]
    for r in out["results"]:
        if r["status"] == HIT or (r["type"] == PEAD_BREAKOUT and r.get("trading_days_since") is not None
                                  and r.get("trading_days_since", 99) <= 5):
            lines.append(f"  {r['ticker']:8} {r['type']:16} {r['status']:12} {r.get('reason') or ''}")
    return "\n".join(lines)
