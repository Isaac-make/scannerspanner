"""30-day paper ledger scorecard: `python -m scanner scorecard [--dry-run]` (22:45 UTC Mon-Fri).

Fills forward returns into every alert row of the six paper ledgers, in place, so the test window
(ending 2027-01-06) ends with objective numbers:

  COMMERCE    data/paper_ledger.csv      (entry_date)
  INSIDER     data/insider_ledger.csv    (date; INSIDER_CLUSTER + INSIDER_SINGLE_LARGE)
  PEAD        data/pead_ledger.csv       (date)
  UK_RNS      data/uk_rns_ledger.csv     (date)
  OPTIONS     data/options_ledger.csv    (date)
  CONFLUENCE  data/confluence_ledger.csv (date)

Columns added (existing columns are never changed, reordered or dropped; see scanner/csvlog):
  price_0d          entry reference: the close of the first trading session that CLOSES AFTER the
                    alert (US 16:00 New York, London 16:30). The alert time is the row's alert_utc
                    (COMMERCE) or run_utc (catalysts, UK RNS, options, confluence); a row with a
                    date only is taken as alerted at 00:00 UTC that day. An alert after the close
                    enters on the next session, never on a close that printed before the alert.
                    Prices logged by the scanners themselves (entry_price, close) are reference
                    values seen at alert time and are never used as the entry.
  price_Nd, ret_Nd_pct   close N trading sessions after the entry session and % vs price_0d,
                         N = 1, 5, 10, 20; written only once that session has closed
  max_gain_20d_pct  highest high over sessions 1-20 vs price_0d, once session 20 has closed
A filled cell is never overwritten, so a row's numbers are fixed once known.

Prices: one batched yfinance daily OHLC download (auto_adjust off) for every ticker, wrapped in
try/except (a ticker with no data stays blank). Session dates are the exchange's trading dates;
today's bar counts only after that market's close (US 21:15 UTC, London 16:45 UTC), so a
midday run never scores a half-finished session. London `.L` quotes in pence (GBp / GBX) are
divided by 100 before scoring; entry and forward prices come from the same series, so returns
are unit-free (paper_ledger.entry_price stays in the quote's own unit, see quote_currency).

data/scorecard_summary.md: per scanner, alerts, rows scored at +5d, win rate (+5d return > 0%),
average +5d / +10d / +20d return, best and worst ticker (longest horizon available).
--dry-run downloads and computes everything, prints the summary, and writes nothing.
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from . import csvlog
from .config import DATA_DIR
from .state import atomic_write_text

log = logging.getLogger(__name__)

LEDGERS = [("COMMERCE", "paper_ledger.csv", "entry_date"), ("INSIDER", "insider_ledger.csv", "date"),
           ("PEAD", "pead_ledger.csv", "date"), ("UK_RNS", "uk_rns_ledger.csv", "date"),
           ("OPTIONS", "options_ledger.csv", "date"), ("MATERIAL_8K", "material_8k_ledger.csv", "date"),
           ("WIDENET", "widenet_ledger.csv", "date"), ("CONFLUENCE", "confluence_ledger.csv", "date")]
HORIZONS = (1, 5, 10, 20)
SCORE_COLS = csvlog.SCORE_COLS
WINDOW_END = date(2027, 1, 6)
WINDOW_START = WINDOW_END - timedelta(days=30)
SUMMARY = "scorecard_summary.md"
CLOSE_UTC = {"US": dtime(21, 15), "UK": dtime(16, 45)}  # after the close in either DST state


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) or v <= 0 else v


def _date(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def is_uk(ticker: str) -> bool:
    return ticker.upper().endswith(".L")


# ---------------------------------------------------------------- pure

def to_gbp(bars: list[tuple], currency: Optional[str]) -> list[tuple]:
    """Pure: pence (GBp / GBX) OHLC -> GBP; anything else unchanged."""
    if (currency or "") not in ("GBp", "GBX", "GBx"):  # yfinance reports London pence quotes as "GBp"
        return bars
    return [(d, *(None if v is None else v / 100 for v in ohlc)) for d, *ohlc in bars]


def completed(bars: list[tuple], ticker: str, now: datetime) -> list[tuple]:
    """Pure: sorted (date, open, high, low, close) bars, today's dropped until its market closed."""
    now = now.astimezone(timezone.utc)
    cut = CLOSE_UTC["UK" if is_uk(ticker) else "US"]
    out = sorted(b for b in bars if b[0] and _f(b[4]))
    return [b for b in out if b[0] < now.date() or (b[0] == now.date() and now.time() >= cut)]


