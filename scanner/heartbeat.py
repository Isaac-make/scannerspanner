"""System heartbeat: what every engine did on its last run, and the daily proof-of-life digest.

data/heartbeat.json (written at the end of each non-dry run; read by the dashboard):
  {"updated": ISO UTC,
   "engines": {ENGINE: {"run_utc", "tickers", "hits", "data_missing", "warn", "error",
                         "near_misses": [{"ticker", "score" 0-1, "detail"}], "note"}}}
Engines: COMMERCE, INSIDER, UK_RNS, OPTIONS_SWEEP, PEAD, MATERIAL_8K, WIDENET, INDEX_INCLUSION, CONFLUENCE, SCORECARD. Each run
replaces only its own engine's key, so two workflows pushing at once merge cleanly (merge3.py merges
JSON key by key).

warn / error: WARNING and ERROR log records from the scanner's own loggers during that run (the
[WARN] / [ERROR] diagnostics), attributed to the engine whose module logged them; shared modules
(sources, http, ...) count towards the command's own engine.

near_misses: the tickers that came closest to firing without firing, scored 0-1 by how much of the
trigger they reached (e.g. demand confirmed but blocked by the Wall Street lag, one insider buying
below the threshold, a PEAD setup that passed 3 of 4 gates). Proof the scan is working on a quiet day.

The 22:45 UTC scorecard run sends `digest()` as one ntfy / webhook push every weekday, signals or
not. NTFY_TOPIC / WEBHOOK_URL are read from the environment only (scanner.notify) and never logged.
Besides proof of life it carries what the day's routing kept off the phone (notify.route): the top 5
of today's held signals by conviction (held_today), the open trades marked to market
(data/scorecard_marks.json, written by the same scorecard run just before) and the Scoreboard Verdict,
then, once any engine has >= 5 scored trades, one "Top Learning:" line (data/learnings.json).
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .config import DATA_DIR
from .state import atomic_write_text

log = logging.getLogger(__name__)

ENGINES = ["COMMERCE", "INSIDER", "UK_RNS", "OPTIONS_SWEEP", "PEAD", "MATERIAL_8K", "WIDENET", "INDEX_INCLUSION",
           "CONFLUENCE", "SCORECARD"]
FILE = "heartbeat.json"
MAX_NEAR = 5
# module logger prefix -> engine (longest prefix wins); anything else counts for the run's own engine
LOGGER_ENGINE = {"scanner.catalysts.insider": "INSIDER", "scanner.catalysts.pead": "PEAD",
                 "scanner.catalysts.fast_watch": "MATERIAL_8K", "scanner.catalysts.uk_rns": "UK_RNS",
                 "scanner.catalysts.options_flow": "OPTIONS_SWEEP", "scanner.confluence": "CONFLUENCE",
                 "scanner.scorecard": "SCORECARD", "scanner.commerce": "COMMERCE", "scanner.wide_net": "WIDENET",
                 "scanner.catalysts.index_inclusion": "INDEX_INCLUSION"}
# which ledger holds each engine's signals (scorecard.LEDGERS names), for "signals to date" / "new today"
LEDGER = {"COMMERCE": ("paper_ledger.csv", "entry_date"), "INSIDER": ("insider_ledger.csv", "date"),
          "PEAD": ("pead_ledger.csv", "date"), "UK_RNS": ("uk_rns_ledger.csv", "date"),
          "OPTIONS_SWEEP": ("options_ledger.csv", "date"), "MATERIAL_8K": ("material_8k_ledger.csv", "date"),
          "INDEX_INCLUSION": ("index_inclusion_ledger.csv", "date"),
          "WIDENET": ("widenet_ledger.csv", "date"), "CONFLUENCE": ("confluence_ledger.csv", "date")}


def path(data_dir=None) -> Path:
    return Path(data_dir or DATA_DIR) / FILE


# ---------------------------------------------------------------- warn / error counting

class Counter(logging.Handler):
    """Counts WARNING / ERROR records from the scanner's loggers, per engine (None = unattributed)."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.counts: dict[tuple[Optional[str], str], int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING or not record.name.startswith("scanner"):
            return
        eng = next((e for p, e in sorted(LOGGER_ENGINE.items(), key=lambda x: -len(x[0]))
                    if record.name == p or record.name.startswith(p + ".")), None)
        lvl = "error" if record.levelno >= logging.ERROR else "warn"
        self.counts[(eng, lvl)] = self.counts.get((eng, lvl), 0) + 1

    def for_engine(self, engine: str, primary: bool = True) -> dict:
        """{"warn", "error"} for `engine`; the primary engine of a run also takes unattributed records."""
        out = {}
        for lvl in ("warn", "error"):
            n = self.counts.get((engine, lvl), 0)
            out[lvl] = n + (self.counts.get((None, lvl), 0) if primary else 0)
        return out


