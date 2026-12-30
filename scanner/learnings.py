"""Trade Learning & Adaptation Diagnostics: why each engine wins or loses, and how to adapt it.

Runs at the end of every scorecard run (22:45 UTC, scanner/scorecard.run) over the ledger rows it
has just scored, in memory. READ-ONLY over the ledgers: it writes only data/learnings.json; the
Scoreboard summary (data/scorecard_summary.md), the dashboard card (assets/catalysts.js
learningCards) and the 22:45 UTC digest (heartbeat.digest, "Top Learning:") render from it.

Every scored row is one virtual trade, returns net of the Scoreboard friction buffer
(scorecard.net_ret / trade_ret: 0.15% US, 0.60% London). Per engine, five diagnostic dimensions:
  hold        hold-time decay: mean net +1d vs +5d vs +20d. Pops early and gives it back by +20d
              (hold too long), or starts slow and peaks at +20d (early exits hurt)
  run_up      30-day move before the alert: < +5% vs > +8%. From the ledger's own column when the
              scanner logged one (move_30d_pct / run_30d_pct / return_30d_pct), else from the
              scorecard's bars: the close before the entry session vs 21 sessions earlier
  liquidity   thin (< $500M US / < £400M London market cap, or a London name of unknown cap) vs
              mid / large cap. Cap: the row's market_cap_usd, else data/cache/universe.json
  squeeze     rows carrying the SQUEEZE_TENSION tag vs the rest
  confluence  a different engine alerted the same ticker within 45 days (either side) vs solo
A split is compared only when each side holds >= MIN_BUCKET scored trades.

Rules (no engine is ever discarded):
  < 5 scored   "Collecting sample (X/5 scored) — tracking hold-time decay, prior run-up & liquidity splits."
  >= 5 scored  #1 winning sub-filter = the split with the widest gap between its sides
               ("Wins +4.2% avg when 30d prior run < +5% vs. -2.1% when > +8%"), and #1 parameter
               adjustment = the strongest finding of all five, hold time included ("Shorten target
               hold from 20d to 5d"), stated as "Adapt filter — do not discard engine."
INDEX_INCLUSION also gets its results by index tier and by index (index_slices): forward (LIVE) trades and the
backfill apart, each with the return at the effective-date close and at the funds' closing auction before it.
top_learning: the strongest finding across engines with >= 5 scored trades (None until one has).
"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Optional

from . import csvlog, scorecard
from .config import DATA_DIR

log = logging.getLogger(__name__)

LEARNINGS = "learnings.json"
UNIVERSE = Path("cache") / "universe.json"
MIN_SCORED = scorecard.MIN_SCORED            # 5: the Scoreboard's own sample floor
MIN_BUCKET = 2                               # scored trades needed on each side of a split
RUN_LOW, RUN_HIGH = 5.0, 8.0                 # prior 30-day run: < +5% vs > +8%
RUN_COLS = ("move_30d_pct", "run_30d_pct", "return_30d_pct")
RUN_SESSIONS = 21                            # ~30 calendar days of sessions
THIN_US_USD, THIN_UK_GBP = 500e6, 400e6
GBPUSD = 1.27                                # approximate: London caps are logged in USD
CONFLUENCE_DAYS = 45
MIN_GAP = 0.5                                # % points: a hold-time shape smaller than this is flat
HOLD_N = (1, 5, 20)
SAMPLE = "Collecting sample ({n}/{k} scored) — tracking hold-time decay, prior run-up & liquidity splits."
ADAPT = "Adapt filter — do not discard engine."
DIMENSIONS = ("hold", "run_up", "liquidity", "squeeze", "confluence")
SPLITS = {  # dimension: (label of side a, label of side b)
    "run_up": ("30d prior run < +5%", "> +8%"),
    "liquidity": ("mid/large cap", "thin (< $500M / < £400M or London .L)"),
    "squeeze": ("squeeze-tension tag", "no squeeze tag"),
    "confluence": ("a second engine within 45d", "solo"),
}
ADJUST = {  # (dimension, winning side): the concrete parameter change
    ("run_up", "a"): "Tighten the prior run-up cap: skip alerts after a > +8% 30-day run (prefer < +5%)",
    ("run_up", "b"): "Loosen the prior run-up cap: momentum pays here (allow +8% to +15% 30-day runs)",
    ("liquidity", "a"): "Raise the minimum market cap to $500M / £400M (thin names lose to spread drag)",
    ("liquidity", "b"): "Keep the small caps: thin names out-earn their spread drag (do not raise the cap floor)",
    ("squeeze", "a"): "Weight squeeze-tension alerts up (prefer high short-interest setups)",
    ("squeeze", "b"): "Down-weight squeeze-tension alerts (crowded shorts underperform here)",
    ("confluence", "a"): "Require (or wait for) a second-engine confirmation within 45 days",
    ("confluence", "b"): "Do not wait for confluence: solo alerts do better",
}


def _mean(xs: list[float]) -> Optional[float]:
    return round(sum(xs) / len(xs), 2) if xs else None


def _date(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------- per-row features (pure)

def run_up(row: dict, date_col: str, bars: Optional[list[tuple]]) -> Optional[float]:
    """Pure: the 30-day move into the alert, in %: the scanner's own column, else from bars."""
    for c in RUN_COLS:
        v = scorecard._f_any(row.get(c))
        if v is not None:
            return v
    i0 = scorecard.entry_index(row, date_col, bars or [])
    if i0 is None or i0 - 1 - RUN_SESSIONS < 0:
        return None
    a, b = bars[i0 - 1 - RUN_SESSIONS][4], bars[i0 - 1][4]
    return round((b / a - 1) * 100, 2) if scorecard._f(a) and scorecard._f(b) else None


