"""data/state.json: the scanner's one mutable state file, always written atomically.

Layout:
  {"serpapi":  {"month": "YYYY-MM", "calls": n, "recent": [...]},   # shared SerpApi budget
   "watch":    {ticker: {"first_seen", "last_seen", "layer", "detail", "alerted_at"}},
   "shopify":  {ticker: {"products": {handle: {...out streak...}}, "variants": {...}}},
   "runs":     {"last": iso, "last_dry_run": bool}}

`atomic_write_text` (temp file in the same folder + os.replace) is used for state.json and
the CSV paper ledger, so a run killed half-way leaves the previous file intact, never a
truncated one. A dry run never calls `save`.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .config import DATA_DIR

PATH = DATA_DIR / "state.json"
LEGACY_SERPAPI = DATA_DIR / "cache" / "serpapi_usage.json"


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(path: Path = PATH) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if Path(path).exists():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    if "serpapi" not in data and path == PATH and LEGACY_SERPAPI.exists():
        try:  # one-time migration of the old SerpApi usage file
            data["serpapi"] = json.loads(LEGACY_SERPAPI.read_text(encoding="utf-8"))
        except Exception:
            pass
    for k in ("watch", "shopify", "runs"):
        data.setdefault(k, {})
    return data


def save(data: dict[str, Any], path: Path = PATH) -> None:
    atomic_write_text(path, json.dumps(data, indent=1, sort_keys=True, default=str) + "\n")


# ---------------------------------------------------------------- SerpApi YYYY-MM counter
def month_key(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def serpapi_usage(data: dict, now: Optional[datetime] = None) -> dict:
    u = data.get("serpapi") or {}
    if u.get("month") != month_key(now):
        u = {"month": month_key(now), "calls": 0, "recent": []}
    data["serpapi"] = u
    return u


# ---------------------------------------------------------------- WATCH list
def prune_watch(data: dict, today: date, ttl_days: int = 14) -> list[str]:
    """Drop WATCH entries first seen more than `ttl_days` ago (bounded state; an old signal
    can alert again if it fires afresh). Returns the pruned tickers."""
    watch = data.setdefault("watch", {})
    cutoff = today - timedelta(days=ttl_days)
    gone = [t for t, w in watch.items() if _d(w.get("first_seen")) is None or _d(w["first_seen"]) < cutoff]
    for t in gone:
        del watch[t]
    return gone


def is_active_watch(data: dict, ticker: str) -> bool:
    w = (data.get("watch") or {}).get(ticker)
    return bool(w and w.get("alerted_at"))


def upsert_watch(data: dict, ticker: str, today: date, layer: str, detail: str, alerted: bool) -> dict:
    w = data.setdefault("watch", {}).setdefault(ticker, {"first_seen": today.isoformat(), "alerted_at": None})
    w.update({"last_seen": today.isoformat(), "layer": layer, "detail": detail})
    if alerted and not w.get("alerted_at"):
        w["alerted_at"] = today.isoformat()
    return w


def _d(s: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None
