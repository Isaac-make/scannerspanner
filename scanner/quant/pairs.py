"""Statistical pair divergence radar: `python -m scanner watch-pairs [--dry-run]` (Sundays 18:00 UTC).

Watch-only. For each liquid same-sector pair (A / B) it computes over the last 60 sessions:
  spread  = ln(close_A) - ln(close_B)         (log-price ratio)
  Z-score = (spread_today - mean_60) / std_60
  corr    = Pearson correlation of the two legs' daily returns
A divergence is flagged when |Z| >= 2.2 and corr >= 0.70: Z > 0 means A is rich against B
(SHORT leg A, LONG leg B); Z < 0 the reverse. It is recorded in data/pairs_signals.json for
spread tracking only: no ledger row, no push, no directional equity trade. Each divergence keeps
the date it was first flagged while it stays open.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

log = logging.getLogger(__name__)

PAIRS = [("SHEL.L", "BP.L"), ("HSBA.L", "BARC.L"), ("RIO.L", "AAL.L"), ("AZN.L", "GSK.L"), ("LLOY.L", "NWG.L"),
         ("TSCO.L", "SBRY.L"), ("V", "MA"), ("KO", "PEP"), ("HD", "LOW"), ("XOM", "CVX"), ("GS", "MS"),
         ("LMT", "NOC"), ("UPS", "FDX"), ("PEP", "MDLZ")]
WINDOW = 60
Z_MIN = 2.2
CORR_MIN = 0.70
FILE = "pairs_signals.json"


def _mean_std(xs: list[float]) -> tuple[float, float]:
    m = sum(xs) / len(xs)
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def stats(a: list[tuple[date, float]], b: list[tuple[date, float]], window: int = WINDOW) -> Optional[dict]:
    """Pure: {z, corr, spread, mean, std, sessions, as_of} over the last `window` common sessions."""
    da, db = dict(a), dict(b)
    common = sorted(d for d in set(da) & set(db) if da[d] and db[d] and da[d] > 0 and db[d] > 0)
    if len(common) < window + 1:
        return None
    days = common[-(window + 1):]
    spread = [math.log(da[d]) - math.log(db[d]) for d in days[1:]]
    m, s = _mean_std(spread)
    ra = [da[days[i]] / da[days[i - 1]] - 1 for i in range(1, len(days))]
    rb = [db[days[i]] / db[days[i - 1]] - 1 for i in range(1, len(days))]
    ma, sa = _mean_std(ra)
    mb, sb = _mean_std(rb)
    corr = sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / ((len(ra) - 1) * sa * sb) if sa and sb else None
    return {"z": round((spread[-1] - m) / s, 2) if s else None, "corr": None if corr is None else round(corr, 3),
            "spread": round(spread[-1], 5), "mean": round(m, 5), "std": round(s, 5), "sessions": window,
            "as_of": days[-1].isoformat()}


def classify(a: str, b: str, st: Optional[dict]) -> dict:
    """Pure: one pair's row, with the divergence call when |Z| >= 2.2 and corr >= 0.70."""
    row = {"pair": f"{a} / {b}", "a": a, "b": b, **(st or {}), "divergence": False}
    if not st or st.get("z") is None:
        return {**row, "status": "DATA_MISSING"}
    if st["corr"] is None or st["corr"] < CORR_MIN:
        return {**row, "status": "LOW_CORRELATION"}
    if abs(st["z"]) < Z_MIN:
        return {**row, "status": "IN_RANGE"}
    long_, short = (b, a) if st["z"] > 0 else (a, b)
    return {**row, "status": "DIVERGENCE", "divergence": True, "long": long_, "short": short,
            "note": f"{short} rich vs {long_} (Z {st['z']:+.2f}, corr {st['corr']:.2f}): watch for the spread to revert"}


def _closes(tickers: list[str]) -> dict:
    from .. import scorecard
    start = datetime.now(timezone.utc).date() - timedelta(days=140)
    return {t: [(x[0], x[4]) for x in rows] for t, rows in scorecard.fetch_bars(tickers, start).items()}


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, pairs: Optional[list] = None,
        closes_fn: Callable = _closes) -> dict:
    from ..state import atomic_write_text
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pairs = pairs or PAIRS
    p = Path(data_dir or DATA_DIR) / FILE
    try:
        prev = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        prev = {}
    first = {r["pair"]: r.get("first_flagged") for r in prev.get("pairs") or [] if r.get("divergence")}
    closes = closes_fn(sorted({t for pr in pairs for t in pr}))
    rows = []
    for a, b in pairs:
        r = classify(a, b, stats(closes.get(a) or [], closes.get(b) or []))
        if r["divergence"]:
            r["first_flagged"] = first.get(r["pair"]) or now.date().isoformat()
        rows.append(r)
    from .regime import PAIRS_MULT
    doc = {"run_utc": now.isoformat(timespec="minutes"), "window": WINDOW, "z_min": Z_MIN, "corr_min": CORR_MIN,
           "sizing_mult": PAIRS_MULT, "sizing_note": "market-neutral: 1.0x in BULL, CAUTION and BEAR",
           "mode": "watch-only (no ledger, no push, no directional trade)", "pairs": rows,
           "divergences": [r for r in rows if r["divergence"]]}
    if not dry_run:
        atomic_write_text(p, json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    return {"doc": doc, "written": [] if dry_run else [FILE]}


def report(out: dict) -> str:
    doc = out["doc"]
    lines = [f"Pairs {doc['run_utc']}: {len(doc['divergences'])} divergence(s) of {len(doc['pairs'])} pairs"]
    for r in doc["pairs"]:
        lines.append(f"  {r['pair']}: {r['status']} Z {r.get('z')} corr {r.get('corr')}"
                     + (f" -> LONG {r['long']} / SHORT {r['short']}" if r["divergence"] else ""))
    return "\n".join(lines)