def liquidity_tier(ticker: str, cap_usd: Optional[float]) -> Optional[str]:
    """Pure: "a" = mid / large cap, "b" = thin; None = a US name of unknown cap."""
    if scorecard.is_uk(ticker or ""):
        return "b" if cap_usd is None or cap_usd < THIN_UK_GBP * GBPUSD else "a"
    if cap_usd is None:
        return None
    return "b" if cap_usd < THIN_US_USD else "a"


def features(engine: str, row: dict, date_col: str, bars: Optional[list[tuple]], caps: dict,
             seen: dict) -> dict:
    """Pure: one ledger row as a diagnosed trade (trade = None while unscored)."""
    t = row.get("ticker") or ""
    cap = scorecard._f(row.get("market_cap_usd")) or caps.get(t)
    run = run_up(row, date_col, bars)
    d = _date(row.get(date_col))
    others = {e for e, d2 in seen.get(t, []) if e != engine and d and abs((d2 - d).days) <= CONFLUENCE_DAYS}
    return {"ticker": t, "trade": scorecard.trade_ret(row), **{f"r{n}": scorecard.net_ret(row, n) for n in HOLD_N},
            "run_up": None if run is None else "a" if run < RUN_LOW else "b" if run > RUN_HIGH else None,
            "liquidity": liquidity_tier(t, cap),
            "squeeze": "a" if "SQUEEZE_TENSION" in str(row.get("squeeze") or "").upper() else "b",
            "confluence": "a" if others else "b"}


# ---------------------------------------------------------------- per-engine diagnosis (pure)