_counter: Optional[Counter] = None


def install() -> Counter:
    """Attach one Counter to the root logger (idempotent); the CLI calls this at start-up."""
    global _counter
    if _counter is None:
        _counter = Counter()
        logging.getLogger().addHandler(_counter)
    return _counter


def counts(engine: str, primary: bool = True) -> dict:
    return _counter.for_engine(engine, primary) if _counter else {"warn": 0, "error": 0}


# ---------------------------------------------------------------- near misses (pure)

def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _top(items: list[dict], n: int = MAX_NEAR) -> list[dict]:
    items = [i for i in items if i["score"] > 0]
    return [{**i, "score": round(min(0.99, i["score"]), 2)} for i in sorted(items, key=lambda i: -i["score"])[:n]]


def commerce_near(records: list[dict]) -> list[dict]:
    """Demand confirmed but blocked by a later gate, or one free source short of the minimum."""
    out = []
    for r in records or []:
        o = str(r.get("outcome") or "")
        b = r.get("layer_b") or {}
        hits, need = len(b.get("hits") or []), int(b.get("min_sources") or 2)
        if o.startswith("REJECTED_LAG"):
            out.append({"ticker": r["ticker"], "score": 0.9, "detail": "demand confirmed; Wall Street lag: " + o[14:120]})
        elif o.startswith("REJECTED_SCALE"):
            out.append({"ticker": r["ticker"], "score": 0.8, "detail": o[16:120]})
        elif o.startswith(("SEARCH WEAK", "INVENTORY_UNAVAILABLE -> SEARCH WEAK")) and hits:
            out.append({"ticker": r["ticker"], "score": 0.6 * hits / need,
                        "detail": f"{hits}/{need} free demand sources agree ({', '.join(b.get('hits') or [])})"})
    return _top(out)


def insider_blocker(reason) -> Optional[str]:
    """Pure: the Task M / N gate that held an insider buy that met the dollar rule, as near-miss text."""
    r = str(reason or "")
    if "squeeze-tension tag: blocked" in r:
        return "Blocked by Squeeze-Tension tag (short >= 15% of float and >= 5 days to cover); passed the insider $ rule"
    if "trend gate:" in r:
        why = r.split("trend gate:", 1)[1].split(": buying into a downtrend")[0].strip()
        return f"Blocked by Trend Gate (below the 50d MA and 30d outside +2% to +15%: {why}); passed the insider $ rule"
    return None


def insider_near(results: list[dict], cfg: Optional[dict] = None) -> list[dict]:
    """Open-market buying below the cluster ($100k, 2+ insiders) or single-buyer ($250k) bar."""
    from .catalysts import NO_SIGNAL
    from .catalysts.insider import DEFAULTS
    c = {**DEFAULTS, **(cfg or {})}
    out = []
    singles = {r["ticker"] for r in results or [] if r.get("type") == "INSIDER_SINGLE_LARGE" and r.get("ticker")
               and (r.get("total_usd") or 0) >= c["min_single_usd"]}
    for r in results or []:
        if r.get("status") != NO_SIGNAL:
            continue
        block = insider_blocker(r.get("reason"))
        if block and r.get("type") in ("INSIDER_CLUSTER", "INSIDER_SINGLE_LARGE"):
            out.append({"ticker": r["ticker"], "score": 0.99, "detail": block})   # passed the $ rule, held by a gate
            continue
        if r.get("type") != "INSIDER_CLUSTER" or not _f(r.get("total_usd")):
            continue
        usd, n = _f(r["total_usd"]), int(r.get("insider_count") or 0)
        if n < c["min_insiders"] and r["ticker"] in singles:
            continue   # one buyer over $250k: the INSIDER_SINGLE_LARGE row is the verdict (fired, or listed with its gate)
        if n >= c["min_insiders"] and usd >= c["min_total_usd"]:   # met the cluster $ rule: say what actually held it
            out.append({"ticker": r["ticker"], "score": 0.95,
                        "detail": f"{n} insiders bought ${usd:,.0f} (passed the cluster $ rule); held: {r.get('reason') or 'no reason given'}"})
            continue
        cluster = min(usd / c["min_total_usd"], 1.0) * (1 if n >= c["min_insiders"] else 0.5)   # one buyer can't fill a cluster
        single = usd / c["min_single_usd"]
        out.append({"ticker": r["ticker"], "score": 0.95 * max(cluster, single),
                    "detail": f"{n} insider(s) bought ${usd:,.0f} in {c['window_days']}d "
                              f"(cluster needs {c['min_insiders']}+ and ${c['min_total_usd']:,.0f}; "
                              f"one buyer ${c['min_single_usd']:,.0f})"})
    return _top(out)


