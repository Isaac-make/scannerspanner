"""US unusual call volume & skew checker: `python -m scanner watch-options [--dry-run]`.

Run at 19:45 UTC (15 minutes before the US close) over the US tickers in config/universe.yaml.
Every listed expiry 1-90 days out is read (0DTE excluded as noise; expiry dates normalised to
UTC, days to expiry counted from today's UTC date). The stock's 30-day return must still be
muted, <= +10% (positioning before the move, not a rally being chased), and then EITHER

  a) AGGREGATE      1-90 DTE call volume >= 500 contracts AND >= 3.0x the call open interest
                    across those expiries, AND call / put volume > 3.0
  b) SINGLE_STRIKE  one ATM / OTM call strike (spot - 2% <= strike <= spot + 25%) traded >= 300
                    contracts AND >= 4.0x that strike's open interest, AND overall call / put
                    volume > 2.5 (one institutional sweep that the aggregate would dilute).
                    Anti-lottery guardrails: the stock must trade >= $2.00, and a strike whose
                    last contract price is known must be >= $0.10 (an unknown price is not held
                    against it); far-OTM and penny contracts are noise, not positioning.

gives [PRE-JUMP | OPTIONS_SWEEP] (the ledger's `trigger` column says which), but only when, at that
point (trend_earnings_gate), the stock also
  - trades ABOVE its 50-day simple moving average (sweeps that follow an uptrend, not falling knives
    such as VFC, M, BBWI); fewer than 50 closes = DATA_MISSING, and
  - does NOT report earnings within the next 7 trading days (weekdays after today; holidays not
    known): a pre-earnings implied-volatility trap (LOVE's -52% post-earnings collapse). An unknown
    earnings date does not block; the alert reason says "earnings date unknown".
Both apply to new alerts only; the gate's numbers go in the existing `reason` column (the ledger's
columns are unchanged).

Task M learning gates (adapt_gate, after the squeeze lookup; new alerts only):
  - a sweep carrying the squeeze-tension tag (short >= 15% of float AND >= 5.0 days to cover) is
    not alerted, logged or traded (learnings to 2026-12-16: -26.6%, n=2, vs -5.8% untagged). The
    frozen options ledger has no trade_mode column, so "watch only" here means held: it shows in
    the run's summary (`adapt_blocked`), never as a virtual trade;
  - a sweep needs a catalyst for the same ticker in the last 5 trading days (today included):
    a row in this scanner's own catalyst ledgers: MATERIAL_8K, UK_RNS, INSIDER, PEAD, COMMERCE,
    or a Wide-Net FILING / 13D / 13G / CATALYST row (news-, filing- or event-driven; Wide-Net
    SOCIAL / RVOL are not catalysts). No live news query is made.
No expiries in the window, no chains, zero open interest or no price history = DATA_MISSING;
a strike with zero open interest never counts as a 4x sweep (OI 0 is usually missing data).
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
DEFAULTS = {"min_dte": 1, "max_dte": 90, "min_call_volume": 500, "min_volume_oi_ratio": 3.0,
            "min_call_put_ratio": 3.0, "max_return_30d_pct": 10.0,
            "strike_min_volume": 300, "strike_min_volume_oi_ratio": 4.0, "strike_min_call_put_ratio": 2.5,
            "max_otm_pct": 25.0, "min_spot": 2.00, "min_premium": 0.10,
            "atm_band_pct": 2.0, "workers": 4, "timeout": 60,
            "sma_days": 50, "earnings_block_trading_days": 7}
AGGREGATE, SINGLE_STRIKE = "AGGREGATE", "SINGLE_STRIKE"
LEDGER_FIELDS = ["date", "run_utc", "ticker", "type", "call_volume", "call_oi", "volume_oi_ratio", "put_volume",
                 "call_put_ratio", "return_30d_pct", "expiries", "squeeze", "reason", "alerted",
                 "trigger", "strike", "strike_expiry", "strike_volume", "strike_oi", "spot"]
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


def near_term(expiries: list[str], today: date, lo: int = 1, hi: int = 90) -> list[tuple[str, int]]:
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


def sma(closes: list[tuple[date, float]], n: int = 50) -> Optional[float]:
    """Pure: the simple average of the last n closes (None with fewer than n)."""
    xs = [c for _, c in sorted((d, c) for d, c in closes if c and c > 0)]
    return round(sum(xs[-n:]) / n, 4) if len(xs) >= n else None


def trading_days_until(days: Optional[int], today: date) -> Optional[int]:
    """Pure: weekdays in (today, today + days] (exchange holidays are not known here)."""
    if days is None or days < 0:
        return None
    return sum(1 for i in range(1, days + 1) if (today + timedelta(days=i)).weekday() < 5)


def trend_earnings_gate(r: dict, spot: Optional[float], sma50: Optional[float], td_earnings: Optional[int],
                        cfg: Optional[dict] = None) -> dict:
    """Pure: a HIT from evaluate() kept only above its 50-day average and with no earnings in the
    next 7 trading days (see the module docstring); anything else passes through unchanged."""
    if r.get("status") != HIT:
        return r
    c = {**DEFAULTS, **(cfg or {})}
    n, block = int(c["sma_days"]), int(c["earnings_block_trading_days"])
    if sma50 is None or not spot:
        return {**r, "status": DATA_MISSING, "reason": f"{r['reason']}; no {n}-day average (fewer than {n} closes)"}
    if spot <= sma50:
        return {**r, "status": NO_SIGNAL, "reason": f"{r['reason']}; spot {spot:,.2f} at or below its {n}-day average "
                                                     f"{sma50:,.2f}: a falling knife, not an uptrend"}
    if td_earnings is not None and td_earnings <= block:
        return {**r, "status": NO_SIGNAL, "reason": f"{r['reason']}; earnings in {td_earnings} trading day"
                                                     f"{'s' if td_earnings != 1 else ''} (<= {block}): pre-earnings IV trap"}
    when = f"earnings in {td_earnings} trading days" if td_earnings is not None else "earnings date unknown"
    return {**r, "reason": f"{r['reason']}, above {n}d avg {sma50:,.2f}, {when}"}


CATALYST_LEDGERS = {"MATERIAL_8K": ("material_8k_ledger.csv", "date"), "UK_RNS": ("uk_rns_ledger.csv", "date"),
                    "INSIDER": ("insider_ledger.csv", "date"), "PEAD": ("pead_ledger.csv", "date"),
                    "COMMERCE": ("paper_ledger.csv", "entry_date"), "WIDENET": ("widenet_ledger.csv", "date")}
WIDENET_CATALYST_TYPES = {"WIDENET_FILING", "WIDENET_13D", "WIDENET_13G", "WIDENET_CATALYST"}
CATALYST_TRADING_DAYS = 5


def trading_days_since(d: date, today: date) -> int:
    """Pure: weekdays in (d, today]; 0 for today itself (negative never: d after today gives -1)."""
    if d > today:
        return -1
    return sum(1 for i in range(1, (today - d).days + 1) if (d + timedelta(days=i)).weekday() < 5)


def recent_catalysts(ticker: str, today: date, data_dir=None, days: int = CATALYST_TRADING_DAYS) -> list[str]:
    """'ENGINE YYYY-MM-DD' for each catalyst ledger with a row for `ticker` dated within the last
    `days` trading days (today included), newest row per engine. Unreadable ledgers are skipped."""
    from .. import csvlog
    base, out = store._dir(data_dir), []
    for eng, (fname, col) in CATALYST_LEDGERS.items():
        try:
            rows = csvlog.read(base / fname)[1]
        except OSError:
            continue
        best = None
        for r in rows:
            if str(r.get("ticker") or "").upper() != ticker.upper():
                continue
            if eng == "WIDENET" and r.get("type") not in WIDENET_CATALYST_TYPES:
                continue
            try:
                d = date.fromisoformat(str(r.get(col) or "")[:10])
            except ValueError:
                continue
            if 0 <= trading_days_since(d, today) <= days and (best is None or d > best):
                best = d
        if best:
            out.append(f"{eng} {best.isoformat()}")
    return out


def adapt_gate(s: dict, catalysts: list[str]) -> dict:
    """Pure: the Task M learning gates on a sweep HIT (see the module docstring)."""
    if s.get("status") != HIT:
        return s
    sq = s.get("squeeze") or {}
    if sq.get("status") == squeeze.SQUEEZE_TENSION:
        return {**s, "status": NO_SIGNAL, "reason": f"{s['reason']}; squeeze-tension tag: watch only "
                                                    f"(tagged sweeps -26.6% vs -5.8%, learnings 2026-12-16)"}
    if not catalysts:
        return {**s, "status": NO_SIGNAL, "reason": f"{s['reason']}; no catalyst in the last "
                                                    f"{CATALYST_TRADING_DAYS} trading days (naked sweep)"}
    return {**s, "reason": f"{s['reason']}; catalyst: {', '.join(catalysts)}"}


def _known(x: Any) -> Optional[float]:
    """A price that is really there: None for missing / NaN / non-numeric (unlike _n, never 0.0)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def best_strike(chains: list[dict], spot: Optional[float], c: dict) -> Optional[dict]:
    """Pure: the highest-volume call strike between spot - atm_band_pct and spot + max_otm_pct
    that traded >= strike_min_volume and >= strike_min_volume_oi_ratio x its own open interest.
    None if there is none, no spot, the stock is under min_spot, or every candidate's known last
    price is under min_premium (lottery tickets)."""
    if not spot or spot < c["min_spot"]:
        return None
    floor, cap = spot * (1 - c["atm_band_pct"] / 100), spot * (1 + c["max_otm_pct"] / 100)
    best = None
    for x in chains:
        for k in x.get("strikes") or []:
            strike, vol, oi = _n(k.get("strike")), _n(k.get("volume")), _n(k.get("oi"))
            if not floor <= strike <= cap or vol < c["strike_min_volume"] or oi <= 0:
                continue
            last = _known(k.get("last"))
            if last is not None and last < c["min_premium"]:
                continue
            if vol / oi >= c["strike_min_volume_oi_ratio"] and (best is None or vol > best["strike_volume"]):
                best = {"strike": strike, "strike_expiry": x["expiry"], "strike_volume": round(vol),
                        "strike_oi": round(oi), "strike_ratio": round(vol / oi, 2)}
    return best


