"""SerpApi with a hard credit budget (the free plan is 100 searches a month).

Every SerpApi call in the scanner goes through `search()`, which spends a credit
only when ALL of these hold:
  * SERPAPI_KEY is set;
  * the current candidate is a *priority* candidate: it already passed ownership,
    market cap, earnings window, fundamental health and Wall Street silence
    (pipeline.evaluate switches priority on only after those gates pass);
  * this run has spent fewer than its run cap: `serpapi.run_caps_utc` maps each scheduled run
    hour (UTC) to a cap (11:00 -> 1, 18:00 -> 2: 3 a day, <= 93 a month), chosen from the run's
    start time by reset_run(); `max_calls_per_run` is the fallback when no table is set;
  * this UTC day's slot has spent fewer than its cap and the day fewer than
    `serpapi.max_calls_per_day` (3), counted in data/state.json, so a second process in the same
    slot (manual lookup, backtest, re-dispatched scan) cannot add credits on top;
  * this calendar month has spent fewer than `serpapi.max_calls_per_month`.
Otherwise it returns None and the caller falls back to its free source.

Monthly usage is a YYYY-MM counter under "serpapi" in data/state.json (written atomically,
committed by the Action), so the monthly cap survives between runs and is shared by every
caller (commerce Layer B trends and the marker scan). A dry run never spends a credit.
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

from .. import http, state
from ..config import env, settings

log = logging.getLogger(__name__)

STATE_PATH = state.PATH
ENDPOINT = "https://serpapi.com/search.json"

_run_calls = 0
_priority = False
_dry_run = False
_run_cap: Optional[int] = None   # set by reset_run() from the run's start hour
_run_label = ""
_run_start: Optional[datetime] = None   # set by reset_run(); a process without one uses the clock


def _cfg() -> dict:
    return settings().get("serpapi", {})


def cap_for(now: Optional[datetime] = None, cfg: Optional[dict] = None) -> tuple[int, str]:
    """(cap, label) for a run starting at `now` (UTC). With run_caps_utc {11: 1, 18: 2}: the cap of
    the latest scheduled hour at or before now (a delayed cron keeps its slot); before the first
    slot of the day, the first slot's cap. No table: max_calls_per_run (default 3)."""
    cfg = _cfg() if cfg is None else cfg
    table = {int(h): int(c) for h, c in (cfg.get("run_caps_utc") or {}).items()}
    if not table:
        return int(cfg.get("max_calls_per_run", 3)), "per run"
    now = now or datetime.now(timezone.utc)
    hours = sorted(table)
    slot = max([h for h in hours if h <= now.astimezone(timezone.utc).hour], default=hours[0])
    return table[slot], f"{slot:02d}:00 UTC run"


def slot_of(now: Optional[datetime] = None, cfg: Optional[dict] = None) -> tuple[str, str, int]:
    """(UTC day, slot hour, slot cap) for `now`; slot '*' with the per-run cap when no table is set."""
    cfg = _cfg() if cfg is None else cfg
    now = (now or _run_start or datetime.now(timezone.utc)).astimezone(timezone.utc)
    table = {int(h): int(c) for h, c in (cfg.get("run_caps_utc") or {}).items()}
    if not table:
        return now.date().isoformat(), "*", int(cfg.get("max_calls_per_run", 3))
    hours = sorted(table)
    slot = max([h for h in hours if h <= now.hour], default=hours[0])
    return now.date().isoformat(), f"{slot:02d}", table[slot]


def day_cap(cfg: Optional[dict] = None) -> int:
    cfg = _cfg() if cfg is None else cfg
    table = cfg.get("run_caps_utc") or {}
    return int(cfg.get("max_calls_per_day", sum(int(c) for c in table.values()) or 3))


def spent_today(u: dict, now: Optional[datetime] = None) -> tuple[int, int]:
    """(credits spent in the current slot, credits spent today) from the persisted usage."""
    day, slot, _ = slot_of(now)
    d = (u.get("days") or {}).get(day) or {}
    return int(d.get(slot, 0)), sum(int(v) for v in d.values())


