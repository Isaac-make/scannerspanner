"""Short-Squeeze Tension Multiplier: a tag, never a gate.

Whenever a scanner (COMMERCE, INSIDER_CLUSTER, PEAD, UK_RNS, OPTIONS_SWEEP) qualifies a ticker,
and for every new Confluence overlap, yfinance `shortPercentOfFloat` and `shortRatio` (days to
cover) are read. Both at or above the thresholds (default 15% of float and 5.0 days) attach

    [SQUEEZE_TENSION: 23% short | 6.1d cover]

to the alert title and the ledger row. Missing / unreadable short data (London listings usually
have none) is DATA_MISSING and never blocks or delays the alert beyond the lookup timeout.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
import math
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

SQUEEZE_TENSION, NO_TENSION, DATA_MISSING = "SQUEEZE_TENSION", "NO_TENSION", "DATA_MISSING"
MIN_SHORT_PCT, MIN_SHORT_RATIO = 0.15, 5.0
_POOL = cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="squeeze")


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) or v < 0 else v


def evaluate(short_pct: Any, short_ratio: Any, min_pct: float = MIN_SHORT_PCT,
             min_ratio: float = MIN_SHORT_RATIO) -> dict:
    """Pure. short_pct is a fraction of float (0.23 = 23%), short_ratio is days to cover."""
    p, r = _num(short_pct), _num(short_ratio)
    if p is None or r is None:
        return {"status": DATA_MISSING, "short_pct": p, "short_ratio": r, "tag": None,
                "reason": "shortPercentOfFloat / shortRatio missing"}
    if p >= min_pct and r >= min_ratio:
        return {"status": SQUEEZE_TENSION, "short_pct": p, "short_ratio": r,
                "tag": f"[SQUEEZE_TENSION: {p * 100:.0f}% short | {r:.1f}d cover]", "reason": None}
    return {"status": NO_TENSION, "short_pct": p, "short_ratio": r, "tag": None,
            "reason": f"{p * 100:.1f}% short, {r:.1f}d cover (need >= {min_pct * 100:.0f}% and >= {min_ratio:.1f}d)"}


def fetch(ticker: str) -> dict:
    """yfinance short interest. Network: tests replace this function."""
    from .. import marketdata  # cached get_info, shared with Wide-Net's market cap
    info = marketdata.info(ticker)
    return {"short_pct": info.get("shortPercentOfFloat"), "short_ratio": info.get("shortRatio")}


def check(ticker: str, fetch_fn: Optional[Callable] = None, timeout: float = 10.0) -> dict:
    """One ticker, never raises: SQUEEZE_TENSION / NO_TENSION / DATA_MISSING."""
    fn = fetch_fn or fetch  # looked up at call time
    try:
        d = _POOL.submit(fn, ticker).result(timeout=timeout) or {}
    except cf.TimeoutError:
        return {"status": DATA_MISSING, "tag": None, "reason": f"yfinance timeout {timeout:.0f}s"}
    except Exception as exc:
        return {"status": DATA_MISSING, "tag": None, "reason": f"yfinance error: {type(exc).__name__}"}
    return evaluate(d.get("short_pct"), d.get("short_ratio"))


def suffix(sq: Optional[dict]) -> str:
    """' [SQUEEZE_TENSION: ...]' for a title, or ''."""
    return f" {sq['tag']}" if sq and sq.get("tag") else ""


def line(sq: Optional[dict]) -> Optional[str]:
    """The alert-body line (None when no lookup was made)."""
    if not sq:
        return None
    if sq.get("tag"):
        return f"Short interest: {sq['tag']}"
    if sq.get("status") == NO_TENSION:
        return f"Short interest: {sq['reason']}"
    return "Short interest: DATA_MISSING"


def ledger_value(sq: Optional[dict]) -> Optional[str]:
    """The ledger cell: the tag, NO_TENSION, or DATA_MISSING."""
    if not sq:
        return None
    return sq.get("tag") or sq.get("status")