def pead_near(results: list[dict]) -> list[dict]:
    from .catalysts import NO_SIGNAL
    out = []
    for r in results or []:
        g = r.get("gates") or {}
        if r.get("type") != "PEAD_BREAKOUT" or r.get("status") != NO_SIGNAL or len(g) < 2:
            continue
        passed = [k for k, v in g.items() if (v or {}).get("status") == "PASS"]
        failed = [k for k in g if k not in passed]
        if len(passed) >= 2:
            out.append({"ticker": r["ticker"], "score": 0.9 * len(passed) / 4,
                        "detail": f"{len(passed)}/4 PEAD gates pass; failed {', '.join(failed) or '—'}"})
    return _top(out)


def material_near(results: list[dict]) -> list[dict]:
    """A material 8-K whose price / volume confirmation fell short (or whose text was routine)."""
    from .catalysts import NO_SIGNAL
    from .catalysts.fast_watch import MIN_MOVE_PCT, MIN_VOLUME_MULTIPLE
    out = []
    for r in results or []:
        if r.get("type") != "MATERIAL_8K" or r.get("status") != NO_SIGNAL or _f(r.get("move_pct")) is None:
            continue
        mv, vm = _f(r["move_pct"]), _f(r.get("volume_multiple")) or 0
        score = 0.5 * max(0.0, min(1.0, mv / MIN_MOVE_PCT)) + 0.45 * min(1.0, vm / MIN_VOLUME_MULTIPLE)
        out.append({"ticker": r["ticker"], "score": score,
                    "detail": f"8-K Item {r.get('items')} {mv:+.1f}% on {vm:.1f}x volume: {str(r.get('reason') or '')[:80]}"})
    return _top(out)


def options_near(results: list[dict], cfg: Optional[dict] = None) -> list[dict]:
    from .catalysts import NO_SIGNAL
    from .catalysts.options_flow import DEFAULTS
    c = {**DEFAULTS, **(cfg or {})}
    out = []
    for r in results or []:
        vr, cp = _f(r.get("volume_oi_ratio")), _f(r.get("call_put_ratio"))
        if r.get("status") != NO_SIGNAL or vr is None:
            continue
        score = 0.6 * min(1.0, vr / c["min_volume_oi_ratio"]) + 0.35 * min(1.0, (cp or 0) / c["min_call_put_ratio"])
        out.append({"ticker": r["ticker"], "score": score,
                    "detail": f"calls {vr:.2f}x open interest (needs {c['min_volume_oi_ratio']:g}x), "
                              f"call/put {cp if cp is not None else '—'}"})
    return _top(out)


def uk_rns_near(results: list[dict]) -> list[dict]:
    """Director buys below £50k or upgrade / contract language qualified by 'in line' / 'unchanged'."""
    out = []
    for r in results or []:
        for v in r.get("checked") or []:
            if not isinstance(v, dict) or v.get("status") != "NO_SIGNAL":
                continue
            val = _f(v.get("value_gbp"))
            if val:
                out.append({"ticker": r["ticker"], "score": 0.9 * val / 50_000, "detail": str(v.get("reason"))[:100]})
            elif "qualified" in str(v.get("reason")) or "mixed" in str(v.get("reason")):
                out.append({"ticker": r["ticker"], "score": 0.5, "detail": str(v.get("reason"))[:100]})
    return _top(out)


def widenet_near(results: list[dict]) -> list[dict]:
    """Wide-Net candidates that reached part of their trigger (scanner/wide_net.py sets `closeness`)."""
    out = [{"ticker": r["ticker"], "score": 0.95 * float(r["closeness"]), "detail": f"{r['type']}: {r['reason']}"[:140]}
           for r in results or [] if r.get("status") != "HIT" and r.get("ticker") and _f(r.get("closeness"))]
    return _top(out)


# ---------------------------------------------------------------- the file

