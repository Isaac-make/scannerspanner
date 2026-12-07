"""The two catalyst scanners' own files, kept apart:

  insider:  data/insider_state.json  (30-day dedupe stamps, rolling Form 4 tracker, last run)
            data/insider_ledger.csv  (one row per new INSIDER_CLUSTER signal)
  pead:     data/pead_state.json     (30-day dedupe stamps incl. the intraday 8-K watcher, last run)
            data/pead_ledger.csv     (one row per new PEAD_BREAKOUT signal)
  material_8k: data/material_8k_state.json / data/material_8k_ledger.csv (MATERIAL_8K: 8-K Item
            1.01 / 7.01 / 8.01 + price / volume confirmation; intraday watcher + evening sweep)

All written atomically (temp file + os.replace). Nothing here touches data/state.json,
data/paper_ledger.csv or the SerpApi counters.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .. import config, csvlog
from ..state import atomic_write_text
from . import INSIDER_CLUSTER, INSIDER_SINGLE_LARGE, MATERIAL_8K, PEAD_BREAKOUT

log = logging.getLogger(__name__)

INSIDER, PEAD, MATERIAL = "insider", "pead", "material_8k"
KINDS = (INSIDER, PEAD, MATERIAL)
KIND = {INSIDER_CLUSTER: INSIDER, INSIDER_SINGLE_LARGE: INSIDER, PEAD_BREAKOUT: PEAD, MATERIAL_8K: MATERIAL}
LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "eps_surprise_pct", "reaction_gain_pct", "volume_multiple",
                 "insider_count", "total_usd", "close", "stop_loss", "exit_date", "days_to_earnings", "timing",
                 "squeeze", "reason", "alerted"]
MATERIAL_FIELDS = ["date", "run_utc", "ticker", "type", "items", "filed", "accession", "url", "move_pct",
                   "volume_multiple", "close", "ref_close", "session", "days_to_earnings", "timing", "squeeze",
                   "source", "alerted", "catalyst", "run_30d_pct", "accepted_utc"]
FIELDS = {INSIDER: LEDGER_FIELDS, PEAD: LEDGER_FIELDS, MATERIAL: MATERIAL_FIELDS}


def _dir(data_dir=None) -> Path:
    return Path(data_dir or config.DATA_DIR)


def state_path(kind: str, data_dir=None) -> Path:
    return _dir(data_dir) / f"{kind}_state.json"


def ledger_path(kind: str, data_dir=None) -> Path:
    return _dir(data_dir) / f"{kind}_ledger.csv"


def load(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except ValueError as exc:
        log.error("[ERROR] %s is not valid JSON (%s): starting from an empty state", Path(path).name, exc)
        data = {}
    data.setdefault("alerted", {})
    return data


def save(data: dict, path) -> None:
    atomic_write_text(Path(path), json.dumps(data, indent=1, sort_keys=True, default=str) + "\n")


def key(signal: dict) -> str:
    return f"{signal['type']}:{signal['ticker']}"


def recently_alerted(data: dict, k: str, today: date, ttl_days: int = 30) -> bool:
    last = data.get("alerted", {}).get(k)
    try:
        return last is not None and today - date.fromisoformat(last) < timedelta(days=ttl_days)
    except ValueError:
        return False


def prune(data: dict, today: date, ttl_days: int = 30) -> list[str]:
    gone = [k for k in list(data.get("alerted", {})) if not recently_alerted(data, k, today, ttl_days)]
    for k in gone:
        del data["alerted"][k]
    return gone


def read_ledger(path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    with open(p, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append_ledger(rows: list[dict], path, fields: Optional[list[str]] = None) -> None:
    """Rewrites the whole CSV through a temp file, so a crash never leaves half a row. Columns
    the file already has (e.g. the scorecard's forward returns) are kept, see scanner/csvlog."""
    fields = fields or LEDGER_FIELDS
    if not rows:
        return
    p = Path(path)
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    atomic_write_text(p, csvlog.append_text(old, rows, fields))


def merge(base: dict, ours: dict) -> dict:
    """Pure: fold one job's state (`ours`) into the latest committed one (`base`), so two jobs that
    both touched the same state file never drop each other's dedupe stamps.
    alerted / form4_seen: union, latest date wins. insider_buys: union per ticker, de-duplicated.
    Anything else: base wins (e.g. the evening scan's last_run)."""
    out = {**ours, **base}
    for k in ("alerted", "form4_seen"):
        m = dict(base.get(k) or {})
        for key_, d in (ours.get(k) or {}).items():
            m[key_] = max(m.get(key_) or d, d)
        out[k] = m
    buys = {t: list(v) for t, v in (base.get("insider_buys") or {}).items()}
    for t, rows in (ours.get("insider_buys") or {}).items():
        seen = {json.dumps(r, sort_keys=True) for r in buys.get(t, [])}
        buys.setdefault(t, []).extend(r for r in rows if json.dumps(r, sort_keys=True) not in seen)
    if buys or "insider_buys" in base or "insider_buys" in ours:
        out["insider_buys"] = {t: sorted(v, key=lambda r: r.get("date", "")) for t, v in buys.items()}
    return out


def merge_csv(base_text: str, ours_text: str) -> str:
    """Pure: base's rows + our rows that base lacks, order kept. A row the scorecard has since
    filled in on base is the same row (identity ignores the scorecard columns): no duplicate."""
    return csvlog.merge_rows("", base_text, ours_text)


def merge_dir(ours_dir, data_dir=None) -> list[str]:
    """Fold a job's copies of the catalyst files into data/ (the merge-catalyst-state step)."""
    done = []
    for kind in KINDS:
        o = state_path(kind, ours_dir)
        if o.exists():
            save(merge(load(state_path(kind, data_dir)), load(o)), state_path(kind, data_dir))
            done.append(o.name)
        o = ledger_path(kind, ours_dir)
        if o.exists():
            b = ledger_path(kind, data_dir)
            atomic_write_text(b, merge_csv(b.read_text(encoding="utf-8") if b.exists() else "",
                                           o.read_text(encoding="utf-8")))
            done.append(o.name)
    return done


def alert_new(hits: list[dict], st: dict, today: date, ttl_days: int, dry_run: bool, send, text_fn, row_fn,
              log=None) -> dict:
    """Shared push-then-record loop for the single-signal checkers (UK RNS, options): each new
    type:ticker (not alerted within ttl_days) gets one push, then a dedupe stamp and a ledger row.
    A dry run prints the push and records nothing."""
    new, dupes, rows, sent = [], [], [], 0
    for s in hits:
        k = key(s)
        if recently_alerted(st, k, today, ttl_days):
            dupes.append(k)
            continue
        new.append(k)
        title, body = text_fn(s)
        if dry_run:
            print(f"[dry-run] would push: {title}\n  " + body.replace("\n", "\n  "))
            continue
        try:
            n = send(title, body)  # alert first ...
        except Exception as exc:
            if log:
                log.error("push failed for %s: %s", k, exc)
            n = 0
        sent += n
        st["alerted"][k] = today.isoformat()  # ... record second
        rows.append(row_fn(s, bool(n)))
    return {"new": new, "duplicates_suppressed": dupes, "rows": rows, "pushes_sent": sent}