def hold_decay(trades: list[dict]) -> dict:
    """Pure: mean net return at +1d / +5d / +20d, and the shape (pops early / peaks late / flat)."""
    avg = {n: _mean([x[f"r{n}"] for x in trades if x[f"r{n}"] is not None]) for n in HOLD_N}
    cnt = {n: sum(x[f"r{n}"] is not None for x in trades) for n in HOLD_N}
    out = {"avg_1d": avg[1], "avg_5d": avg[5], "avg_20d": avg[20], "n_1d": cnt[1], "n_5d": cnt[5], "n_20d": cnt[20],
           "shape": None, "strength": 0.0, "finding": None, "adjustment": None}
    if cnt[20] < MIN_BUCKET or avg[5] is None:
        out["finding"] = f"+20d not in yet ({cnt[20]}/{MIN_BUCKET} trades)"
        return out
    early = max((n for n in (1, 5) if avg[n] is not None and cnt[n] >= MIN_BUCKET), key=lambda n: avg[n])
    if avg[early] - avg[20] >= MIN_GAP:
        out.update(shape="pops_early", strength=round(avg[early] - avg[20], 2),
                   finding=f"Peaks at +{early}d ({avg[early]:+.1f}% avg) and gives back to {avg[20]:+.1f}% by +20d",
                   adjustment=f"Shorten target hold from 20d to {early}d")
    elif avg[20] - avg[5] >= MIN_GAP:
        out.update(shape="peaks_late", strength=round(avg[20] - avg[5], 2),
                   finding=f"Starts slow ({avg[5]:+.1f}% at +5d) and peaks at +20d ({avg[20]:+.1f}%)",
                   adjustment="Hold to +20d: do not exit at +5d")
    else:
        out.update(shape="flat", finding=f"Flat: {avg[5]:+.1f}% at +5d vs {avg[20]:+.1f}% at +20d")
    return out


def split(trades: list[dict], dim: str) -> dict:
    """Pure: mean trade return on each side of one dimension, and which side wins (if both have
    >= MIN_BUCKET trades)."""
    la, lb = SPLITS[dim]
    a = [x["trade"] for x in trades if x[dim] == "a"]
    b = [x["trade"] for x in trades if x[dim] == "b"]
    out = {"a_label": la, "a_avg": _mean(a), "a_n": len(a), "b_label": lb, "b_avg": _mean(b), "b_n": len(b),
           "winner": None, "spread": 0.0, "finding": None, "adjustment": None}
    if len(a) < MIN_BUCKET or len(b) < MIN_BUCKET:
        out["finding"] = f"needs {MIN_BUCKET}+ trades each side ({len(a)} / {len(b)})"
        return out
    w = "a" if out["a_avg"] >= out["b_avg"] else "b"
    if w == "a":
        wl, wa, wn, ll, lav, ln = la, out["a_avg"], len(a), lb, out["b_avg"], len(b)
    else:
        wl, wa, wn, ll, lav, ln = lb, out["b_avg"], len(b), la, out["a_avg"], len(a)
        if dim == "run_up":                                   # "... when 30d prior run > +8% vs. ... when < +5%"
            wl, ll = "30d prior run > +8%", "< +5%"
    out.update(winner=w, spread=round(abs(out["a_avg"] - out["b_avg"]), 2), adjustment=ADJUST[(dim, w)],
               finding=f"Wins {wa:+.1f}% avg when {wl} vs. {lav:+.1f}% when {ll} (n={wn}/{ln})")
    return out


def diagnose(engine: str, trades: list[dict], alerts: int) -> dict:
    """Pure: one engine's learnings card (see the module docstring)."""
    scored = [x for x in trades if x["trade"] is not None]
    dims = {"hold": hold_decay(scored), **{d: split(scored, d) for d in SPLITS}}
    card = {"engine": engine, "alerts": alerts, "scored": len(scored), "dimensions": dims,
            "status": "adapt" if len(scored) >= MIN_SCORED else "collecting",
            "message": None, "top_subfilter": None, "top_adjustment": None, "strength": 0.0, "note": None}
    if len(scored) < MIN_SCORED:
        card["message"] = SAMPLE.format(n=len(scored), k=MIN_SCORED)
        return card
    ranked = sorted((d for d in SPLITS if dims[d]["winner"]), key=lambda d: -dims[d]["spread"])
    best = max((d for d in DIMENSIONS if dims[d]["adjustment"]),
               key=lambda d: dims[d]["strength" if d == "hold" else "spread"], default=None)
    card["top_subfilter"] = dims[ranked[0]]["finding"] if ranked else (
        dims["hold"]["finding"] if dims["hold"]["shape"] in ("pops_early", "peaks_late") else None)
    card["top_adjustment"] = dims[best]["adjustment"] if best else None
    card["strength"] = dims[best]["strength" if best == "hold" else "spread"] if best else 0.0
    card["message"] = None if card["top_subfilter"] or card["top_adjustment"] else (
        f"{len(scored)} scored, no split decisive yet: each side of a split needs {MIN_BUCKET}+ trades.")
    card["note"] = ADAPT
    return card


