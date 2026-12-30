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

data/scorecard_marks.json (a separate file; the ledgers are not touched): every OPEN trade, i.e. a
row whose entry close is known but whose +5d close is not yet in, with the latest completed close
(mark_row, below), so the dashboard can show day-by-day progress between the +1d and +5d cells:
  {"as_of": last session date, "marks": [{"engine", "ticker", "date", "alert_utc", "entry_date",
   "entry_close", "last_date", "last_close", "sessions", "currency"}]}
Prices as in the ledgers (London in GBP). Rewritten only when its content changes.

data/open_trades.json (separate too; written every run, rewritten only when its content changes):
every open alert across the engines, for the dashboard's Open Trades table (open_trade, below):
  {"as_of", "stake_gbp", "friction_pct", "trades": [{"engine", "ticker", "date", "alert_utc", "status":
   "open" | "pending", "currency", "friction_pct", "entry_close", "entry_date", "latest_close",
   "latest_date", "sessions", "ret_pct", "current_ret_pct", "current_value_gbp", "pnl_gbp",
   "entry_close_utc", "note"}], "totals": {"open", "pending", "stake_gbp", "value_gbp", "pnl_gbp"}}
  open     the entry close is in, the +5d close is not: latest_close = the latest completed close,
           current_ret_pct = its return net of the friction buffer (0.15% US / 0.60% London),
           current_value_gbp = £1,000 x (1 + current_ret_pct / 100)
  pending  alerted in the last 7 days, first closing session not printed yet: entry pending,
           0.00% and £1,000.00 until it is
  stopped  the asymmetric exit engine closed it before +5d (below): exit_price / exit_date, the
           return is the exit's, net of friction
`python -m scanner scorecard --open-trades-only` prices and writes data/open_trades.json alone.

Asymmetric exit engine (Task P+Q, exit_path): every open trade carries a live stop, walked session
by session from the entry close over daily highs / lows / closes:
  hard stop        entry - 2.0 x ATR(14), never more than 6.5% below the entry (5.0% while the
                   trade's market is in a BEAR regime, scanner/quant/regime.py)
  breakeven lock   once a close is >= +5.0% above the entry: stop raised to entry + 0.25% + friction
  trailing lock    once a close is >= +10.0%: stop trails 4.0% below the highest close (ratchets up only)
A session whose low reaches the stop closes the trade there (at the open if it gapped through).
The ledgers' +Nd cells and the Scoreboard Verdict are NOT changed by it (the 30-day test ledgers
are frozen); open_trades.json `exit_engine` replays the same rules over every scored trade's first
20 sessions and reports the managed vs. buy-and-hold P&L side by side.

data/learnings.json (separate too; scanner/learnings.py): the Trade Learning & Adaptation
Diagnostics over the rows just scored (hold-time decay, prior run-up, liquidity tier, squeeze tag,
confluence), with each engine's #1 winning sub-filter and #1 parameter adjustment once it has >= 5
scored trades. Read-only over the ledgers; also rendered into data/scorecard_summary.md, the
dashboard and the digest's "Top Learning:" line. Bars are downloaded from 45 days before the first
alert so the 30-day run-up into it can be measured.