def evaluate(ticker: str, chains: list[dict], ret30: Optional[float], cfg: Optional[dict] = None,
             spot: Optional[float] = None) -> dict:
    """Pure. chains = [{"expiry", "dte", "call_volume", "call_oi", "put_volume",
    "strikes": [{"strike", "volume", "oi"}] (calls)}], already 1-90 DTE; spot = last close."""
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
    raw_vol_oi = cv / coi  # gates compare the exact ratios; the rounded ones are only for display
    raw_cp = cv / pv if pv > 0 else (math.inf if cv > 0 else 0.0)
    vol_oi, cp = round(raw_vol_oi, 2), (round(raw_cp, 2) if raw_cp != math.inf else math.inf)
    out.update(volume_oi_ratio=vol_oi, call_put_ratio=cp if cp != math.inf else "inf", spot=spot)
    agg = {"call_volume": cv >= c["min_call_volume"], "volume_vs_oi": raw_vol_oi >= c["min_volume_oi_ratio"],
           "call_put": raw_cp > c["min_call_put_ratio"]}
    best = best_strike(chains, spot, c)
    gates = {**agg, "single_strike": best is not None and raw_cp > c["strike_min_call_put_ratio"],
             "muted_30d": ret30 <= c["max_return_30d_pct"]}
    out["gates"] = gates
    if best:
        out.update(best)
    if gates["muted_30d"] and all(agg.values()):
        out["trigger"] = AGGREGATE
    elif gates["muted_30d"] and gates["single_strike"]:
        out["trigger"] = SINGLE_STRIKE
    else:
        failed = [k for k, ok in agg.items() if not ok]
        why = "aggregate failed: " + ", ".join(failed) if failed else "aggregate passed"
        if not gates["single_strike"]:
            why += "; no single-strike sweep" + ("" if spot and spot >= c["min_spot"] else
                                                 " (no spot price)" if not spot else
                                                 f" (stock ${spot:,.2f} < ${c['min_spot']:.2f})") if not best else \
                f"; single strike found but call/put {out['call_put_ratio']} <= {c['strike_min_call_put_ratio']}"
        if not gates["muted_30d"]:
            why += f"; 30d return {ret30:+.1f}% > +{c['max_return_30d_pct']:g}%"
        return {**out, "reason": why}
    if out["trigger"] == AGGREGATE:
        reason = f"{cv:,} calls = {vol_oi}x OI, C/P {out['call_put_ratio']}, 30d {ret30:+.1f}%"
    else:
        reason = (f"${best['strike']:g} call {best['strike_expiry']}: {best['strike_volume']:,} = "
                  f"{best['strike_ratio']}x OI ({best['strike_oi']:,}), C/P {out['call_put_ratio']}, 30d {ret30:+.1f}%")
    return {**out, "status": HIT, "reason": reason}


