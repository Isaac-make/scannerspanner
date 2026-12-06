"""The catalyst scanner's own files: data/catalyst_state.json (30-day alert de-duplication and the
last run's summary) and data/catalyst_ledger.csv (one row per new signal). Both are written
atomically (temp file + os.replace). Nothing here touches data/state.json or SerpApi counters."""
from __future__ import annotations

import csv
import io
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .. import config
from ..state import atomic_write_text

LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "eps_surprise_pct", "reaction_gain_pct", "volume_multiple",
                 "insider_count", "total_usd", "close", "stop_loss", "exit_date", "reason", "alerted"]


def state_path() -> Path:
    return Path(config.DATA_DIR) / "catalyst_state.json"


def ledger_path() -> Path:
    return Path(config.DATA_DIR) / "catalyst_ledger.csv"


def load(path: Optional[Path] = None) -> dict:
    p = Path(path or state_path())
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = {}
    data.setdefault("alerted", {})
    return data


def save(data: dict, path: Optional[Path] = None) -> None:
    atomic_write_text(Path(path or state_path()), json.dumps(data, indent=1, sort_keys=True, default=str) + "\n")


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


def append_ledger(rows: list[dict], path: Optional[Path] = None) -> None:
    """Rewrites the whole CSV through a temp file, so a crash never leaves half a row."""
    if not rows:
        return
    p = Path(path or ledger_path())
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=LEDGER_FIELDS, extrasaction="ignore", lineterminator="\n")
    if not old:
        w.writeheader()
    for r in rows:
        w.writerow({f: ("" if r.get(f) is None else r.get(f)) for f in LEDGER_FIELDS})
    atomic_write_text(p, old + buf.getvalue())


def merge(base: dict, ours: dict) -> dict:
    """Pure: fold one job's catalyst state (`ours`) into the latest committed one (`base`), so two
    jobs that both touched data/catalyst_state.json never drop each other's dedupe stamps.
    alerted / form4_seen: union, latest date wins. insider_buys: union per ticker, de-duplicated.
    Anything else: base wins (e.g. the evening scan's last_run)."""
    out = {**ours, **base}
    for k in ("alerted", "form4_seen"):
        m = dict(base.get(k) or {})
        for key, d in (ours.get(k) or {}).items():
            m[key] = max(m.get(key) or d, d)
        out[k] = m
    buys = {t: list(v) for t, v in (base.get("insider_buys") or {}).items()}
    for t, rows in (ours.get("insider_buys") or {}).items():
        seen = {json.dumps(r, sort_keys=True) for r in buys.get(t, [])}
        buys.setdefault(t, []).extend(r for r in rows if json.dumps(r, sort_keys=True) not in seen)
    if buys or "insider_buys" in base or "insider_buys" in ours:
        out["insider_buys"] = {t: sorted(v, key=lambda r: r.get("date", "")) for t, v in buys.items()}
    return out
