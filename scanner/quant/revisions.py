"""Analyst earnings-revision momentum: `python -m scanner watch-revisions [--dry-run]`.

Runs inside the 21:30 UTC catalyst sweep. For every ticker in config/universe.yaml (the consumer
universe the other engines vote on) and config/qvm_universe.yaml (S&P 500 + FTSE 100) it reads Yahoo's
EPS revision counts (yfinance `Ticker.eps_revisions`) for the current fiscal year (`0y`; the next
quarter `+1q` when the year row is empty) and computes

  30-day Revision Breadth = up_revisions_30d / (up_revisions_30d + down_revisions_30d)

A REVISION_MOMENTUM hit needs all of:
  breadth >= 75%, at least 3 upward revisions in 30 days and at most 1 downward,
  close > 50-day moving average, and a 30-day run-up of at most +15% (not already chased).

Hits go to the isolated data/revisions_ledger.csv (once per ticker per 30 days, stamps in
data/revisions_state.json). Nothing is pushed: the engine is a PRE-JUMP voter for confluence.py
(REVISIONS), and any confluence combination it is part of is held for the 22:45 UTC digest, which
also gets a one-line summary of the day's hits. DATA_MISSING (no revision data, short history)
is counted, never an error.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from ..config import DATA_DIR

log = logging.getLogger(__name__)

TYPE = "REVISION_MOMENTUM"
MIN_BREADTH_PCT = 75.0
MIN_UP = 3
MAX_DOWN = 1
SMA_DAYS = 50
RUNUP_DAYS = 30
MAX_RUNUP_PCT = 15.0
DEDUPE_DAYS = 30
PERIODS = ("0y", "+1q")
LEDGER, STATE = "revisions_ledger.csv", "revisions_state.json"
LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "period", "up_30d", "down_30d", "breadth_pct", "up_7d",
                 "down_7d", "close", "sma50", "runup_30d_pct", "alerted"]


def _int(x) -> Optional[int]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else int(v)


def counts(rev: Optional[dict]) -> Optional[dict]:
    """Pure: {period, up_30d, down_30d, up_7d, down_7d} from an eps_revisions table as
    {period: {upLast30days, downLast30days, upLast7days, downLast7Days}}; the first period in
    PERIODS with any 30-day revision, else None."""
    for p in PERIODS:
        row = (rev or {}).get(p) or {}
        up, down = _int(row.get("upLast30days")), _int(row.get("downLast30days"))
        if up is None and down is None:
            continue
        up, down = up or 0, down or 0
        if up + down == 0:
            continue
        return {"period": p, "up_30d": up, "down_30d": down,
                "up_7d": _int(row.get("upLast7days")) or 0,
                "down_7d": _int(row.get("downLast7Days", row.get("downLast7days"))) or 0}
    return None


def breadth(up: int, down: int) -> Optional[float]:
    """Pure: up / (up + down) as a percentage (None with no revisions)."""
    return round(100.0 * up / (up + down), 1) if up + down else None


def evaluate(rev: Optional[dict], closes: list[tuple[date, float]]) -> dict:
    """Pure: {status: HIT | NO_SIGNAL | DATA_MISSING, reason, ...metrics} for one ticker."""
    c = counts(rev)
    if not c:
        return {"status": "DATA_MISSING", "reason": "no analyst revisions in 30 days"}
    b = breadth(c["up_30d"], c["down_30d"])
    out = {**c, "breadth_pct": b}
    xs = [x[1] for x in closes]
    if len(xs) < SMA_DAYS:
        return {**out, "status": "DATA_MISSING", "reason": f"{len(xs)} closes < {SMA_DAYS}"}
    last, sma = xs[-1], sum(xs[-SMA_DAYS:]) / SMA_DAYS
    day0 = closes[-1][0] - timedelta(days=RUNUP_DAYS)
    base = next((x[1] for x in reversed(closes) if x[0] <= day0), xs[0])
    run = round((last / base - 1) * 100, 2) if base else None
    out.update({"close": round(last, 4), "sma50": round(sma, 4), "runup_30d_pct": run})
    fails = []
    if b < MIN_BREADTH_PCT:
        fails.append(f"breadth {b:.0f}% < {MIN_BREADTH_PCT:.0f}%")
    if c["up_30d"] < MIN_UP:
        fails.append(f"{c['up_30d']} up revisions < {MIN_UP}")
    if c["down_30d"] > MAX_DOWN:
        fails.append(f"{c['down_30d']} down revisions > {MAX_DOWN}")
    if not last > sma:
        fails.append("close not above its 50-day average")
    if run is not None and run > MAX_RUNUP_PCT:
        fails.append(f"30-day run-up {run:+.1f}% > +{MAX_RUNUP_PCT:.0f}%")
    return {**out, "status": "NO_SIGNAL" if fails else "HIT", "reason": "; ".join(fails) or
            f"{c['up_30d']} up / {c['down_30d']} down EPS revisions in 30d ({b:.0f}% breadth), above the 50-day, "
            f"30d {run:+.1f}%"}


def summary(r: dict) -> str:
    return (f"{r['up_30d']} up / {r['down_30d']} down EPS revisions ({r['period']}) in 30d = {r['breadth_pct']:.0f}% "
            f"breadth, 30d {float(r['runup_30d_pct']):+.1f}%")


def _revisions(sym: str) -> Optional[dict]:
    import yfinance as yf
    from .. import limits
    limits.host("yahoo").wait()
    df = yf.Ticker(sym).eps_revisions
    return None if df is None or df.empty else df.to_dict("index")


def _closes(tickers: list[str]) -> dict:
    from .. import scorecard
    start = datetime.now(timezone.utc).date() - timedelta(days=120)
    return {t: [(b[0], b[4]) for b in rows] for t, rows in scorecard.fetch_bars(tickers, start).items()}


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, universe: Optional[list[str]] = None,
        revisions_fn: Callable = _revisions, closes_fn: Callable = _closes, workers: int = 8) -> dict:
    from .. import config, csvlog
    from ..state import atomic_write_text
    from . import universe as qu
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today, run_utc = now.date(), now.isoformat(timespec="minutes")
    d = Path(data_dir or DATA_DIR)
    tickers = universe if universe is not None else sorted({c["ticker"] for c in config.universe()} | set(qu.tickers()))
    closes = closes_fn(tickers)

    def one(t):
        try:
            return t, revisions_fn(t)
        except Exception as exc:
            log.info("eps revisions for %s failed: %s", t, type(exc).__name__)
            return t, None

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        revs = dict(ex.map(one, tickers))
    res = {t: evaluate(revs.get(t), closes.get(t) or []) for t in tickers}
    sp = d / STATE
    try:
        st = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
    except (OSError, ValueError):
        st = {}
    alerted = {k: v for k, v in (st.get("alerted") or {}).items()
               if (today - date.fromisoformat(str(v)[:10])).days < DEDUPE_DAYS}
    hits = sorted((t for t, r in res.items() if r["status"] == "HIT"), key=lambda t: (-res[t]["breadth_pct"], t))
    new = [t for t in hits if f"{TYPE}:{t}" not in alerted]
    rows = [{"date": today.isoformat(), "run_utc": run_utc, "ticker": t, "type": TYPE, "alerted": False,
             **{k: res[t].get(k) for k in LEDGER_FIELDS if k in res[t]}} for t in new]
    near = sorted(((t, r) for t, r in res.items() if r["status"] == "NO_SIGNAL" and (r.get("breadth_pct") or 0) >= 60),
                  key=lambda x: -(x[1]["breadth_pct"] or 0))[:10]
    summ = {"run_utc": run_utc, "dry_run": dry_run, "universe": len(tickers),
            "with_revisions": sum(r["status"] != "DATA_MISSING" or "closes" in r.get("reason", "") for r in res.values()),
            "data_missing": sum(r["status"] == "DATA_MISSING" for r in res.values()), "hits": hits, "new": new,
            "top": [{"ticker": t, **{k: res[t].get(k) for k in ("breadth_pct", "up_30d", "down_30d", "runup_30d_pct")}}
                    for t in hits[:15]],
            "near_misses": [{"ticker": t, "breadth_pct": r["breadth_pct"], "detail": r["reason"]} for t, r in near]}
    if not dry_run:
        if rows:
            lp = d / LEDGER
            old = lp.read_text(encoding="utf-8") if lp.exists() else ""
            atomic_write_text(lp, csvlog.append_text(old, rows, LEDGER_FIELDS))
        alerted.update({f"{TYPE}:{t}": today.isoformat() for t in new})
        atomic_write_text(sp, json.dumps({"alerted": alerted, "last_run": summ}, indent=1, sort_keys=True) + "\n")
    return {"summary": summ, "results": res, "rows": rows}


def digest_line(data_dir=None, today: Optional[date] = None) -> Optional[str]:
    """The 22:45 UTC digest's line for today's revision hits (None when there are none)."""
    from .. import csvlog
    today = today or datetime.now(timezone.utc).date()
    rows = [r for r in csvlog.read(Path(data_dir or DATA_DIR) / LEDGER)[1] if r.get("date") == today.isoformat()]
    if not rows:
        return None
    rows.sort(key=lambda r: -float(r.get("breadth_pct") or 0))
    return (f"Revision momentum today ({len(rows)}): "
            + "; ".join(f"{r['ticker']} {float(r['breadth_pct']):.0f}% ({r['up_30d']}↑/{r['down_30d']}↓)" for r in rows[:6]))


def report(out: dict) -> str:
    s = out["summary"]
    return "\n".join([f"Revisions {s['run_utc']}" + (" (dry run: nothing written)" if s["dry_run"] else ""),
                      f"  universe {s['universe']} | data missing {s['data_missing']} | hits {len(s['hits'])} | new {s['new'] or 'none'}"]
                     + [f"  {x['ticker']}: breadth {x['breadth_pct']}% ({x['up_30d']} up / {x['down_30d']} down), 30d {x['runup_30d_pct']}%"
                        for x in s["top"]])