Post-Adaptation Cohort (cohort; summary line under the learnings, and on the dashboard below the
Engine Learnings card): the same virtual trades and £1,000 P&L as the Scoreboard Verdict, but only
alerts dated after ADAPTED_ON (2026-12-16, once Tasks J / L / M tightened the rules), all engines
but CONFLUENCE (whose trades repeat its source engines'). The Verdict table itself is unchanged.

Prices: one batched yfinance daily OHLC download (auto_adjust off) for every ticker, wrapped in
try/except (a ticker with no data stays blank). Session dates are the exchange's trading dates;
today's bar counts only after that market's close (US 21:15 UTC, London 16:45 UTC), so a
midday run never scores a half-finished session. London `.L` quotes in pence (GBp / GBX) are
divided by 100 before scoring; entry and forward prices come from the same series, so returns
are unit-free (paper_ledger.entry_price stays in the quote's own unit, see quote_currency).

data/scorecard_summary.md opens with the Scoreboard Verdict (verdicts(), below), then per scanner:
alerts, rows scored at +5d, win rate (+5d return > 0%), average +5d / +10d / +20d return, best and
worst ticker (longest horizon available).

Scoreboard Verdict, per engine (COMMERCE, INSIDER, UK_RNS, OPTIONS_SWEEP, PEAD, MATERIAL_8K, WIDENET,
CONFLUENCE): "is it right or wrong?" without a real trade. Every ledger row is one virtual trade of
£1,000 bought at the entry-session close (price_0d). A round-trip friction / spread buffer is taken
off every return: 0.15% for US stocks, 0.60% for London `.L` stocks (Trading 212 Invest charges no
commission: the buffer is the round-trip bid-ask spread, plus 0.5% UK stamp duty on London buys).
  scored / open   scored = the +5d return is in; open = still waiting for it
  hit +5d / +20d  % of rows with that horizon whose net (after friction) return is > 0
  trade return    the net +20d return once in, else the net +5d return (one number per trade)
  avg win / loss  mean trade return of the winners (> 0) / of the rest (<= 0)
  expectancy      mean trade return per scored signal (= hit% x avg win + miss% x avg loss)
  £1,000 P&L      sum over scored trades of £1,000 x trade return
  verdict         TESTING while < 5 trades are scored; then PROVEN EDGE if expectancy > +0.50%,
                  NO EDGE if expectancy < 0, and TESTING in between (positive but not yet +0.5%).
Virtual trades (trade_rows): one per engine, ticker and alert date (two Form 4s for one company on
one day are one £1,000 trade; the earliest-logged row stands), and never a row whose trade_mode is
WATCH (Wide-Net's confluence-only mode: logged and scored for the record, not traded). The
Scoreboard Verdict, open trades, marks and learnings all use them; the forward-return table counts
every row. The ledgers themselves are never changed by this.
INDEX_INCLUSION (data/index_inclusion_ledger.csv, scanner/catalysts/index_inclusion.py) has its own exit: entered at
the first close after the notice like every trade, but held, without a stop, to the closing price on the effective
inclusion date (score_inclusion), then graded net of friction and vs SPY / ^FTSE over entry_date -> exit_date.
net_auction_pct is the same trade sold one close earlier when the change takes effect at the open (the close in
which index funds actually trade): a diagnostic, not the trade's result. trade_mode BACKFILL rows are priced but
are never virtual trades: not in the verdict, the open trades, sizing or the alpha board.

--dry-run downloads and computes everything, prints the summary, and writes nothing.
"""
from __future__ import annotations

import json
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
           ("WIDENET", "widenet_ledger.csv", "date"), ("INDEX_INCLUSION", "index_inclusion_ledger.csv", "date"),
           ("CONFLUENCE", "confluence_ledger.csv", "date")]
HORIZONS = (1, 5, 10, 20)
SCORE_COLS = csvlog.SCORE_COLS
WINDOW_END = date(2027, 1, 6)
WINDOW_START = WINDOW_END - timedelta(days=30)
SUMMARY = "scorecard_summary.md"
MARKS = "scorecard_marks.json"
OPEN_TRADES = "open_trades.json"
HISTORY_DAYS = 45  # bars from this long before the first alert (learnings: the 30-day run-up into it)
PENDING_DAYS = 7  # an alert still without its first close after this long is a data gap, not a trade
CLOSE_UTC = {"US": dtime(21, 15), "UK": dtime(16, 45)}  # after the close in either DST state
FRICTION_PCT = {"US": 0.15, "UK": 0.60}  # Trading 212 Invest: 0% commission; round-trip bid-ask spread (+ UK 0.5% stamp duty) only
STAKE_GBP = 1000.0
ADAPTED_ON = date(2026, 12, 16)  # Post-Adaptation Cohort: alerts dated after this day
MIN_SCORED, EDGE_PCT = 5, 0.5
PROVEN, TESTING, NO_EDGE = "PROVEN EDGE", "TESTING", "NO EDGE"
ENGINE_NAME = {"OPTIONS": "OPTIONS_SWEEP"}  # scoreboard label of a LEDGERS name (others unchanged)
DATE_COL = {name: col for name, _, col in LEDGERS}
# Disabled as standalone virtual trades (0 allocation, never in open_trades.json): their rows are still
# scored for the record and Wide-Net still votes in CONFLUENCE, silently.
SILENT_ENGINES = ("WIDENET", "OPTIONS_SWEEP")
CATALYST_ENGINES = ("COMMERCE", "MATERIAL_8K", "PEAD", "INSIDER", "UK_RNS", "INDEX_INCLUSION", "CONFLUENCE")
INCLUSION = "INDEX_INCLUSION"
US_BENCH, UK_BENCH = "SPY", "^FTSE"


def bench_for(ticker: str) -> str:
    return UK_BENCH if is_uk(ticker) else US_BENCH


def bench_ret_pct(bench_bars: list[tuple], d0, d1) -> Optional[float]:
    """Pure: the benchmark's close-to-close % from the last close on/before d0 to the last on/before d1."""
    d0, d1 = str(d0)[:10], str(d1)[:10]
    c0 = c1 = None
    for b in bench_bars or []:
        ds = str(b[0])[:10]
        if ds <= d0:
            c0 = b[4]
        if ds <= d1:
            c1 = b[4]
    return None if not c0 or not c1 else round((c1 / c0 - 1) * 100, 3)


def alpha_pct(net_pct: Optional[float], bench_pct: Optional[float]) -> Optional[float]:
    """Pure: alpha = net trade return - benchmark return over identical dates."""
    return None if net_pct is None or bench_pct is None else round(net_pct - bench_pct, 2)


def scored_alpha(row: dict, date_col: str, bars: list[tuple], bench_bars: list[tuple]) -> Optional[dict]:
    """Pure: a scored trade's {net_pct, bench_pct, alpha_pct} over its own entry -> +20d (else +5d) dates."""
    if is_inclusion(row):
        net, b = _f_any(row.get("net_inclusion_pct")), _f_any(row.get("bench_inclusion_pct"))
        return None if net is None or b is None else {"net_pct": round(net, 2), "bench_pct": b, "alpha_pct": alpha_pct(net, b)}
    n = 20 if net_ret(row, 20) is not None else 5 if net_ret(row, 5) is not None else None
    i0 = entry_index(row, date_col, bars) if n else None
    if i0 is None or i0 + n >= len(bars):
        return None
    b = bench_ret_pct(bench_bars, bars[i0][0], bars[i0 + n][0])
    net = trade_ret(row)
    return None if b is None else {"net_pct": round(net, 2), "bench_pct": b, "alpha_pct": alpha_pct(net, b)}


def alpha_board(items: list[dict]) -> dict:
    """Pure: {engine: {trades, net_pct, bench_pct, alpha_pct, beat_pct}} averaged over items
    [{engine, net_pct, bench_pct, alpha_pct}], plus "ALL"."""
    def agg(xs):
        if not xs:
            return {"trades": 0, "net_pct": None, "bench_pct": None, "alpha_pct": None, "beat_pct": None}
        return {"trades": len(xs), "net_pct": round(sum(x["net_pct"] for x in xs) / len(xs), 2),
                "bench_pct": round(sum(x["bench_pct"] for x in xs) / len(xs), 2),
                "alpha_pct": round(sum(x["alpha_pct"] for x in xs) / len(xs), 2),
                "beat_pct": round(100 * sum(x["alpha_pct"] > 0 for x in xs) / len(xs), 1)}
    out = {e: agg([x for x in items if x["engine"] == e]) for e in sorted({x["engine"] for x in items})}
    out["ALL"] = agg(items)
    return out


WATCH = "WATCH"  # trade_mode of a row that is logged and scored but is not a virtual trade
BACKFILL = "BACKFILL"  # ... of one found after the fact: priced like a trade, reported apart, never a virtual trade


def trade_rows(rows: list[dict], date_col: str = "date") -> list[dict]:
    """Pure: the rows that are virtual trades, in their own order: no trade_mode WATCH / BACKFILL row, and one
    per (ticker, alert date): the earliest run_utc of a duplicate group stands. A row without a
    ticker or date is never merged with another."""
    live = [(i, r) for i, r in enumerate(rows) if str(r.get("trade_mode") or "").strip().upper() not in (WATCH, BACKFILL)]
    first: dict = {}
    for i, r in live:
        t, d = str(r.get("ticker") or "").strip().upper(), str(r.get(date_col) or "").strip()[:10]
        k = (t, d) if t and d else ("#", i)
        cur = first.get(k)
        if cur is None or (str(r.get("run_utc") or ""), i) < (str(cur[1].get("run_utc") or ""), cur[0]):
            first[k] = (i, r)
    keep = {i for i, _ in first.values()}
    return [r for i, r in live if i in keep]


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


def is_inclusion(row: dict) -> bool:
    """Pure: an index-inclusion trade (exits at its effective date, not at +5d / +20d)."""
    return row.get("type") == INCLUSION


# Yahoo suffix -> (time zone, end of continuous trading, currency) of the other exchanges an index addition can list on
EXCHANGES = {**{s: ("Europe/Paris", dtime(17, 30), "EUR") for s in (".DE", ".PA", ".AS", ".BR", ".MI", ".MC", ".VI")},
             ".LS": ("Europe/Lisbon", dtime(16, 30), "EUR"), ".IR": ("Europe/Dublin", dtime(16, 28), "EUR"),
             ".HE": ("Europe/Helsinki", dtime(18, 25), "EUR"), ".AT": ("Europe/Athens", dtime(17, 0), "EUR"),
             ".SW": ("Europe/Zurich", dtime(17, 20), "CHF"), ".ST": ("Europe/Stockholm", dtime(17, 25), "SEK"),
             ".CO": ("Europe/Copenhagen", dtime(16, 55), "DKK"), ".OL": ("Europe/Oslo", dtime(16, 20), "NOK"),
             ".WA": ("Europe/Warsaw", dtime(16, 50), "PLN"), ".T": ("Asia/Tokyo", dtime(15, 25), "JPY"),
             ".HK": ("Asia/Hong_Kong", dtime(16, 0), "HKD"), ".KS": ("Asia/Seoul", dtime(15, 20), "KRW"),
             ".NS": ("Asia/Kolkata", dtime(15, 30), "INR"), ".TW": ("Asia/Taipei", dtime(13, 25), "TWD"),
             ".TO": ("America/Toronto", dtime(16, 0), "CAD"), ".AX": ("Australia/Sydney", dtime(16, 0), "AUD")}


def _exchange(ticker: str) -> Optional[tuple]:
    t = (ticker or "").upper()
    return EXCHANGES.get(t[t.rfind("."):]) if "." in t else None


def currency_of(ticker: str) -> str:
    """Pure: the currency prices are shown in (London in pounds)."""
    ex = _exchange(ticker)
    return "GBP" if is_uk(ticker or "") else ex[2] if ex else "USD"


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
    if _exchange(ticker):   # neither London nor US hours: closed once its own session (and closing auction) is over
        return [b for b in out if session_close_utc(b[0], ticker) + timedelta(minutes=20) <= now]
    return [b for b in out if b[0] < now.date() or (b[0] == now.date() and now.time() >= cut)]


SESSION_CLOSE = {"US": ("America/New_York", dtime(16, 0)), "UK": ("Europe/London", dtime(16, 30))}
TIME_COLS = ("alert_utc", "run_utc")


def session_close_utc(d: date, ticker: str) -> datetime:
    """Pure: when the session dated `d` closes, in UTC (DST-aware)."""
    from zoneinfo import ZoneInfo
    ex = _exchange(ticker)
    tz, t = ex[:2] if ex else SESSION_CLOSE["UK" if is_uk(ticker) else "US"]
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


def entry_index(row: dict, date_col: str, bars: list[tuple]) -> Optional[int]:
    """Pure: index in `bars` of the entry session (the first session closing after the alert)."""
    at = alert_time(row, date_col)
    if not at or not bars:
        return None
    t = row.get("ticker") or ""
    return next((i for i, b in enumerate(bars) if b[0] >= at.date() and session_close_utc(b[0], t) > at), None)


def mark_row(row: dict, date_col: str, bars: list[tuple]) -> Optional[dict]:
    """Pure: an open trade's latest completed close: the entry session has closed and the +5d close
    is not in yet (sessions 0-4 after entry). None for a scored row or one still waiting to enter.
    An index-inclusion trade stays open until its effective-date exit instead."""
    inc = is_inclusion(row)
    if _f_any(row.get("net_inclusion_pct" if inc else "ret_5d_pct")) is not None:
        return None
    i0 = entry_index(row, date_col, bars)
    if i0 is None or (not inc and len(bars) - 1 - i0 >= 5):
        return None
    entry, last = _f(row.get("price_0d")) or bars[i0][4], bars[-1]
    t = row.get("ticker") or ""
    return {"ticker": t, "date": str(row.get(date_col) or ""), "alert_utc": alert_time(row, date_col).isoformat(timespec="minutes"),
            "entry_date": bars[i0][0].isoformat(), "entry_close": round(entry, 4),
            "last_date": last[0].isoformat(), "last_close": round(last[4], 4), "sessions": len(bars) - 1 - i0,
            "currency": currency_of(t)}


def next_close_utc(at: datetime, ticker: str) -> Optional[datetime]:
    """Pure: the first weekday session close after `at` (exchange holidays are not known here)."""
    d = at.astimezone(timezone.utc).date()
    for _ in range(10):
        if d.weekday() < 5 and session_close_utc(d, ticker) > at:
            return session_close_utc(d, ticker)
        d += timedelta(days=1)
    return None


def pending_note(close: Optional[datetime], now: datetime) -> str:
    """Pure: how an alert awaiting its first close is shown ("Pending today's close" on the day)."""
    if close is None:
        return "Pending the next close"
    if close > now:
        return "Pending today's close" if close.date() == now.date() else f"Pending the {close:%a} {close.day} {close:%b} close"
    return "Pending: entry close not priced yet"


STOP_ATR_MULT, STOP_MAX_PCT = 2.0, 6.5
BREAKEVEN_AT_PCT, BREAKEVEN_LOCK_PCT = 5.0, 0.25
TRAIL_AT_PCT, TRAIL_PCT = 10.0, 4.0
ATR_N = 14


def atr_at(bars: list[tuple], i: int, n: int = ATR_N) -> Optional[float]:
    """Pure: the n-session average true range over bars[(d, o, h, l, c)] ending at index i (absolute)."""
    if i is None or i < 1:
        return None
    lo = max(1, i - n + 1)
    trs = []
    for k in range(lo, i + 1):
        h, l, pc = _f(bars[k][2]), _f(bars[k][3]), _f(bars[k - 1][4])
        if h is None or l is None or pc is None:
            continue
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs) if trs else None


def exit_path(entry: float, path: list[tuple], atr: Optional[float], friction_pct: float,
              max_loss_pct: float = STOP_MAX_PCT) -> dict:
    """Pure: walk the sessions after the entry close through the stop rules (module docstring).
    max_loss_pct: the hard-stop cap (6.5%; 5.0% for an open trade while its market is in BEAR).
    {status: open | stopped, stop, stage: HARD | BREAKEVEN | TRAIL, high_close, exit_price, exit_date}."""
    hard = entry * (1 - max_loss_pct / 100)
    stop = max(entry - STOP_ATR_MULT * atr, hard) if atr else hard
    stage, high = "HARD", entry
    for b in path:
        o, l, c = _f(b[1]), _f(b[3]), _f(b[4])
        if l is not None and l <= stop:
            px = o if o is not None and o < stop else stop
            return {"status": "stopped", "stop": round(stop, 4), "stage": stage, "high_close": round(high, 4),
                    "exit_price": round(px, 4), "exit_date": b[0].isoformat() if hasattr(b[0], "isoformat") else str(b[0])}
        if c is None:
            continue
        high = max(high, c)
        gain = (c / entry - 1) * 100
        if stage == "TRAIL" or gain >= TRAIL_AT_PCT:
            if high * (1 - TRAIL_PCT / 100) > stop or stage != "TRAIL":
                stop, stage = max(stop, high * (1 - TRAIL_PCT / 100)), "TRAIL"
        elif gain >= BREAKEVEN_AT_PCT:
            be = entry * (1 + (BREAKEVEN_LOCK_PCT + friction_pct) / 100)
            if be > stop:
                stop, stage = be, "BREAKEVEN"
    return {"status": "open", "stop": round(stop, 4), "stage": stage, "high_close": round(high, 4),
            "exit_price": None, "exit_date": None}


def managed_trade(row: dict, date_col: str, bars: list[tuple], horizon: int = 20) -> Optional[dict]:
    """Pure: one scored trade replayed through exit_path over its first `horizon` sessions:
    {ticker, held_ret_pct (the ledger's trade_ret), managed_ret_pct, stage, stopped}."""
    held = trade_ret(row)
    i0 = entry_index(row, date_col, bars)
    if held is None or i0 is None:
        return None
    entry = _f(row.get("price_0d")) or _f(bars[i0][4])
    n = 20 if net_ret(row, 20) is not None else 5
    path = bars[i0 + 1:i0 + 1 + min(n, horizon)]
    if not entry or not path:
        return None
    fr = friction(row.get("ticker") or "")
    e = exit_path(entry, path, atr_at(bars, i0), fr)
    managed = (e["exit_price"] / entry - 1) * 100 - fr if e["status"] == "stopped" else held
    return {"ticker": row.get("ticker"), "date": str(row.get(date_col) or ""), "held_ret_pct": round(held, 2),
            "managed_ret_pct": round(managed, 2), "stage": e["stage"], "stopped": e["status"] == "stopped"}


def exit_summary(trades: list[dict]) -> dict:
    """Pure: managed vs buy-and-hold over the replayed trades (£1,000 per trade)."""
    held = sum(STAKE_GBP * t["held_ret_pct"] / 100 for t in trades)
    man = sum(STAKE_GBP * t["managed_ret_pct"] / 100 for t in trades)
    worst = sorted(trades, key=lambda t: t["held_ret_pct"])[:3]
    return {"trades": len(trades), "stopped": sum(t["stopped"] for t in trades),
            "held_pnl_gbp": round(held, 2), "managed_pnl_gbp": round(man, 2), "saved_gbp": round(man - held, 2),
            "rules": {"hard_stop": f"2.0x ATR(14), max -{STOP_MAX_PCT}%", "breakeven": f"+{BREAKEVEN_AT_PCT}% -> entry + {BREAKEVEN_LOCK_PCT}% + friction",
                      "trail": f"+{TRAIL_AT_PCT}% -> {TRAIL_PCT}% below the highest close"},
            "worst_held": worst}


def open_trade(row: dict, date_col: str, bars: list[tuple], now: datetime, regime: Optional[str] = None) -> Optional[dict]:
    """Pure: one ledger row as an open trade (see the module docstring), or None when it is scored
    (+5d in) or too old to be waiting for its first close."""
    inc = is_inclusion(row)
    if _f_any(row.get("net_inclusion_pct" if inc else "ret_5d_pct")) is not None:
        return None
    at = alert_time(row, date_col)
    if not at:
        return None
    t = row.get("ticker") or ""
    fr = friction(t)
    base = {"ticker": t, "date": str(row.get(date_col) or ""), "alert_utc": at.isoformat(timespec="minutes"),
            "currency": currency_of(t), "friction_pct": fr}
    if inc:
        base.update({k: row.get(k) for k in ("index_name", "index_tier", "effective_date", "effective_timing", "effective_stated")})
    m = mark_row(row, date_col, bars)
    if m:
        i0 = entry_index(row, date_col, bars)
        from .quant.regime import stop_max_pct
        ex = ({"status": "open", "stop": None, "stage": None, "high_close": None, "exit_date": None} if inc   # held to the effective date
              else exit_path(m["entry_close"], bars[i0 + 1:], atr_at(bars, i0), fr, stop_max_pct(regime)))
        last = ex["exit_price"] if ex["status"] == "stopped" else m["last_close"]
        ret = (last / m["entry_close"] - 1) * 100
        net = ret - fr
        note = (f"stopped {ex['exit_date'][5:]} ({ex['stage'].lower()} stop)" if ex["status"] == "stopped"
                else f"day {m['sessions']}" if m["sessions"] else "entry day")
        return {**base, "status": "stopped" if ex["status"] == "stopped" else "open", "entry_close": m["entry_close"],
                "entry_date": m["entry_date"], "latest_close": round(last, 4),
                "latest_date": ex["exit_date"] or m["last_date"], "sessions": m["sessions"],
                "ret_pct": round(ret, 2), "current_ret_pct": round(net, 2),
                "current_value_gbp": round(STAKE_GBP * (1 + net / 100), 2), "pnl_gbp": round(STAKE_GBP * net / 100, 2),
                "entry_close_utc": session_close_utc(date.fromisoformat(m["entry_date"]), t).isoformat(timespec="minutes"),
                "stop_price": ex["stop"], "stop_stage": ex["stage"], "high_close": ex["high_close"], "note": note}
    if entry_index(row, date_col, bars) is not None or (now - at).days > PENDING_DAYS:
        return None  # entered but +5d not yet written (a gap), or never priced: not a live trade
    close = next_close_utc(at, t)
    return {**base, "status": "pending", "entry_close": None, "entry_date": None, "latest_close": None,
            "latest_date": None, "sessions": 0, "ret_pct": 0.0, "current_ret_pct": 0.0,
            "current_value_gbp": STAKE_GBP, "pnl_gbp": 0.0,
            "entry_close_utc": close.isoformat(timespec="minutes") if close else None, "note": pending_note(close, now)}


def open_trades_doc(trades: list[dict]) -> dict:
    """Pure: the data/open_trades.json document, newest alert first, with portfolio totals."""
    trades = sorted(trades, key=lambda x: (x["alert_utc"], x["ticker"]), reverse=True)
    return {"as_of": max((x["latest_date"] for x in trades if x["latest_date"]), default=None),
            "stake_gbp": STAKE_GBP, "friction_pct": FRICTION_PCT, "trades": trades,
            "totals": {"open": sum(x["status"] == "open" for x in trades),
                       "pending": sum(x["status"] == "pending" for x in trades),
                       "stopped": sum(x["status"] == "stopped" for x in trades),
                       "stake_gbp": round(STAKE_GBP * len(trades), 2),
                       "value_gbp": round(sum(x["current_value_gbp"] for x in trades), 2),
                       "pnl_gbp": round(sum(x["pnl_gbp"] for x in trades), 2)}}


def score_row(row: dict, date_col: str, bars: list[tuple]) -> dict:
    """Pure: the scorecard cells this row can have now (only cells still blank are returned).
    Entry = the close of the first session closing after the alert (no look-ahead)."""
    i0 = entry_index(row, date_col, bars)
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


def inclusion_dates(rows: list[dict]) -> dict[int, str]:
    """Pure: {id(row): effective date} for the additions whose date a later INDEX_INCLUSION_UPDATE row moved."""
    out = {}
    ups = sorted((r for r in rows if r.get("type") == INCLUSION + "_UPDATE"), key=lambda r: str(r.get("run_utc") or ""))
    for r in rows:
        if not is_inclusion(r) or _f_any(r.get("net_inclusion_pct")) is not None:
            continue
        for u in ups:
            if (u.get("ticker"), u.get("index_name")) == (r.get("ticker"), r.get("index_name")) and str(u.get("date")) >= str(r.get("date")) \
                    and u.get("effective_date"):
                out[id(r)] = u["effective_date"]
    return out


def score_inclusion(row: dict, date_col: str, bars: list[tuple], bench_bars: list[tuple], effective: Optional[str] = None) -> dict:
    """Pure: an index-inclusion row's exit cells (csvlog.INCLUSION_COLS), all at once, when the effective-date session has
    closed: sold at that day's close (the next session's when the exchange was shut that day). {} until then, once
    scored, or when the entry close is not before the exit."""
    eff, i0 = _date(effective or row.get("effective_date")), entry_index(row, date_col, bars)
    if not is_inclusion(row) or eff is None or i0 is None or _f_any(row.get("net_inclusion_pct")) is not None:
        return {}
    i1 = next((i for i, b in enumerate(bars) if b[0] >= eff), None)
    if i1 is None or i1 <= i0:
        return {}
    entry, fr = _f(row.get("price_0d")) or bars[i0][4], friction(row.get("ticker") or "")
    net = lambda i: round((bars[i][4] / entry - 1) * 100 - fr, 2)  # noqa: E731
    bench = bench_ret_pct(bench_bars, bars[i0][0], bars[i1][0])
    auction = i1 if row.get("effective_timing") == "CLOSE" else i1 - 1
    return {"entry_date": bars[i0][0].isoformat(), "exit_date": bars[i1][0].isoformat(), "exit_price": round(bars[i1][4], 4),
            "net_inclusion_pct": net(i1), "bench_inclusion_pct": bench, "alpha_inclusion_pct": alpha_pct(net(i1), bench),
            "net_auction_pct": net(auction) if auction > i0 else None}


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
    """Pure: one scanner's scorecard line (rows found after the fact and date-change notes are not alerts)."""
    rows = [r for r in rows if r.get("trade_mode") != BACKFILL and not str(r.get("type") or "").endswith("_UPDATE")]
    r5 = [v for v in (_f_any(r.get("ret_5d_pct")) for r in rows) if v is not None]
    avg = lambda n: (lambda xs: round(sum(xs) / len(xs), 2) if xs else None)(
        [v for v in (_f_any(r.get(f"ret_{n}d_pct")) for r in rows) if v is not None])
    ranked = sorted(((b[0], b[1], r["ticker"]) for r in rows if (b := best_ret(r))), key=lambda x: x[0])
    return {"scanner": name, "alerts": len(rows), "scored_5d": len(r5),
            "win_rate_pct": round(100 * sum(v > 0 for v in r5) / len(r5), 1) if r5 else None,
            "avg_5d": avg(5), "avg_10d": avg(10), "avg_20d": avg(20),
            "best": ranked[-1] if ranked else None, "worst": ranked[0] if ranked else None}


def friction(ticker: str) -> float:
    return FRICTION_PCT["UK" if is_uk(ticker or "") else "US"]


def net_ret(row: dict, n: int) -> Optional[float]:
    """Pure: the row's +n session return after the round-trip friction buffer (None until scored)."""
    v = _f_any(row.get(f"ret_{n}d_pct"))
    return None if v is None else v - friction(row.get("ticker") or "")


def trade_ret(row: dict) -> Optional[float]:
    """Pure: one virtual trade's net return: +20d once in, else +5d, else None (open). An index-inclusion trade's is
    the one at its effective-date close."""
    if is_inclusion(row):
        return _f_any(row.get("net_inclusion_pct"))
    v = net_ret(row, 20)
    return v if v is not None else net_ret(row, 5)


def verdict_badge(scored: int, expectancy: Optional[float]) -> str:
    if scored < MIN_SCORED or expectancy is None:
        return TESTING
    if expectancy > EDGE_PCT:
        return PROVEN
    if expectancy < 0:
        return NO_EDGE
    return TESTING


def verdict(name: str, rows: list[dict]) -> dict:
    """Pure: one engine's Scoreboard Verdict line (see the module docstring), over its trade_rows."""
    rows = trade_rows(rows, DATE_COL.get(name, "date"))
    rate = lambda xs: round(100 * sum(v > 0 for v in xs) / len(xs), 1) if xs else None
    mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    n5 = [v for v in (net_ret(r, 5) for r in rows) if v is not None]
    n20 = [v for v in (net_ret(r, 20) for r in rows) if v is not None]
    trades = [v for v in (trade_ret(r) for r in rows) if v is not None]
    wins, losses = [v for v in trades if v > 0], [v for v in trades if v <= 0]
    exp = mean(trades)
    return {"engine": ENGINE_NAME.get(name, name), "alerts": len(rows), "scored": len(trades),
            "open": len(rows) - len(trades), "scored_20d": len(n20), "wins": len(wins),
            "hit_5d_pct": rate(n5), "hit_20d_pct": rate(n20), "avg_win_pct": mean(wins), "avg_loss_pct": mean(losses),
            "expectancy_pct": exp, "pnl_gbp": round(sum(STAKE_GBP * v / 100 for v in trades), 2),
            "verdict": verdict_badge(len(trades), exp)}


def cohort(ledgers: list[tuple[str, list[dict]]], since: date = ADAPTED_ON) -> dict:
    """Pure: the Post-Adaptation Cohort: virtual trades alerted after `since`, every engine but
    CONFLUENCE, scored exactly as verdict() scores them."""
    vs = []
    for name, rows in ledgers:
        if name == "CONFLUENCE":
            continue
        col = DATE_COL.get(name, "date")
        vs.append(verdict(name, [r for r in rows if str(r.get(col) or "")[:10] > since.isoformat()]))
    alerts, scored, wins = (sum(v[k] for v in vs) for k in ("alerts", "scored", "wins"))
    return {"since": since.isoformat(), "alerts": alerts, "scored": scored, "open": alerts - scored, "wins": wins,
            "win_rate_pct": round(100 * wins / scored, 1) if scored else None,
            "pnl_gbp": round(sum(v["pnl_gbp"] for v in vs), 2),
            "engines": {v["engine"]: v["alerts"] for v in vs if v["alerts"]}}


def cohort_line(c: Optional[dict]) -> str:
    """Pure: 'Post-Adaptation Cohort (Alerts After 2026-12-16): ...' (also the dashboard's wording)."""
    if not c:
        return ""
    head = f"Post-Adaptation Cohort (Alerts After {c['since']}): "
    if not c["alerts"]:
        return head + "no alerts yet under the adapted rules."
    rate = "—" if c["win_rate_pct"] is None else f"{c['win_rate_pct']:.1f}%"
    return (head + f"{c['wins']}/{c['scored']} scored trades won ({rate}) · simulated £{STAKE_GBP:,.0f}/alert P&L "
            f"{gbp(c['pnl_gbp'])} · {c['open']} open of {c['alerts']} alerts")


def verdicts(data_dir=None) -> list[dict]:
    """The Scoreboard Verdict for every engine, from the ledgers as committed (no network)."""
    d = Path(data_dir or DATA_DIR)
    return [verdict(name, csvlog.read(d / fname)[1]) for name, fname, _ in LEDGERS]


def gbp(v: Optional[float]) -> str:
    if v is None:
        return "—"
    return f"{'-' if v < 0 else '+'}£{abs(v):,.2f}"


def verdict_markdown(vs: list[dict]) -> list[str]:
    pct = lambda v: "—" if v is None else f"{v:+.2f}%"
    rate = lambda v: "—" if v is None else f"{v:.1f}%"
    total = sum(v["pnl_gbp"] for v in vs)
    out = ["## Scoreboard Verdict", "",
           f"Virtual £{STAKE_GBP:,.0f} per alert, bought at the entry-session close; returns net of a round-trip "
           f"friction buffer of {FRICTION_PCT['US']:.2f}% (US) / {FRICTION_PCT['UK']:.2f}% (UK `.L`). Trade return = net "
           f"+20d once in, else net +5d. Verdict: {PROVEN} = expectancy > +{EDGE_PCT:.2f}% with >= {MIN_SCORED} scored; "
           f"{NO_EDGE} = negative expectancy with >= {MIN_SCORED} scored; otherwise {TESTING}.", "",
           "| Engine | Alerts | Scored / Open | Hit +5d | Hit +20d | Avg win | Avg loss | Expectancy | £1,000/alert P&L | Verdict |",
           "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for v in vs:
        out.append(f"| {v['engine']} | {v['alerts']} | {v['scored']} / {v['open']} | {rate(v['hit_5d_pct'])} | "
                   f"{rate(v['hit_20d_pct'])} | {pct(v['avg_win_pct'])} | {pct(v['avg_loss_pct'])} | "
                   f"{pct(v['expectancy_pct'])} | {gbp(v['pnl_gbp'])} | **{v['verdict']}** |")
    out += ["", f"All engines: {sum(v['wins'] for v in vs)}/{sum(v['scored'] for v in vs)} winning trades, "
                f"simulated P&L {gbp(total)}.", ""]
    return out


def standings(vs: list[dict]) -> tuple[str, str]:
    """Pure: the two Scoreboard Standings lines of the 22:45 UTC digest (wins/scored, £ P&L)."""
    short = {"COMMERCE": "COM", "INSIDER": "INS", "UK_RNS": "RNS", "OPTIONS_SWEEP": "OPT", "PEAD": "PEAD",
             "MATERIAL_8K": "8K", "WIDENET": "WN", "INDEX_INCLUSION": "IDX", "CONFLUENCE": "CONF"}
    total = sum(v["pnl_gbp"] for v in vs)
    a = "Scoreboard W/scored: " + " ".join(f"{short.get(v['engine'], v['engine'])} {v['wins']}/{v['scored']}" for v in vs)
    b = (f"Sim £{STAKE_GBP:,.0f}/alert P&L: {gbp(total)} total | "
         + " ".join(f"{short.get(v['engine'], v['engine'])} {gbp(v['pnl_gbp'])}" for v in vs if v["scored"])).rstrip(" |")
    return a, b


def markdown(lines: list[dict], today: date, vs: Optional[list[dict]] = None,
             learn: Optional[dict] = None, coh: Optional[dict] = None) -> str:
    pct = lambda v: "—" if v is None else f"{v:+.2f}%"
    who = lambda b: "—" if not b else f"{b[2]} {b[0]:+.2f}% ({b[1]}d)"
    day = min(max((today - WINDOW_START).days, 0), 30)
    out = ["# 30-day paper ledger scorecard", "",
           f"As of {today.isoformat()} · test window {WINDOW_START.isoformat()} → {WINDOW_END.isoformat()} "
           f"(day {day} of 30)", ""]
    if vs:
        out += verdict_markdown(vs)
        if learn:
            from .learnings import markdown as learn_md
            out += learn_md(learn)
        if coh:
            out += [cohort_line(coh), ""]
        out += ["## Forward returns", ""]
    out += [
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


def fetch_bars(tickers: list[str], start: date, adjusted: bool = False) -> dict[str, list[tuple]]:
    """One batched daily download; {ticker: [(date, open, high, low, close)]}, UK in GBP.
    adjusted: dividend- and split-adjusted OHLC (yfinance auto_adjust=True, i.e. Adj Close) for total
    returns (the QVM core portfolio); the signal scorecard keeps the quoted closes.
    Never raises: a ticker that fails is simply absent."""
    if not tickers:
        return {}
    import yfinance as yf
    try:
        df = yf.download(tickers, start=start.isoformat(), interval="1d", auto_adjust=adjusted, group_by="ticker",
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
        fetch: Callable = fetch_bars, open_trades_only: bool = False) -> dict:
    """Score every ledger and write the files above. open_trades_only: compute everything, write
    data/open_trades.json alone (no ledger cell, summary or marks file is touched)."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    write = not dry_run and not open_trades_only
    d = Path(data_dir or DATA_DIR)
    ledgers = {}
    for name, fname, col in LEDGERS:
        header, rows = csvlog.read(d / fname)
        ledgers[name] = (fname, col, header, rows)
    dates = [_date(r.get(col)) for _, col, _, rows in ledgers.values() for r in rows]
    dates = [x for x in dates if x]
    tickers = sorted({r["ticker"] for _, _, _, rows in ledgers.values() for r in rows if r.get("ticker")})
    bars = fetch(tickers + [US_BENCH, UK_BENCH], min(dates) - timedelta(days=HISTORY_DAYS)) if tickers and dates else {}
    bench = {k: completed(bars.pop(k, []), "" if k == US_BENCH else "X.L", now) for k in (US_BENCH, UK_BENCH)}
    filled, changed_files, lines, vs, marks, opens, cbars, managed = 0, [], [], [], [], [], {}, []
    graded = []   # vs-benchmark alpha of every scored catalyst trade
    from .quant.regime import for_ticker as rg_for, load as rg_load
    regime_doc = rg_load(d)   # yesterday's data/regime.json (the sizer refreshes it after this run)
    for name, (fname, col, header, rows) in ledgers.items():
        n, trades = 0, {id(r) for r in trade_rows(rows, col)}
        moved = inclusion_dates(rows) if name == INCLUSION else {}
        for r in rows:
            b = completed(bars.get(r.get("ticker"), []), r.get("ticker") or "", now)
            cbars[r.get("ticker") or ""] = b
            bb = bench.get(bench_for(r.get("ticker") or "")) or []
            cells = score_row(r, col, b)  # every row is scored (watch-only and duplicates too) ...
            if name == INCLUSION:
                cells.update(score_inclusion({**r, **cells}, col, b, bb, moved.get(id(r))))
            r.update(cells)
            n += len(cells)
            if id(r) not in trades:  # ... but only a virtual trade is marked or shown as an open trade
                continue
            m = mark_row(r, col, b)
            if m:
                marks.append({"engine": ENGINE_NAME.get(name, name), **m})
            eng = ENGINE_NAME.get(name, name)
            if eng in SILENT_ENGINES:   # scored above, never a standalone virtual trade
                continue
            sa = scored_alpha(r, col, b, bb) if eng in CATALYST_ENGINES else None
            if sa:
                graded.append({"engine": eng, **sa})
            o = open_trade({**r, "effective_date": moved[id(r)]} if id(r) in moved else r, col, b, now, rg_for(regime_doc, r.get("ticker") or ""))
            if o and o.get("entry_date"):
                bp = bench_ret_pct(bb, o["entry_date"], o["latest_date"])
                o = {**o, "benchmark": bench_for(o["ticker"]), "bench_ret_pct": bp, "alpha_pct": alpha_pct(o["current_ret_pct"], bp)}
            if o:
                opens.append({"engine": ENGINE_NAME.get(name, name), **o})
            elif name not in ("CONFLUENCE", INCLUSION):   # repeats its sources' trades / exits on its date, not a stop
                mt = managed_trade(r, col, b)
                if mt:
                    managed.append({"engine": ENGINE_NAME.get(name, name), **mt})
        filled += n
        lines.append(summarize(name, rows))
        vs.append(verdict(name, rows))
        if n and write:
            atomic_write_text(d / fname, csvlog.render(csvlog.union(header, SCORE_COLS + (csvlog.INCLUSION_COLS if name == INCLUSION else [])), rows))
            changed_files.append(fname)
    try:  # diagnostics only: a failure here never stops the scoring above from being written
        from . import learnings
        learn = learnings.analyze([(name, col, rows) for name, (_, col, _, rows) in ledgers.items()], cbars,
                                  learnings.universe_caps(d), now.date())
    except Exception as exc:
        log.warning("[WARN] learnings unavailable: %s: %s", type(exc).__name__, exc)
        learn = None
    if learn and write:
        ltext, lp = json.dumps(learn, indent=1, ensure_ascii=False) + "\n", d / learnings.LEARNINGS
        if not lp.exists() or lp.read_text(encoding="utf-8") != ltext:
            atomic_write_text(lp, ltext)
            changed_files.append(learnings.LEARNINGS)
    coh = cohort([(name, rows) for name, (_, _, _, rows) in ledgers.items()])
    md = markdown(lines, now.date(), vs, learn, coh)
    sp = d / SUMMARY
    if write and (not sp.exists() or sp.read_text(encoding="utf-8") != md):
        atomic_write_text(sp, md)
        changed_files.append(SUMMARY)
    marks_doc = {"as_of": max((m["last_date"] for m in marks), default=None), "marks": marks}
    mtext, mp = json.dumps(marks_doc, indent=1, ensure_ascii=False) + "\n", d / MARKS
    if write and (not mp.exists() or mp.read_text(encoding="utf-8") != mtext):
        atomic_write_text(mp, mtext)
        changed_files.append(MARKS)
    live = [{"engine": o["engine"], "net_pct": o["current_ret_pct"], "bench_pct": o["bench_ret_pct"], "alpha_pct": o["alpha_pct"]}
            for o in opens if o.get("alpha_pct") is not None]
    odoc = {**open_trades_doc(opens), "exit_engine": exit_summary(managed), "silent_engines": list(SILENT_ENGINES),
            "alpha_vs_benchmark": {"benchmarks": {"US": US_BENCH, "UK": UK_BENCH},
                                   "rule": "alpha = net trade return - benchmark return over identical dates",
                                   "scored": alpha_board(graded), "open": alpha_board(live)}}
    otext, op = json.dumps(odoc, indent=1, ensure_ascii=False) + "\n", d / OPEN_TRADES
    if not dry_run and (not op.exists() or op.read_text(encoding="utf-8") != otext):
        atomic_write_text(op, otext)
        changed_files.append(OPEN_TRADES)
    return {"run_utc": now.isoformat(timespec="minutes"), "dry_run": dry_run, "tickers": len(tickers),
            "priced": len(bars), "cells_filled": filled, "written": changed_files, "summary": lines,
            "verdicts": vs, "marks": marks, "open_trades": odoc, "learnings": learn, "cohort": coh, "markdown": md}


def report(out: dict) -> str:
    head = (f"Scorecard {out['run_utc']}{' (dry run: nothing written)' if out['dry_run'] else ''}\n"
            f"  tickers {out['tickers']} | priced {out['priced']} | cells filled {out['cells_filled']} | "
            f"written {out['written'] or 'none'}\n")
    return head + out["markdown"]