SESSION_CLOSE = {"US": ("America/New_York", dtime(16, 0)), "UK": ("Europe/London", dtime(16, 30))}
TIME_COLS = ("alert_utc", "run_utc")


def session_close_utc(d: date, ticker: str) -> datetime:
    """Pure: when the session dated `d` closes, in UTC (DST-aware)."""
    from zoneinfo import ZoneInfo
    tz, t = SESSION_CLOSE["UK" if is_uk(ticker) else "US"]
    return datetime.combine(d, t, ZoneInfo(tz)).astimezone(timezone.utc)


def alert_time(row: dict, date_col: str) -> Optional[datetime]:
    """Pure: the row's alert time in UTC: alert_utc / run_utc when logged (and on the row's date),
    else 00:00 UTC on the row's date."""
    d = _date(row.get(date_col))
    if not d:
        return None
    for c in TIME_COLS:
        try:
            t = datetime.fromisoformat(str(row.get(c) or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        if abs((t.astimezone(timezone.utc).date() - d).days) <= 1:
            return t.astimezone(timezone.utc)
    return datetime.combine(d, dtime(0, 0), timezone.utc)


def score_row(row: dict, date_col: str, bars: list[tuple]) -> dict:
    """Pure: the scorecard cells this row can have now (only cells still blank are returned).
    Entry = the close of the first session closing after the alert (no look-ahead)."""
    at = alert_time(row, date_col)
    if not at or not bars:
        return {}
    t = row.get("ticker") or ""
    i0 = next((i for i, b in enumerate(bars) if b[0] >= at.date() and session_close_utc(b[0], t) > at), None)
    if i0 is None:
        return {}
    entry = _f(row.get("price_0d")) or bars[i0][4]
    out = {"price_0d": round(entry, 4)}
    for n in HORIZONS:
        if i0 + n < len(bars):
            px = bars[i0 + n][4]
            out[f"price_{n}d"] = round(px, 4)
            out[f"ret_{n}d_pct"] = round((px / entry - 1) * 100, 2)
    if i0 + 20 < len(bars):
        highs = [b[2] if _f(b[2]) else b[4] for b in bars[i0 + 1:i0 + 21]]
        out["max_gain_20d_pct"] = round((max(highs) / entry - 1) * 100, 2)
    return {k: v for k, v in out.items() if row.get(k) in (None, "")}


def best_ret(row: dict) -> Optional[tuple[float, int]]:
    for n in reversed(HORIZONS):
        v = _f_any(row.get(f"ret_{n}d_pct"))
        if v is not None:
            return v, n
    return None


def _f_any(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def summarize(name: str, rows: list[dict]) -> dict:
    """Pure: one scanner's scorecard line."""
    r5 = [v for v in (_f_any(r.get("ret_5d_pct")) for r in rows) if v is not None]
    avg = lambda n: (lambda xs: round(sum(xs) / len(xs), 2) if xs else None)(
        [v for v in (_f_any(r.get(f"ret_{n}d_pct")) for r in rows) if v is not None])
    ranked = sorted(((b[0], b[1], r["ticker"]) for r in rows if (b := best_ret(r))), key=lambda x: x[0])
    return {"scanner": name, "alerts": len(rows), "scored_5d": len(r5),
            "win_rate_pct": round(100 * sum(v > 0 for v in r5) / len(r5), 1) if r5 else None,
            "avg_5d": avg(5), "avg_10d": avg(10), "avg_20d": avg(20),
            "best": ranked[-1] if ranked else None, "worst": ranked[0] if ranked else None}


def markdown(lines: list[dict], today: date) -> str:
    pct = lambda v: "—" if v is None else f"{v:+.2f}%"
    who = lambda b: "—" if not b else f"{b[2]} {b[0]:+.2f}% ({b[1]}d)"
    day = min(max((today - WINDOW_START).days, 0), 30)
    out = ["# 30-day paper ledger scorecard", "",
           f"As of {today.isoformat()} · test window {WINDOW_START.isoformat()} → {WINDOW_END.isoformat()} "
           f"(day {day} of 30)", "",
           "Return = close of the alert's entry session → close N trading sessions later "
           "(UK in GBP). Win = +5d return > 0%. Best / worst use the longest horizon each row has.", "",
           "| Scanner | Alerts | Scored +5d | Win rate | Avg +5d | Avg +10d | Avg +20d | Best | Worst |",
           "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for s in lines:
        win = "—" if s["win_rate_pct"] is None else f"{s['win_rate_pct']:.1f}%"
        out.append(f"| {s['scanner']} | {s['alerts']} | {s['scored_5d']} | {win} | {pct(s['avg_5d'])} | "
                   f"{pct(s['avg_10d'])} | {pct(s['avg_20d'])} | {who(s['best'])} | {who(s['worst'])} |")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- yfinance

def _currency(ticker: str) -> Optional[str]:
    import yfinance as yf
    try:
        return yf.Ticker(ticker).fast_info.get("currency")
    except Exception as exc:
        log.info("currency lookup failed for %s: %s", ticker, type(exc).__name__)
        return None


def fetch_bars(tickers: list[str], start: date) -> dict[str, list[tuple]]:
    """One batched daily download; {ticker: [(date, open, high, low, close)]}, UK in GBP.
    Never raises: a ticker that fails is simply absent."""
    if not tickers:
        return {}
    import yfinance as yf
    try:
        df = yf.download(tickers, start=start.isoformat(), interval="1d", auto_adjust=False, group_by="ticker",
                         progress=False, threads=True)
    except Exception as exc:
        log.warning("yfinance download failed: %s", type(exc).__name__)
        return {}
    out = {}
    for t in tickers:
        try:
            sub = df[t] if len(tickers) > 1 or t in getattr(df.columns, "levels", [[]])[0] else df
            sub = sub.dropna(subset=["Close"])
            bars = [(ts.date(), _f(o), _f(h), _f(lo), _f(c)) for ts, o, h, lo, c in
                    zip(sub.index, sub["Open"], sub["High"], sub["Low"], sub["Close"])]
        except Exception as exc:
            log.info("no bars for %s: %s", t, type(exc).__name__)
            continue
        if bars:
            out[t] = to_gbp(bars, (_currency(t) or "GBp") if is_uk(t) else "USD")
    return out


# ---------------------------------------------------------------- run

def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None,
        fetch: Callable = fetch_bars) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = Path(data_dir or DATA_DIR)
    ledgers = {}
    for name, fname, col in LEDGERS:
        header, rows = csvlog.read(d / fname)
        ledgers[name] = (fname, col, header, rows)
    dates = [_date(r.get(col)) for _, col, _, rows in ledgers.values() for r in rows]
    dates = [x for x in dates if x]
    tickers = sorted({r["ticker"] for _, _, _, rows in ledgers.values() for r in rows if r.get("ticker")})
    bars = fetch(tickers, min(dates) - timedelta(days=7)) if tickers and dates else {}
    filled, changed_files, lines = 0, [], []
    for name, (fname, col, header, rows) in ledgers.items():
        n = 0
        for r in rows:
            b = completed(bars.get(r.get("ticker"), []), r.get("ticker") or "", now)
            cells = score_row(r, col, b)
            r.update(cells)
            n += len(cells)
        filled += n
        lines.append(summarize(name, rows))
        if n and not dry_run:
            atomic_write_text(d / fname, csvlog.render(csvlog.union(header, SCORE_COLS), rows))
            changed_files.append(fname)
    md = markdown(lines, now.date())
    sp = d / SUMMARY
    if not dry_run and (not sp.exists() or sp.read_text(encoding="utf-8") != md):
        atomic_write_text(sp, md)
        changed_files.append(SUMMARY)
    return {"run_utc": now.isoformat(timespec="minutes"), "dry_run": dry_run, "tickers": len(tickers),
            "priced": len(bars), "cells_filled": filled, "written": changed_files, "summary": lines, "markdown": md}


def report(out: dict) -> str:
    head = (f"Scorecard {out['run_utc']}{' (dry run: nothing written)' if out['dry_run'] else ''}\n"
            f"  tickers {out['tickers']} | priced {out['priced']} | cells filled {out['cells_filled']} | "
            f"written {out['written'] or 'none'}\n")
    return head + out["markdown"]