def load(data_dir=None) -> dict:
    p = path(data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except ValueError as exc:
        log.error("[ERROR] %s is not valid JSON (%s): starting a new heartbeat", p.name, exc)
        data = {}
    data.setdefault("engines", {})
    return data


def entry(run_utc: str, tickers: Any, hits: Any, data_missing: Any = 0, near: Optional[list] = None,
          warn: int = 0, error: int = 0, note: str = "") -> dict:
    n = lambda x: None if x is None else len(x) if isinstance(x, (list, tuple, set, dict)) else int(x or 0)
    return {"run_utc": run_utc, "tickers": n(tickers), "hits": n(hits), "data_missing": n(data_missing),
            "warn": int(warn), "error": int(error), "near_misses": list(near or [])[:MAX_NEAR], "note": note}


def record(engine: str, e: dict, dry_run: bool = False, data_dir=None) -> dict:
    """Store `engine`'s last run (never on a dry run). Never raises: a heartbeat must not fail a scan."""
    if engine not in ENGINES:
        raise ValueError(engine)
    if dry_run:
        return e
    try:
        data = load(data_dir)
        data["engines"][engine] = e
        data["updated"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
        atomic_write_text(path(data_dir), json.dumps(data, indent=1, sort_keys=True, default=str) + "\n")
    except Exception as exc:
        log.error("[ERROR] heartbeat for %s not written: %s", engine, exc)
    return e


# ---------------------------------------------------------------- daily digest (pure + send)

def _ledger_rows(data_dir, fname: str) -> list[dict]:
    from . import csvlog
    return csvlog.read(Path(data_dir or DATA_DIR) / fname)[1]


DIGEST_TOP = 5
# ranking of held signals (higher = more conviction); priority types only reach the digest when their push failed
TYPE_WEIGHT = {"CONFLUENCE": 1.0, "INDEX_INCLUSION": 1.0, "INSIDER_CLUSTER": 1.0, "PEAD_BREAKOUT": 1.0, "UK_RNS_UPGRADE": 1.0,
               "MATERIAL_8K": 0.9, "UK_RNS_COMMERCIAL": 0.85, "INSIDER_SINGLE_LARGE": 0.8, "UK_PDMR_BUY": 0.8,
               "WIDENET_13D": 0.75, "COMMERCE": 0.7, "OPTIONS_SWEEP": 0.6, "WIDENET_RVOL": 0.55,
               "WIDENET_FILING": 0.5, "WIDENET_CATALYST": 0.45, "WIDENET_13G": 0.4, "WIDENET_SOCIAL": 0.35}
VERDICT_ADJ = {"PROVEN EDGE": 0.5, "TESTING": 0.0, "NO EDGE": -0.3}
DEFAULT_TYPE = {"COMMERCE": "COMMERCE", "OPTIONS_SWEEP": "OPTIONS_SWEEP", "MATERIAL_8K": "MATERIAL_8K",
                "CONFLUENCE": "CONFLUENCE"}
SUMMARY_COLS = ("reason", "summary", "signal_detail", "headline", "evidence", "phrase")
_TRUE = ("true", "yes", "1")


def _tagged(v) -> bool:
    return str(v or "").strip().lower() not in ("", "none", "false", "0", "nan")


def held_today(data_dir=None, today: Optional[date] = None, vs: Optional[list[dict]] = None) -> list[dict]:
    """Pure over the ledgers: today's signals that did NOT ping the phone (held by notify.route, or a
    high-conviction push that failed), most conviction first: type weight, +0.1 inside the
    pre-earnings window, +0.1 with a squeeze tag, adjusted by the engine's Scoreboard Verdict."""
    from .notify import engine_of, route
    today = today or datetime.now(timezone.utc).date()
    vs = vs or []
    badge = {v["engine"]: v["verdict"] for v in vs}
    proven = {e for e, b in badge.items() if b == "PROVEN EDGE"}
    out = []
    for eng, (fname, col) in LEDGER.items():
        for r in _ledger_rows(data_dir, fname):
            if str(r.get(col) or "")[:10] != today.isoformat():
                continue
            if str(r.get("trade_mode") or "").strip().upper() in ("WATCH", "BACKFILL"):
                continue  # Wide-Net confluence-only / found after the fact: logged for the record, not a signal to act on
            typ = r.get("type") or DEFAULT_TYPE.get(eng, eng)
            if route({**r, "type": typ}, proven)[0] and str(r.get("alerted", "")).lower() in _TRUE:
                continue  # already pinged the phone
            squeeze = "SQUEEZE_TENSION" in str(r.get("squeeze") or "").upper()   # not NO_TENSION / DATA_MISSING
            score = (TYPE_WEIGHT.get(typ, 0.3) + 0.1 * _tagged(r.get("timing")) + 0.1 * squeeze
                     + VERDICT_ADJ.get(badge.get(engine_of(typ), "TESTING"), 0.0))
            summary = next((str(r[c]) for c in SUMMARY_COLS if _tagged(r.get(c))), "")
            if not summary and _tagged(r.get("items")):  # material 8-K rows: catalyst, item, confirmed move
                mv = _f(r.get("move_pct"))
                summary = (f"{r.get('catalyst') or '8-K'} (Item {r['items']})"
                           + (f" {mv:+.1f}% on {_f(r.get('volume_multiple')) or 0:.1f}x volume" if mv is not None else ""))
            out.append({"ticker": r.get("ticker") or "", "engine": eng, "type": typ, "score": round(score, 2),
                        "summary": " ".join(summary.split())[:90],
                        "at": r.get("alert_utc") or r.get("run_utc") or str(r.get(col) or "")})
    return sorted(out, key=lambda x: (-x["score"], x["at"]))


def marks_line(data_dir=None) -> str:
    """The digest's open-trade mark-to-market line, from data/scorecard_marks.json: net of the same
    friction as the Scoreboard Verdict, £1,000 per trade."""
    from . import scorecard
    try:
        marks = json.loads((Path(data_dir or DATA_DIR) / scorecard.MARKS).read_text(encoding="utf-8")).get("marks") or []
    except (FileNotFoundError, ValueError):
        marks = []
    parts, total = [], 0.0
    for m in marks:
        e, last = _f(m.get("entry_close")), _f(m.get("last_close"))
        if not e or last is None:
            continue
        net = (last / e - 1) * 100 - scorecard.friction(str(m.get("ticker") or ""))
        pnl = scorecard.STAKE_GBP * net / 100
        total += pnl
        day = f"day {m.get('sessions')}" if m.get("sessions") else "entry day"
        parts.append(f"{m.get('ticker')} {m.get('engine')} {day} {net:+.1f}% net {scorecard.gbp(round(pnl, 2))}")
    if not parts:
        return "Open trades MTM: none marked yet"
    return f"Open trades MTM ({len(parts)}, {scorecard.gbp(round(total, 2))}): " + "; ".join(parts[:6])


def verdict_line(vs: list[dict]) -> str:
    by = lambda b: [v["engine"] for v in vs if v["verdict"] == b]
    return (f"Scoreboard Verdict: PROVEN EDGE {', '.join(by('PROVEN EDGE')) or 'none'} | "
            f"TESTING {len(by('TESTING'))} engines | NO EDGE {', '.join(by('NO EDGE')) or 'none'}")


def open_positions(data_dir=None, today: Optional[date] = None, days: int = 30) -> list[dict]:
    """Alerted catalyst / commerce ledger rows inside the last `days` days, newest first, with the
    longest scored return so far (or 'awaiting first close')."""
    today = today or datetime.now(timezone.utc).date()
    out = []
    for eng, (fname, col) in LEDGER.items():
        if eng == "CONFLUENCE":
            continue
        for r in _ledger_rows(data_dir, fname):
            try:
                d = date.fromisoformat(str(r.get(col) or "")[:10])
            except ValueError:
                continue
            if (today - d).days > days or str(r.get("alerted", "")).lower() in ("false", "no", "0"):
                continue
            ret = next(((n, r.get(f"ret_{n}d_pct")) for n in (20, 10, 5, 1) if r.get(f"ret_{n}d_pct") not in (None, "")),
                       None)
            out.append({"engine": eng, "ticker": r.get("ticker"), "date": d.isoformat(),
                        "status": f"{float(ret[1]):+.1f}% at +{ret[0]}d" if ret else "awaiting first close"})
    return sorted(out, key=lambda x: x["date"], reverse=True)


def digest(now: Optional[datetime] = None, data_dir=None, hb: Optional[dict] = None) -> tuple[str, str]:
    """Pure over the data files: (title, body) of the daily proof-of-life push."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date().isoformat()
    hb = hb if hb is not None else load(data_dir)
    eng = hb.get("engines") or {}
    ran = [e for e in ENGINES if str((eng.get(e) or {}).get("run_utc") or "")[:10] == today]
    warn = sum(int((eng.get(e) or {}).get("warn") or 0) for e in ran)
    err = sum(int((eng.get(e) or {}).get("error") or 0) for e in ran)
    new = {e: sum(1 for r in _ledger_rows(data_dir, f) if str(r.get(c) or "")[:10] == today)
           for e, (f, c) in LEDGER.items()}
    total_new = sum(new.values())
    near = sorted(((n, e) for e in ENGINES for n in ((eng.get(e) or {}).get("near_misses") or [])),
                  key=lambda x: -float(x[0].get("score") or 0))
    pos = open_positions(data_dir, now.date())
    health = "OK" if not (warn or err) else f"{warn} warn / {err} error"
    title = f"Scanner daily {today}: {len(ran)}/{len(ENGINES)} engines ran, {total_new} new alert{'s' * (total_new != 1)}"
    lines = [f"Engines today: {', '.join(ran) or 'none'} | health {health}",
             f"Not run today: {', '.join(e for e in ENGINES if e not in ran) or 'none'}",
             f"New alerts today: {total_new}" + (f" ({', '.join(f'{e} {n}' for e, n in new.items() if n)})" if total_new else ""),
             ("Top near-miss: " + f"{near[0][0]['ticker']} ({near[0][1]}, {float(near[0][0]['score']):.0%} of trigger): "
              f"{near[0][0].get('detail', '')}"[:200]) if near else "Top near-miss: none recorded",
             f"Open ledger positions ({len(pos)}): "
             + ("; ".join(f"{p['ticker']} {p['engine']} {p['date']} {p['status']}" for p in pos[:8]) or "none")]
    try:
        from . import scorecard
        vs = scorecard.verdicts(data_dir)
    except Exception as exc:
        log.warning("[WARN] scoreboard verdicts unavailable: %s", type(exc).__name__)
        vs = None
    held = held_today(data_dir, now.date(), vs)  # logged silently today: the phone has not seen these
    lines.append(f"Held for the digest today: {len(held)}" + (f" (top {min(DIGEST_TOP, len(held))} by conviction)" if held else ""))
    lines += [f"  {i}. {h['ticker']} {h['type']}: {h['summary']}".rstrip(": ") for i, h in enumerate(held[:DIGEST_TOP], 1)]
    try:
        lines.append(marks_line(data_dir))
    except Exception as exc:
        log.warning("[WARN] open-trade marks unavailable: %s", type(exc).__name__)
        lines.append("Open trades MTM: unavailable")
    if vs is None:
        lines.append("Scoreboard: unavailable")
    else:  # Scoreboard Verdict + Standings: wins / scored trades and simulated £1,000-per-alert P&L
        lines.append(verdict_line(vs))
        lines += list(scorecard.standings(vs))
    try:  # once an engine has >= 5 scored trades: its strongest learning (data/learnings.json)
        from . import learnings
        doc = learnings.load(data_dir) or learnings.from_ledgers(data_dir, now.date())
        if doc.get("top_learning"):
            lines.append(doc["top_learning"])
    except Exception as exc:
        log.warning("[WARN] learnings unavailable: %s", type(exc).__name__)
    try:  # analyst revision momentum: the day's hits (never pushed in the day)
        from .quant import revisions
        q = revisions.digest_line(data_dir, now.date())
        if q:
            lines.append(q)
    except Exception as exc:
        log.warning("[WARN] revisions unavailable: %s", type(exc).__name__)
    try:  # the alpha portfolio: one line, only on the evening of a monthly rebalance
        from .quant import portfolio_engine
        q = portfolio_engine.digest_line(portfolio_engine.load(data_dir), now)
        if q:
            lines.append(q)
    except Exception as exc:
        log.warning("[WARN] alpha portfolio unavailable: %s", type(exc).__name__)
    return title, "\n".join(lines)


def send_digest(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None,
                send: Optional[Callable] = None) -> dict:
    """The 22:45 UTC push: always one message (signals or not). Dry run prints it and sends nothing."""
    title, body = digest(now, data_dir)
    if dry_run:
        print(f"[dry-run] would push daily digest: {title}\n  " + body.replace("\n", "\n  "))
        return {"title": title, "body": body, "sent": 0, "dry_run": True}
    if send is None:
        from .notify import _send as send
    try:
        n = send(title, body)
    except Exception as exc:
        log.error("[ERROR] daily digest push failed: %s", type(exc).__name__)
        n = 0
    print(f"daily digest: sent to {n} channel(s)" if n else "daily digest: NOT sent (no channel accepted it)")
    return {"title": title, "body": body, "sent": n, "dry_run": False}