def top_learning(cards: list[dict]) -> Optional[str]:
    """Pure: the digest's one-line insight: the strongest finding of an engine with >= 5 scored."""
    live = [c for c in cards if c["status"] == "adapt" and c["top_adjustment"]]
    if not live:
        return None
    c = max(live, key=lambda c: c["strength"])
    what = c["top_subfilter"] or ""
    return f"Top Learning: {c['engine']} {what}{' -> ' if what else ''}{c['top_adjustment']}. {ADAPT}"[:300]


def index_slices(rows: list[dict]) -> dict:
    """Pure: index-inclusion results by tier and by index: {"tiers" / "indexes": {name: {"live" / "backfill": {trades,
    win_pct, net_pct, bench_pct, alpha_pct, beat_pct, auction_net_pct, auction_n}}}}. Closed trades only."""
    def agg(xs):
        f = lambda c: [v for v in (scorecard._f_any(r.get(c)) for r in xs) if v is not None]  # noqa: E731
        net, al, au = f("net_inclusion_pct"), f("alpha_inclusion_pct"), f("net_auction_pct")
        return {"trades": len(net), "win_pct": round(100 * sum(v > 0 for v in net) / len(net), 1), "net_pct": _mean(net),
                "bench_pct": _mean(f("bench_inclusion_pct")), "alpha_pct": _mean(al),
                "beat_pct": round(100 * sum(v > 0 for v in al) / len(al), 1) if al else None, "auction_net_pct": _mean(au), "auction_n": len(au)}
    one_each = lambda xs: scorecard.trade_rows([{**r, "trade_mode": "LIVE"} for r in xs])  # noqa: E731  one trade per ticker + date
    done = [r for r in rows if scorecard.is_inclusion(r) and scorecard._f_any(r.get("net_inclusion_pct")) is not None]
    modes = {"live": one_each([r for r in done if r.get("trade_mode") == "LIVE"]),
             "backfill": one_each([r for r in done if r.get("trade_mode") == scorecard.BACKFILL])}
    out = {}
    for key, col in (("tiers", "index_tier"), ("indexes", "index_name")):
        out[key] = {n: {m: agg(xs) for m, rs in modes.items() if (xs := [r for r in rs if r.get(col) == n])}
                    for n in sorted({r.get(col) for r in done if r.get(col)})}
    out["all"] = {m: agg(rs) for m, rs in modes.items() if rs}
    return out


def index_lines(s: Optional[dict]) -> list[str]:
    """Pure: the index-tier table of the Scoreboard summary."""
    if not s or not s.get("tiers"):
        return []
    p = lambda v: "—" if v is None else f"{v:+.2f}%"  # noqa: E731
    out = ["", "### Index inclusion by tier (first close after the notice → effective-date close, net)", "",
           "| Tier / index | Mode | Trades | Win | Net | SPY / ^FTSE | Alpha | Net if sold at the funds' auction |", "|---|---|---:|---:|---:|---:|---:|---:|"]
    for key in ("tiers", "indexes"):
        for n, modes in s[key].items():
            for m, a in modes.items():
                out.append(f"| {'**' + n + '**' if key == 'tiers' else n} | {m} | {a['trades']} | {a['win_pct']:.1f}% | {p(a['net_pct'])} | "
                           f"{p(a['bench_pct'])} | {p(a['alpha_pct'])} | {p(a['auction_net_pct'])} |")
    return out + ["", "Backfill rows were found after the fact (no forward forecast): kept out of the verdict, sizing and confluence.", ""]


