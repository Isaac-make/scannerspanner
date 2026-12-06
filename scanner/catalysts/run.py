"""`python -m scanner catalysts [--dry-run]`: PEAD + insider-cluster scan over the whole universe.

New HITs not alerted in the last 30 days get one ntfy / webhook push each, a ledger row and a
de-duplication stamp. --dry-run does every read and prints what it would send, but writes no
file and sends nothing.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from .. import config
from . import DATA_MISSING, HIT, INSIDER_CLUSTER, PEAD_BREAKOUT, insider, pead, store

log = logging.getLogger(__name__)

DEDUP_DAYS = 30


def _default_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body)


def alert_text(s: dict) -> tuple[str, str]:
    """Pure: (title, body) of the push for one signal."""
    if s["type"] == PEAD_BREAKOUT:
        lines = [f"EPS surprise {s['eps_surprise_pct']:+.1f}% | reaction {s['reaction_gain_pct']:+.1f}% | "
                 f"volume {s['volume_multiple']:.1f}x 30d avg",
                 f"Close {s['close']:,.2f} ({s['pct_below_high']:.1f}% below 52w high)",
                 f"Stop {s['stop_loss']:,.2f} (reaction-day low) | Exit {s['exit_date']} (60d drift)"]
    else:
        stop = f"Stop {s['stop_loss']:,.2f} (10% below avg buy {s['avg_price']:,.2f})" if s.get("stop_loss") else "Stop n/a"
        lines = [f"{s['insider_count']} insiders bought ${s['total_usd']:,.0f} (open market, 30d)",
                 ", ".join(s.get("insiders", [])[:4]),
                 f"{stop} | Exit {s['exit_date']} (60d)"]
    return f"{s['type']} {s['ticker']}", "\n".join(l for l in lines if l)


def ledger_row(s: dict, today: str, run_utc: str, alerted: bool) -> dict:
    return {**{k: s.get(k) for k in store.LEDGER_FIELDS}, "date": today, "run_utc": run_utc, "alerted": alerted}


def _check_one(c: dict, now: datetime, cfg: dict, pead_fn: Callable, insider_fn: Callable) -> list[dict]:
    out = []
    for fn, args in ((pead_fn, (c, now, cfg.get("pead"))), (insider_fn, (c, now.date(), cfg.get("insider")))):
        try:
            out.append(fn(*args))
        except Exception as exc:  # a detector must never take the run down
            log.exception("catalyst check failed for %s", c["ticker"])
            out.append({"ticker": c["ticker"], "type": PEAD_BREAKOUT if fn is pead_fn else INSIDER_CLUSTER,
                        "status": DATA_MISSING, "reason": f"error: {type(exc).__name__}"})
    return out


def scan(dry_run: bool = False, now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
         cfg: Optional[dict] = None, pead_fn: Callable = pead.check, insider_fn: Callable = insider.check,
         send: Callable = _default_send, state_path=None, ledger_path=None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    cfg = cfg if cfg is not None else (config.settings().get("catalysts") or {})
    companies = companies if companies is not None else config.universe()
    st = store.load(state_path)
    store.prune(st, today, DEDUP_DAYS)

    results: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=int(cfg.get("workers", 4))) as ex:
        for res in ex.map(lambda c: _check_one(c, now, cfg, pead_fn, insider_fn), companies):
            results += res

    run_utc = now.isoformat(timespec="minutes")
    # seed the intraday Form 4 watcher's rolling 30-day tracker (fast_watch.watch_insiders)
    for r in results:
        if r["type"] == INSIDER_CLUSTER and r["status"] != DATA_MISSING:
            if r.get("buys"):
                st.setdefault("insider_buys", {})[r["ticker"]] = r["buys"]
            else:
                st.setdefault("insider_buys", {}).pop(r["ticker"], None)
    hits = [r for r in results if r["status"] == HIT]
    new, dupes, rows, sent = [], [], [], 0
    for s in hits:
        k = store.key(s)
        if store.recently_alerted(st, k, today, DEDUP_DAYS):
            dupes.append(k)
            continue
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
        rows.append(ledger_row(s, today.isoformat(), run_utc, bool(n)))

    by = lambda typ, status: sum(1 for r in results if r["type"] == typ and r["status"] == status)
    summary = {"run_utc": run_utc, "tickers": len(companies), "dry_run": dry_run,
               "pead": {"hits": by(PEAD_BREAKOUT, HIT), "data_missing": by(PEAD_BREAKOUT, DATA_MISSING)},
               "insider": {"hits": by(INSIDER_CLUSTER, HIT), "data_missing": by(INSIDER_CLUSTER, DATA_MISSING)},
               "new_signals": [store.key(s) for s in new], "duplicates_suppressed": dupes, "pushes_sent": sent}
    if not dry_run:
        st["last_run"] = summary
        store.append_ledger(rows, ledger_path)
        store.save(st, state_path)
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Catalyst scan {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''}",
             f"  tickers {s['tickers']} | PEAD hits {s['pead']['hits']} (data missing {s['pead']['data_missing']}) | "
             f"insider hits {s['insider']['hits']} (data missing {s['insider']['data_missing']})",
             f"  new signals {s['new_signals'] or 'none'} | suppressed (30d dedupe) {s['duplicates_suppressed'] or 'none'}"
             f" | pushes sent {s['pushes_sent']}"]
    for r in out["results"]:
        if r["status"] == HIT or (r["type"] == PEAD_BREAKOUT and r.get("trading_days_since") is not None
                                  and r.get("trading_days_since", 99) <= 5):
            lines.append(f"  {r['ticker']:8} {r['type']:16} {r['status']:12} {r.get('reason') or ''}")
    return "\n".join(lines)