# ---------------------------------------------------------------- yfinance

def _fetch(sym: str, today: date, lo: int, hi: int) -> tuple[list[dict], list[tuple[date, float]]]:
    import yfinance as yf
    t = yf.Ticker(sym)
    chains = []
    for e, dte in near_term(list(t.options or []), today, lo, hi):
        ch = t.option_chain(e)
        calls = ch.calls
        strikes = [{"strike": _n(k), "volume": _n(v), "oi": _n(o), "last": _known(lp)}
                   for k, v, o, lp in zip(calls["strike"], calls["volume"], calls["openInterest"], calls["lastPrice"])
                   if _n(v) > 0]
        chains.append({"expiry": e, "dte": dte, "call_volume": _n(calls["volume"].sum()),
                       "call_oi": _n(calls["openInterest"].sum()), "put_volume": _n(ch.puts["volume"].sum()),
                       "strikes": strikes})
    from .. import marketdata  # shared, cached daily history (one download per ticker per run)
    closes = [(d, _n(c)) for d, c, _ in marketdata.daily(sym, marketdata.SESSIONS_3MO)]
    return chains, closes


def _earnings_days(ticker: str, now: datetime) -> Optional[int]:
    return timing.next_earnings_days(ticker, now)


def check(company: dict, today: date, cfg: Optional[dict] = None, fetch: Callable = _fetch,
          earnings_fn: Callable = _earnings_days, now: Optional[datetime] = None) -> dict:
    """One ticker, never raises. The earnings date is looked up only for a sweep that would fire."""
    c = {**DEFAULTS, **(cfg or {})}
    t = company["ticker"]
    try:
        chains, closes = _POOL.submit(fetch, t, today, int(c["min_dte"]), int(c["max_dte"])).result(timeout=c["timeout"])
    except cf.TimeoutError:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"yfinance timeout {c['timeout']}s"}
    except Exception as exc:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"yfinance error: {type(exc).__name__}"}
    try:
        good = sorted((d, x) for d, x in closes if x and x > 0)
        spot = good[-1][1] if good else None
        r = evaluate(t, chains, return_30d(closes, today), c, spot=spot)
        if r["status"] != HIT:
            return r
        try:
            days = earnings_fn(t, now or datetime.combine(today, dtime(19, 45), timezone.utc))
        except Exception:
            days = None
        return trend_earnings_gate(r, spot, sma(good, int(c["sma_days"])), trading_days_until(days, today), c)
    except Exception as exc:
        return {"ticker": t, "type": SWEEP, "status": DATA_MISSING, "reason": f"error: {type(exc).__name__}"}


