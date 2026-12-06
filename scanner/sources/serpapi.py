"""SerpApi with a hard credit budget (the free plan is 100 searches a month).

Every SerpApi call in the scanner goes through `search()`, which spends a credit
only when ALL of these hold:
  * SERPAPI_KEY is set;
  * the current candidate is a *priority* candidate: it already passed ownership,
    market cap, earnings window, fundamental health and Wall Street silence
    (pipeline.evaluate switches priority on only after those gates pass);
  * this run has spent fewer than `serpapi.max_calls_per_run` credits (default 3);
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


def _cfg() -> dict:
    return settings().get("serpapi", {})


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
    u["recent"] = ([{"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "purpose": purpose}]
                   + u.get("recent", []))[:40]
    state.save(data, STATE_PATH)


def run_calls() -> int:
    return _run_calls


def can_spend() -> bool:
    cfg = _cfg()
    return (configured() and _priority and not _dry_run
            and _run_calls < int(cfg.get("max_calls_per_run", 3))
            and usage()["calls"] < int(cfg.get("max_calls_per_month", 100)))


def why_not() -> str:
    cfg = _cfg()
    if not configured():
        return "no SERPAPI_KEY"
    if _dry_run:
        return "dry run (no credits spent)"
    if not _priority:
        return "candidate has not passed the priority gates"
    if _run_calls >= int(cfg.get("max_calls_per_run", 3)):
        return f"run cap of {cfg.get('max_calls_per_run', 3)} reached"
    return f"monthly cap of {cfg.get('max_calls_per_month', 100)} reached"


def search(params: dict, purpose: str) -> Optional[dict]:
    """One SerpApi search, or None when the budget says no (caller uses a free source)."""
    if not can_spend():
        log.debug("SerpApi skipped for %s: %s", purpose, why_not())
        return None
    _record(purpose)  # a credit is consumed even if the request then fails
    log.info("SerpApi credit %d/%s this run: %s", _run_calls, _cfg().get("max_calls_per_run", 3), purpose)
    try:
        return http.get(ENDPOINT, params={**params, "api_key": env("SERPAPI_KEY")}, timeout=40).json()
    except Exception as exc:
        log.warning("SerpApi %s failed: %s", purpose, str(exc)[:160])
        return None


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


def reset_run() -> None:
    global _run_calls, _priority, _dry_run
    _run_calls, _priority, _dry_run = 0, False, False
