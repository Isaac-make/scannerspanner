"""US unusual call volume & skew checker: `python -m scanner watch-options [--dry-run]`.

Run at 19:45 UTC (15 minutes before the US close) over the US tickers in config/universe.yaml.
For every listed expiry 7-45 days out (expiry dates normalised to UTC; days to expiry counted
from today's UTC date), yfinance option chains are summed:

  [PRE-JUMP | OPTIONS_SWEEP] when all three hold
    a) near-term call volume >= 500 contracts AND >= 3.0x near-term call open interest
    b) call / put volume ratio > 3.0
    c) the stock's 30-day return is still muted: <= +10% (positioning before the move,
       not a rally being chased)
No expiries in the window, no chains, zero open interest or no price history = DATA_MISSING.
Every yfinance call is wrapped (per-ticker timeout); nothing here can crash the run.

Files: data/options_state.json (14-day dedupe) and data/options_ledger.csv, written atomically.
Push first, record second. --dry-run reads everything and writes / sends nothing.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
import math
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Optional

from .. import config, timing
from . import DATA_MISSING, HIT, NO_SIGNAL, squeeze, store
from .insider import is_us

log = logging.getLogger(__name__)

SWEEP = timing.OPTIONS_SWEEP
DEDUP_DAYS = 14
DEFAULTS = {"min_dte": 7, "max_dte": 45, "min_call_volume": 500, "min_volume_oi_ratio": 3.0,
            "min_call_put_ratio": 3.0, "max_return_30d_pct": 10.0, "workers": 4, "timeout": 60}
LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "call_volume", "call_oi", "volume_oi_ratio", "put_volume",
                 "call_put_ratio", "return_30d_pct", "expiries", "squeeze", "reason", "alerted"]
_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="options")


def _n(x: Any) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(v) or math.isinf(v) else v


def _default_send(title: str, body: str) -> int:
    from ..notify import _send
    return _send(title, body)


# ---------------------------------------------------------------- pure

def expiry_utc(expiry: str) -> datetime:
    """'2027-01-15' -> 2027-01-15 21:00 UTC (US options stop trading at 16:00 New York)."""
    return datetime.combine(date.fromisoformat(expiry[:10]), dtime(21, 0), tzinfo=timezone.utc)


def near_term(expiries: list[str], today: date, lo: int = 7, hi: int = 45) -> list[tuple[str, int]]:
    out = []
    for e in expiries or []:
        try:
            dte = (expiry_utc(e).date() - today).days
        except ValueError:
            continue
        if lo <= dte <= hi:
            out.append((e, dte))
    return out


def return_30d(closes: list[tuple[date, float]], today: date) -> Optional[float]:
    """Pure: % change from the last close on/before today-30d to the latest close."""
    closes = sorted((d, c) for d, c in closes if c and c > 0)
    if not closes:
        return None
    base = [c for d, c in closes if d <= today - timedelta(days=30)]
    if not base:
        return None
    return round((closes[-1][1] / base[-1] - 1) * 100, 2)


def evaluate(ticker: str, chains: list[dict], ret30: Optional[float], cfg: Optional[dict] = None) -> dict:
    """Pure. chains = [{"expiry", "dte", "call_volume", "call_oi", "put_volume"}] already 7-45 DTE."""
    c = {**DEFAULTS, **(cfg or {})}
    out = {"ticker": ticker, "type": SWEEP, "status": NO_SIGNAL, "expiries": ";".join(x["expiry"] for x in chains)}
    if not chains:
        return {**out, "status": DATA_MISSING, "reason": f"no option expiries {c['min_dte']}-{c['max_dte']} DTE"}
    cv, coi, pv = (round(sum(_n(x[k]) for x in chains)) for k in ("call_volume", "call_oi", "put_volume"))
    out.update(call_volume=cv, call_oi=coi, put_volume=pv, return_30d_pct=ret30)
    if coi <= 0:
        return {**out, "status": DATA_MISSING, "reason": "call open interest missing (0)"}
    if ret30 is None:
        return {**out, "status": DATA_MISSING, "reason": "no 30-day price history"}
    vol_oi = round(cv / coi, 2)
    cp = round(cv / pv, 2) if pv > 0 else (math.inf if cv > 0 else 0.0)
    out.update(volume_oi_ratio=vol_oi, call_put_ratio=cp if cp != math.inf else "inf")
    gates = {"call_volume": cv >= c["min_call_volume"], "volume_vs_oi": vol_oi >= c["min_volume_oi_ratio"],
             "call_put": cp > c["min_call_put_ratio"], "muted_30d": ret30 <= c["max_return_30d_pct"]}
    out["gates"] = gates
    failed = [k for k, ok in gates.items() if not ok]
    if failed:
        return {**out, "reason": "failed: " + ", ".join(failed)}
    return {**out, "status": HIT, "reason": f"{cv:,} calls = {vol_oi}x OI, C/P {out['call_put_ratio']}, 30d {ret30:+.1f}%"}


# ---------------------------------------------------------------- yfinance

def _fetch(sym: str, today: date, lo: int, hi: int) -> tuple[list[dict], list[tuple[date, float]]]:
    import yfinance as yf
    t = yf.Ticker(sym)
    chains = []
    for e, dte in near_term(list(t.options or []), today, lo, hi):
        ch = t.option_chain(e)
        chains.append({"expiry": e, "dte": dte, "call_volume": _n(ch.calls["volume"].sum()),
                       "call_oi": _n(ch.calls["openInterest"].sum()), "put_volume": _n(ch.puts["volume"].sum())})
    h = t.history(period="3mo", interval="1d", auto_adjust=False)
    closes = [] if h is None or h.empty else [(ts.date(), _n(c)) for ts, c in h["Close"].items()]
    return chains, closes


def check(company: dict, today: date, cfg: Optional[dict] = None, fetch: Callable = _fetch) -> dict:
    """One ticker, never raises."""
    c = {**DEFAULTS, **(cfg or {})}
    t = company["ticker"]
    try:
        chains, closes = _POOL.submit(fetch, t, today, int(c["min_dte"]), int(c["max_dte"])).result(timeout=c["timeout"])
    except cf.TimeoutError:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"yfinance timeout {c['timeout']}s"}
    except Exception as exc:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"yfinance error: {type(exc).__name__}"}
    try:
        return evaluate(t, chains, return_30d(closes, today), c)
    except Exception as exc:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"error: {type(exc).__name__}"}


# ---------------------------------------------------------------- run

def alert_text(s: dict) -> tuple[str, str]:
    lines = [f"Calls {s['call_volume']:,} today = {s['volume_oi_ratio']}x open interest ({s['call_oi']:,}) "
             f"across {s['expiries'].count(';') + 1} expiries 7-45 DTE",
             f"Call/put volume {s['call_put_ratio']} ({s['put_volume']:,} puts)",
             f"30-day return {s['return_30d_pct']:+.1f}% (still muted)"]
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    return f"{timing.prefix(SWEEP)} {s['ticker']}{squeeze.suffix(s.get('squeeze'))}", "\n".join(lines)


def scan(dry_run: bool = False, now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
         cfg: Optional[dict] = None, fetch: Callable = _fetch, send: Callable = _default_send, data_dir=None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    c = {**DEFAULTS, **(cfg if cfg is not None else (config.settings().get("options") or {}))}
    companies = [x for x in (companies if companies is not None else config.universe()) if is_us(x)]
    sp, lp = store._dir(data_dir) / "options_state.json", store._dir(data_dir) / "options_ledger.csv"
    st = store.load(sp)
    store.prune(st, today, DEDUP_DAYS)
    with cf.ThreadPoolExecutor(max_workers=int(c["workers"])) as ex:
        results = list(ex.map(lambda x: check(x, today, c, fetch), companies))
    hits = [r for r in results if r["status"] == HIT]
    for s in hits:
        s["squeeze"] = squeeze.check(s["ticker"])
    run_utc = now.isoformat(timespec="minutes")
    out = store.alert_new(hits, st, today, DEDUP_DAYS, dry_run, send, alert_text,
                          lambda s, ok: {**s, "date": today.isoformat(), "run_utc": run_utc,
                                         "squeeze": squeeze.ledger_value(s.get("squeeze")), "alerted": ok}, log)
    summary = {"run_utc": run_utc, "dry_run": dry_run, "tickers": len(companies),
               "data_missing": sum(1 for r in results if r["status"] == DATA_MISSING),
               "hits": [store.key(s) for s in hits], **{k: v for k, v in out.items() if k != "rows"}}
    if not dry_run:
        st["last_run"] = summary
        store.append_ledger(out["rows"], lp, LEDGER_FIELDS)
        store.save(st, sp)
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Options {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''}",
             f"  tickers {s['tickers']} | DATA_MISSING {s['data_missing']} | hits {s['hits'] or 'none'}",
             f"  new {s['new'] or 'none'} | suppressed (14d) {s['duplicates_suppressed'] or 'none'} | "
             f"pushes sent {s['pushes_sent']}"]
    top = sorted((r for r in out["results"] if r.get("call_volume")), key=lambda r: -r["call_volume"])[:8]
    for r in top:
        lines.append(f"  {r['ticker']:6} calls {r['call_volume']:>7,} vol/OI {r.get('volume_oi_ratio')} "
                     f"C/P {r.get('call_put_ratio')} 30d {r.get('return_30d_pct')}% {r['status']} {r.get('reason') or ''}")
    return "\n".join(lines)
