"""Global market regime filter ("never fight bear markets"): `python -m scanner regime [--dry-run]`.

Each stock is judged against its home market's benchmark: US listings against SPY, London `.L`
listings against the FTSE 100 (^FTSE, ISF.L as the fallback). From the benchmark's daily closes:

  BULL     close > 50-day MA and close > 200-day MA   sizing 1.0x
  CAUTION  close < 50-day MA but > 200-day MA         sizing 0.5x; single-source TESTING signals get
                                                       no capital (only PROVEN EDGE and CONFLUENCE)
  BEAR     close < 200-day MA                         selective leader mode (Task R): 0.25x, and only
                                                       for PROVEN EDGE or CONFLUENCE signals whose own
                                                       stock closes above its 200-day MA (relative-
                                                       strength leaders); everything else 0.0x. Open
                                                       trades' hard stop tightens from -6.5% to -5.0%.
  Market-neutral (PAIRS) signals would be 1.0x in every regime: a spread has no market direction.

The regime gates *capital*, not logging: every engine still logs and scores its signals (they are
the evidence the scoreboard learns from), but position_sizer.py gives a blocked signal £0 with the
regime as the reason. Writes data/regime.json; the QVM backtest uses the same rule point-in-time
(cash for the year when the benchmark is below its 200-day average at the rebalance).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

BULL, CAUTION, BEAR = "BULL", "CAUTION", "BEAR"
MULT = {BULL: 1.0, CAUTION: 0.5, BEAR: 0.25}
PAIRS_MULT = 1.0                     # market-neutral: the same size in BULL, CAUTION and BEAR
STOP_MAX_PCT = {BULL: 6.5, CAUTION: 6.5, BEAR: 5.0}
US_BENCH, UK_BENCH, UK_FALLBACK = "SPY", "^FTSE", "ISF.L"
FAST, SLOW = 50, 200
FILE = "regime.json"


def benchmark(ticker: str) -> str:
    return UK_BENCH if (ticker or "").upper().endswith(".L") else US_BENCH


def classify(closes: list[float]) -> Optional[dict]:
    """Pure: {regime, close, sma50, sma200} from a benchmark's closes, oldest first (None < 200)."""
    xs = [float(x) for x in closes if x]
    if len(xs) < SLOW:
        return None
    c, f, s = xs[-1], sum(xs[-FAST:]) / FAST, sum(xs[-SLOW:]) / SLOW
    reg = BEAR if c < s else CAUTION if c < f else BULL
    return {"regime": reg, "close": round(c, 2), "sma50": round(f, 2), "sma200": round(s, 2), "mult": MULT[reg]}


def gate(regime: Optional[str], verdict: str, engine: str, sources: int = 1,
         above_own_200d: Optional[bool] = None) -> tuple[float, Optional[str]]:
    """Pure: (sizing multiplier, block reason or None) for one signal under a regime.
    Unknown regime (no benchmark data) = BULL: the filter never blocks on missing data.
    BEAR needs PROVEN EDGE or CONFLUENCE AND the stock above its own 200-day MA (None = unknown = blocked)."""
    conf = engine == "CONFLUENCE"
    if engine == "PAIRS":
        return PAIRS_MULT, None
    if regime == BEAR:
        if not (conf or verdict == "PROVEN EDGE"):
            return 0.0, "BEAR regime (benchmark < 200d MA): only PROVEN EDGE / CONFLUENCE leaders trade"
        if above_own_200d is not True:
            return 0.0, "BEAR regime: the stock is not above its own 200d MA (not a relative-strength leader)"
        return MULT[BEAR], None
    if regime == CAUTION:
        if not conf and verdict != "PROVEN EDGE":
            return 0.0, "CAUTION regime (benchmark < 50d MA): single-source TESTING signals get no capital"
        return MULT[CAUTION], None
    return 1.0, None


def _closes(sym: str) -> list[float]:
    from .. import scorecard
    rows = scorecard.fetch_bars([sym], datetime.now(timezone.utc).date() - timedelta(days=420)).get(sym) or []
    return [r[4] for r in rows]


def current(closes_fn: Callable = _closes) -> dict:
    """{"US": {...}, "UK": {...}} for today (network through closes_fn)."""
    out = {}
    for mkt, syms in (("US", [US_BENCH]), ("UK", [UK_BENCH, UK_FALLBACK])):
        res = None
        for s in syms:
            try:
                res = classify(closes_fn(s))
            except Exception:
                res = None
            if res:
                out[mkt] = {**res, "benchmark": s}
                break
        if not res:
            out[mkt] = {"regime": None, "benchmark": syms[0], "mult": 1.0, "note": "benchmark data missing: treated as BULL"}
    return out


def stop_max_pct(regime: Optional[str]) -> float:
    """The open-trade hard-stop cap for a regime: -5.0% in BEAR, else -6.5%."""
    return STOP_MAX_PCT.get(regime or BULL, 6.5)


def for_ticker(doc: dict, ticker: str) -> Optional[str]:
    return ((doc or {}).get("UK" if (ticker or "").upper().endswith(".L") else "US") or {}).get("regime")


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, closes_fn: Callable = _closes) -> dict:
    from ..state import atomic_write_text
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    doc = {"run_utc": now.isoformat(timespec="minutes"), **current(closes_fn)}
    if not dry_run:
        atomic_write_text(Path(data_dir or DATA_DIR) / FILE, json.dumps(doc, indent=1) + "\n")
    return doc


def load(data_dir=None) -> dict:
    p = Path(data_dir or DATA_DIR) / FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def report(doc: dict) -> str:
    return " | ".join(f"{m} {doc[m].get('benchmark')}: {doc[m].get('regime') or 'n/a'} (close {doc[m].get('close')}, "
                      f"50d {doc[m].get('sma50')}, 200d {doc[m].get('sma200')})" for m in ("US", "UK") if m in doc)