# ---------------------------------------------------------------- run

def alert_text(s: dict) -> tuple[str, str]:
    lines = []
    if s.get("trigger") == SINGLE_STRIKE:
        lines.append(f"Single-strike sweep: ${s['strike']:g} call {s['strike_expiry']}, {s['strike_volume']:,} contracts"
                     f" = {s['strike_ratio']}x its open interest ({s['strike_oi']:,}); spot {s['spot']:,.2f}")
    lines += [f"Calls {s['call_volume']:,} today = {s['volume_oi_ratio']}x open interest ({s['call_oi']:,}) "
              f"across {s['expiries'].count(';') + 1} expiries 1-90 DTE",
              f"Call/put volume {s['call_put_ratio']} ({s['put_volume']:,} puts)",
             f"30-day return {s['return_30d_pct']:+.1f}% (still muted)"]
    if s.get("squeeze"):
        lines.append(squeeze.line(s["squeeze"]))
    return f"{timing.prefix(SWEEP)} {s['ticker']}{squeeze.suffix(s.get('squeeze'))}", "\n".join(lines)


def scan(dry_run: bool = False, now: Optional[datetime] = None, companies: Optional[list[dict]] = None,
         cfg: Optional[dict] = None, fetch: Callable = _fetch, send: Callable = _default_send, data_dir=None,
         earnings_fn: Callable = _earnings_days, catalyst_fn: Optional[Callable] = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    c = {**DEFAULTS, **(cfg if cfg is not None else (config.settings().get("options") or {}))}
    companies = [x for x in (companies if companies is not None else config.universe()) if is_us(x)]
    sp, lp = store._dir(data_dir) / "options_state.json", store._dir(data_dir) / "options_ledger.csv"
    st = store.load(sp)
    store.prune(st, today, DEDUP_DAYS)
    with cf.ThreadPoolExecutor(max_workers=int(c["workers"])) as ex:
        results = list(ex.map(lambda x: check(x, today, c, fetch, earnings_fn, now), companies))
    hits = [r for r in results if r["status"] == HIT]
    cat_fn = catalyst_fn or (lambda t: recent_catalysts(t, today, data_dir))
    for s in hits:
        s["squeeze"] = squeeze.check(s["ticker"])
        try:
            cats = cat_fn(s["ticker"])
        except Exception as exc:  # unreadable ledgers: no catalyst (held, never traded blind)
            log.warning("[WARN] catalyst lookup failed for %s: %s", s["ticker"], type(exc).__name__)
            cats = []
        s.update(adapt_gate(s, cats))
    blocked = [f"{s['ticker']}: {s['reason'].rsplit('; ', 1)[-1]}" for s in hits if s["status"] != HIT]
    hits = [s for s in hits if s["status"] == HIT]
    run_utc = now.isoformat(timespec="minutes")
    out = store.alert_new(hits, st, today, DEDUP_DAYS, dry_run, send, alert_text,
                          lambda s, ok: {**s, "date": today.isoformat(), "run_utc": run_utc,
                                         "squeeze": squeeze.ledger_value(s.get("squeeze")), "alerted": ok}, log)
    summary = {"run_utc": run_utc, "dry_run": dry_run, "tickers": len(companies),
               "data_missing": sum(1 for r in results if r["status"] == DATA_MISSING),
               "hits": [store.key(s) for s in hits], "adapt_blocked": blocked,
               **{k: v for k, v in out.items() if k != "rows"}}
    if not dry_run:
        st["last_run"] = summary
        store.append_ledger(out["rows"], lp, LEDGER_FIELDS)
        store.save(st, sp)
    return {"summary": summary, "results": results}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Options {s['run_utc']}{' (dry run: nothing written or sent)' if s['dry_run'] else ''}",
             f"  tickers {s['tickers']} | DATA_MISSING {s['data_missing']} | hits {s['hits'] or 'none'}",
             f"  held by the learning gates {s.get('adapt_blocked') or 'none'}",
             f"  new {s['new'] or 'none'} | suppressed (14d) {s['duplicates_suppressed'] or 'none'} | "
             f"pushes sent {s['pushes_sent']}"]
    top = sorted((r for r in out["results"] if r.get("call_volume")), key=lambda r: -r["call_volume"])[:8]
    for r in top:
        lines.append(f"  {r['ticker']:6} calls {r['call_volume']:>7,} vol/OI {r.get('volume_oi_ratio')} "
                     f"C/P {r.get('call_put_ratio')} 30d {r.get('return_30d_pct')}% {r['status']} {r.get('reason') or ''}")
    return "\n".join(lines)