def run_cap() -> int:
    return _run_cap if _run_cap is not None else cap_for()[0]


def configured() -> bool:
    return bool(env("SERPAPI_KEY"))


def _month() -> str:
    return state.month_key()


def usage() -> dict:
    return dict(state.serpapi_usage(state.load(STATE_PATH)))


def _record(purpose: str) -> None:
    global _run_calls
    _run_calls += 1
    data = state.load(STATE_PATH)
    u = state.serpapi_usage(data)
    u["calls"] += 1
    day, slot, _ = slot_of()
    days = {k: v for k, v in (u.get("days") or {}).items() if k >= day[:8] + "00"}  # this month only
    days.setdefault(day, {})[slot] = int(days.get(day, {}).get(slot, 0)) + 1
    u["days"] = days
    u["recent"] = ([{"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "purpose": purpose}]
                   + u.get("recent", []))[:40]
    state.save(data, STATE_PATH)


def run_calls() -> int:
    return _run_calls


def can_spend() -> bool:
    cfg = _cfg()
    if not (configured() and _priority and not _dry_run and _run_calls < run_cap()):
        return False
    u = usage()
    in_slot, today = spent_today(u)
    return (in_slot < slot_of()[2] and today < day_cap(cfg)
            and u["calls"] < int(cfg.get("max_calls_per_month", 100)))


def why_not() -> str:
    cfg = _cfg()
    if not configured():
        return "no SERPAPI_KEY"
    if _dry_run:
        return "dry run (no credits spent)"
    if not _priority:
        return "candidate has not passed the priority gates"
    if _run_calls >= run_cap():
        return f"run cap of {run_cap()} reached" + (f" ({_run_label})" if _run_label else "")
    in_slot, today = spent_today(usage())
    if in_slot >= slot_of()[2]:
        return f"the {slot_of()[1]}:00 UTC slot's cap of {slot_of()[2]} is already spent today"
    if today >= day_cap():
        return f"daily cap of {day_cap()} reached"
    return f"monthly cap of {cfg.get('max_calls_per_month', 100)} reached"


def search(params: dict, purpose: str) -> Optional[dict]:
    """One SerpApi search, or None when the budget says no (caller uses a free source)."""
    if not can_spend():
        log.debug("SerpApi skipped for %s: %s", purpose, why_not())
        return None
    _record(purpose)  # a credit is consumed even if the request then fails
    log.info("SerpApi credit %d/%s this run: %s", _run_calls, run_cap(), purpose)
    try:
        data = http.get(ENDPOINT, params={**params, "api_key": env("SERPAPI_KEY")}, timeout=40).json()
    except Exception as exc:
        log.warning("[WARN] SerpApi %s failed: %s", purpose, str(exc)[:160])
        return None
    if not isinstance(data, dict) or data.get("error"):
        # SerpApi answers HTTP 200 with {"error": ...} for bad keys, quota, blocked queries:
        # that is a failure (None), never "0 results".
        log.warning("[WARN] SerpApi %s returned an error body: %s", purpose,
                    str((data or {}).get("error") if isinstance(data, dict) else type(data).__name__)[:160])
        return None
    return data


def set_priority(on: bool) -> None:
    global _priority
    _priority = bool(on)


@contextmanager
def only_if(condition: bool):
    """Narrow the budget further for one call site (e.g. skip Reddit credits when
    free sources already confirmed the trend)."""
    global _priority
    prev = _priority
    _priority = prev and bool(condition)
    try:
        yield
    finally:
        _priority = prev


def set_dry_run(on: bool) -> None:
    global _dry_run
    _dry_run = bool(on)


def reset_run(now: Optional[datetime] = None) -> None:
    """Start of a scan: zero the run counter and pick this run's cap from its start hour."""
    global _run_calls, _priority, _dry_run, _run_cap, _run_label, _run_start
    _run_calls, _priority, _dry_run = 0, False, False
    _run_start = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    _run_cap, _run_label = cap_for(now)