def analyze(ledgers: list[tuple[str, str, list[dict]]], bars: Optional[dict] = None,
            caps: Optional[dict] = None, today: Optional[date] = None) -> dict:
    """Pure: the data/learnings.json document. ledgers = [(LEDGERS name, date column, rows)],
    bars = {ticker: completed (date, open, high, low, close) bars} (optional: run-up then comes from
    the ledgers' own columns only), caps = {ticker: market cap in USD}."""
    bars, caps = bars or {}, caps or {}
    index = index_slices(next((rows for name, _, rows in ledgers if name == scorecard.INCLUSION), []))
    ledgers = [(name, col, scorecard.trade_rows(rows, col)) for name, col, rows in ledgers]  # virtual trades only
    seen: dict[str, list[tuple[str, date]]] = {}
    for name, col, rows in ledgers:
        if name == "CONFLUENCE":   # its rows are themselves two-engine agreements, not a second engine
            continue
        for r in rows:
            d = _date(r.get(col))
            if d and r.get("ticker"):
                seen.setdefault(r["ticker"], []).append((name, d))
    cards = []
    for name, col, rows in ledgers:
        trades = [features(name, r, col, bars.get(r.get("ticker") or ""), caps, seen) for r in rows]
        cards.append(diagnose(scorecard.ENGINE_NAME.get(name, name), trades, len(rows)))
    return {"as_of": (today or date.today()).isoformat(), "min_scored": MIN_SCORED, "min_bucket": MIN_BUCKET,
            "engines": cards, "index_inclusion": index, "top_learning": top_learning(cards)}


# ---------------------------------------------------------------- render (pure)

def markdown(doc: dict) -> list[str]:
    out = ["## Engine Learnings & Recommended Adaptations", "",
           f"Why each engine wins or loses, from its scored trades (net of friction): hold-time decay (+1d / +5d / "
           f"+20d), 30-day run-up before the alert (< +{RUN_LOW:g}% vs > +{RUN_HIGH:g}%), liquidity (< $500M / "
           f"< £400M or London vs mid / large cap), squeeze-tension tag, and confluence (a second engine within "
           f"{CONFLUENCE_DAYS} days). Engines are adapted, never discarded.", ""]
    for c in doc.get("engines") or []:
        if c["status"] != "adapt":
            out.append(f"- **{c['engine']}**: {c['message']}")
            continue
        parts = [f"#1 winning sub-filter: {c['top_subfilter']}" if c["top_subfilter"] else None,
                 f"#1 parameter adjustment: {c['top_adjustment']}" if c["top_adjustment"] else None,
                 c["message"]]
        out.append(f"- **{c['engine']}** ({c['scored']} scored): " + " · ".join(p for p in parts if p)
                   + f" **{ADAPT}**")
        for d in DIMENSIONS:
            out.append(f"  - {d.replace('_', ' ')}: {c['dimensions'][d]['finding'] or '—'}")
    out += index_lines(doc.get("index_inclusion"))
    if doc.get("top_learning"):
        out += ["", doc["top_learning"]]
    return out + [""]


# ---------------------------------------------------------------- io

def universe_caps(data_dir=None) -> dict:
    """{ticker: market cap USD} from data/cache/universe.json (empty when unreadable)."""
    try:
        doc = json.loads((Path(data_dir or DATA_DIR) / UNIVERSE).read_text(encoding="utf-8"))
        return {s["ticker"]: float(s["market_cap_usd"]) for s in doc.get("stocks") or []
                if s.get("ticker") and scorecard._f(s.get("market_cap_usd"))}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.info("universe caps unavailable: %s", type(exc).__name__)
        return {}


def load(data_dir=None) -> Optional[dict]:
    try:
        return json.loads((Path(data_dir or DATA_DIR) / LEARNINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def from_ledgers(data_dir=None, today: Optional[date] = None) -> dict:
    """The learnings from the ledgers as committed (no network: run-up from ledger columns only)."""
    d = Path(data_dir or DATA_DIR)
    return analyze([(n, col, csvlog.read(d / f)[1]) for n, f, col in scorecard.LEDGERS], None,
                   universe_caps(d), today)
