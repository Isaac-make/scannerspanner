"""Self-healing watchdog: `python -m scanner watchdog [--dry-run]` (end of the 22:45 UTC weekday scorecard).

Silent auto-repair, every run:
  1. JSON health   data/heartbeat.json, open_trades.json, learnings.json, alpha_portfolio.json,
                   alpha_backtest.json, position_sizes.json, regime.json and every data/*_state.json
                   are parsed; a malformed (or, for heartbeat / open_trades, missing) file is rebuilt:
                   a *_state.json from its own ledger (alert stamps of the last 45 days, so dedupe
                   still holds), learnings from the ledgers, the rest reset to a clean empty document
                   that the next scheduled run fills.
  2. Stale engines a weekday engine (COMMERCE, INSIDER, UK_RNS, OPTIONS_SWEEP, PEAD, MATERIAL_8K,
                   WIDENET, INDEX_INCLUSION) whose last heartbeat is > 26 weekday hours old gets ONE recovery pass a day
                   (`python -m scanner <its command>`, 15-minute timeout). Recovery runs in this job:
                   clock.yml stays the only workflow dispatcher.
  3. Pruning       duplicate (ticker, date, type) rows and impossible NaN / <= 0 entry prices are
                   stripped from data/widenet_ledger.csv, and duplicate / unpriced trades from
                   open_trades.json. The six frozen 30-day test ledgers (FROZEN) are never touched.
  4. Rotation      data/runs/*.json older than 14 days are deleted.

Exception-only alerting: one ntfy push titled [WATCHDOG ALERT], only when an engine has failed on 2
consecutive days (stale after its recovery pass, or errors in its heartbeat) or a repair itself
failed. Otherwise silent. State in data/watchdog_state.json.
"""
from __future__ import annotations

import json
import logging
import math
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from .config import DATA_DIR

log = logging.getLogger(__name__)

FROZEN = ("paper_ledger.csv", "insider_ledger.csv", "uk_rns_ledger.csv", "options_ledger.csv", "pead_ledger.csv",
          "confluence_ledger.csv")
CORE_JSON = ("heartbeat.json", "open_trades.json", "learnings.json", "alpha_portfolio.json", "alpha_backtest.json",
             "position_sizes.json", "regime.json")
MUST_EXIST = ("heartbeat.json", "open_trades.json")
WEEKDAY_ENGINES = ("COMMERCE", "INSIDER", "UK_RNS", "OPTIONS_SWEEP", "PEAD", "MATERIAL_8K", "WIDENET",
                   "INDEX_INCLUSION")
RECOVERY = {"COMMERCE": "scan", "INSIDER": "catalysts", "PEAD": "catalysts", "MATERIAL_8K": "catalysts",
            "UK_RNS": "watch-rns", "OPTIONS_SWEEP": "watch-options", "WIDENET": "watch-widenet",
            "INDEX_INCLUSION": "watch-index-inclusion"}
STALE_HOURS = 26
RUNS_KEEP_DAYS = 14
STAMP_DAYS = 45
RECOVERY_TIMEOUT = 900
STATE = "watchdog_state.json"
TITLE = "[WATCHDOG ALERT]"


# ---------------------------------------------------------------- pure checks
def json_status(p: Path) -> str:
    """ok | missing | corrupt (unparseable, or not a JSON object)."""
    if not p.exists():
        return "missing"
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return "corrupt"
    return "ok" if isinstance(doc, dict) else "corrupt"


def weekday_hours(since: datetime, now: datetime) -> float:
    """Pure: hours between since and now, not counting Saturdays and Sundays (UTC)."""
    if since >= now:
        return 0.0
    total, t = 0.0, since
    while t < now:
        nxt = min(now, datetime.combine(t.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
        if t.weekday() < 5:
            total += (nxt - t).total_seconds() / 3600
        t = nxt
    return total


def stale_engines(hb: dict, now: datetime, engines=WEEKDAY_ENGINES) -> list[str]:
    """Pure: weekday engines whose last heartbeat is > 26 weekday hours old (or that never ran).
    On a Saturday / Sunday nothing is stale."""
    if now.weekday() >= 5:
        return []
    out = []
    for e in engines:
        ts = str(((hb.get("engines") or {}).get(e) or {}).get("run_utc") or "")
        try:
            last = datetime.fromisoformat(ts).astimezone(timezone.utc)
        except ValueError:
            out.append(e)
            continue
        if weekday_hours(last, now) > STALE_HOURS:
            out.append(e)
    return out


def bad_price(x) -> bool:
    """Pure: an impossible price (NaN, inf, zero or negative). Empty = unknown, not bad."""
    if x is None or str(x).strip() == "":
        return False
    try:
        v = float(x)
    except (TypeError, ValueError):
        return True
    return math.isnan(v) or math.isinf(v) or v <= 0


def prune_rows(rows: list[dict], key=("ticker", "date", "type"), price_col: str = "entry_price") -> tuple[list[dict], int, int]:
    """Pure: (kept rows, duplicates removed, bad prices removed); the first of a duplicate set is kept."""
    seen, out, dup, bad = set(), [], 0, 0
    for r in rows:
        k = tuple(str(r.get(c) or "") for c in key)
        if k in seen:
            dup += 1
            continue
        if bad_price(r.get(price_col)):
            bad += 1
            continue
        seen.add(k)
        out.append(r)
    return out, dup, bad


def stamps_from_ledger(rows: list[dict], today: date, days: int = STAMP_DAYS) -> dict:
    """Pure: {"TYPE:TICKER": date} alert stamps from a ledger's rows of the last `days` days."""
    out = {}
    for r in rows:
        d, t, typ = str(r.get("date") or "")[:10], r.get("ticker"), r.get("type")
        try:
            age = (today - date.fromisoformat(d)).days
        except ValueError:
            continue
        if t and typ and 0 <= age <= days and d > out.get(f"{typ}:{t}", ""):
            out[f"{typ}:{t}"] = d
    return out


def runs_to_prune(names: list[str], today: date, keep_days: int = RUNS_KEEP_DAYS) -> list[str]:
    """Pure: data/runs file names (YYYY-MM-DD...json) dated more than keep_days before today."""
    out = []
    for n in names:
        try:
            d = date.fromisoformat(n[:10])
        except ValueError:
            continue
        if (today - d).days > keep_days:
            out.append(n)
    return sorted(out)


# ---------------------------------------------------------------- repair
def _write(p: Path, doc: dict, dry_run: bool) -> None:
    if not dry_run:
        from .state import atomic_write_text
        atomic_write_text(p, json.dumps(doc, indent=1, sort_keys=True, default=str) + "\n")


def rebuild(name: str, d: Path, today: date) -> dict:
    """The clean replacement document for a missing / malformed JSON file (offline)."""
    from . import csvlog
    if name.endswith("_state.json"):
        ledger = d / name.replace("_state.json", "_ledger.csv")
        rows = csvlog.read(ledger)[1] if ledger.exists() else []
        return {"alerted": stamps_from_ledger(rows, today), "rebuilt_by_watchdog": today.isoformat()}
    if name == "heartbeat.json":
        return {"engines": {}}
    if name == "open_trades.json":
        from .scorecard import open_trades_doc
        return open_trades_doc([])
    if name == "learnings.json":
        try:
            from . import learnings
            return learnings.from_ledgers(d, today)
        except Exception:
            return {}
    return {}


def repair_json(d: Path, today: date, dry_run: bool = False) -> tuple[list[str], list[str]]:
    """(repaired file names, failures)."""
    names = list(CORE_JSON) + sorted(p.name for p in d.glob("*_state.json"))
    fixed, failed = [], []
    for n in dict.fromkeys(names):
        st = json_status(d / n)
        if st == "ok" or (st == "missing" and n not in MUST_EXIST):
            continue
        try:
            _write(d / n, rebuild(n, d, today), dry_run)
            fixed.append(f"{n} ({st})")
            log.info("watchdog: rebuilt %s (%s)", n, st)
        except Exception as exc:
            failed.append(f"{n}: {type(exc).__name__}")
    return fixed, failed


def prune_files(d: Path, dry_run: bool = False) -> dict:
    from . import csvlog
    from .state import atomic_write_text
    out = {}
    p = d / "widenet_ledger.csv"
    if p.exists():
        header, rows = csvlog.read(p)
        kept, dup, bad = prune_rows(rows)
        if dup or bad:
            if not dry_run:
                atomic_write_text(p, csvlog.render(header, kept))
            out["widenet_ledger.csv"] = {"duplicates": dup, "bad_prices": bad}
    p = d / "open_trades.json"
    if json_status(p) == "ok":
        doc = json.loads(p.read_text(encoding="utf-8"))
        trades = doc.get("trades") or []
        kept, dup, bad = prune_rows(trades, key=("ticker", "date", "engine"), price_col="entry_close")
        if dup or bad:
            from .scorecard import open_trades_doc
            new = {**doc, **open_trades_doc(kept)}
            _write(p, new, dry_run)
            out["open_trades.json"] = {"duplicates": dup, "bad_prices": bad}
    return out


def rotate_runs(d: Path, today: date, dry_run: bool = False) -> list[str]:
    runs = d / "runs"
    if not runs.is_dir():
        return []
    gone = runs_to_prune([p.name for p in runs.glob("*.json")], today)
    if not dry_run:
        for n in gone:
            (runs / n).unlink(missing_ok=True)
    return gone


def _recover(cmd: str) -> bool:
    try:
        r = subprocess.run([sys.executable, "-m", "scanner", cmd], timeout=RECOVERY_TIMEOUT)
        return r.returncode == 0
    except Exception as exc:
        log.warning("[WARN] watchdog recovery %s failed: %s", cmd, type(exc).__name__)
        return False


def _default_send(title: str, body: str) -> int:
    from .notify import _send
    return _send(title, body, urgent=True)


# ---------------------------------------------------------------- run
def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, recover_fn: Callable = _recover,
        send: Callable = _default_send) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    d = Path(data_dir or DATA_DIR)
    sp = d / STATE
    st = json.loads(sp.read_text(encoding="utf-8")) if json_status(sp) == "ok" else {}
    fixed, failed = repair_json(d, today, dry_run)
    pruned = prune_files(d, dry_run)
    rotated = rotate_runs(d, today, dry_run)
    hb = json.loads((d / "heartbeat.json").read_text(encoding="utf-8")) if json_status(d / "heartbeat.json") == "ok" else {}
    stale = stale_engines(hb, now)
    recovered, still = {}, []
    done = st.get("recovered") or {}
    ran_cmds: dict = {}
    for e in stale:
        if done.get(e) == today.isoformat():
            still.append(e)
            continue
        cmd = RECOVERY[e]
        if cmd not in ran_cmds:
            ran_cmds[cmd] = False if dry_run else recover_fn(cmd)
        recovered[e] = ran_cmds[cmd]
        done[e] = today.isoformat()
        if not recovered[e]:
            still.append(e)
    today_s = today.isoformat()
    errored = [e for e in WEEKDAY_ENGINES if str(((hb.get("engines") or {}).get(e) or {}).get("run_utc") or "")[:10] == today_s
               and int(((hb.get("engines") or {}).get(e) or {}).get("error") or 0) > 0]
    failing = set(still) | set(errored)
    streak = st.get("fail_streak") or {}
    for e in WEEKDAY_ENGINES:
        cur = streak.get(e) or {}
        if now.weekday() >= 5:
            continue
        if e in failing:
            if cur.get("last") != today_s:
                streak[e] = {"days": int(cur.get("days") or 0) + 1, "last": today_s}
        else:
            streak[e] = {"days": 0, "last": today_s}
    alarm = [e for e, v in streak.items() if (v or {}).get("days", 0) >= 2 and (v or {}).get("last") == today_s]
    alert = None
    if (alarm or failed) and st.get("alerted_on") != today_s:
        lines = [f"{e}: failing {streak[e]['days']} days in a row" for e in alarm] + [f"repair failed: {f}" for f in failed]
        alert = (f"{TITLE} {len(alarm) + len(failed)} problem(s) need you", "\n".join(lines))
        if not dry_run:
            try:
                send(*alert)
                st["alerted_on"] = today_s
            except Exception as exc:
                log.error("[ERROR] watchdog alert failed: %s", type(exc).__name__)
    summary = {"run_utc": now.isoformat(timespec="minutes"), "dry_run": dry_run, "repaired": fixed, "repair_failed": failed,
               "pruned": pruned, "runs_rotated": len(rotated), "stale": stale, "recovered": recovered,
               "errored_today": errored, "alerting": alarm, "alert_sent": bool(alert) and not dry_run}
    if not dry_run:
        _write(sp, {**st, "recovered": {k: v for k, v in done.items() if v >= (today - timedelta(days=7)).isoformat()},
                    "fail_streak": streak, "last_run": summary}, False)
    return {"summary": summary, "alert": alert}


def report(out: dict) -> str:
    s = out["summary"]
    return (f"Watchdog {s['run_utc']}" + (" (dry run)" if s["dry_run"] else "") +
            f": repaired {s['repaired'] or 'none'} | pruned {s['pruned'] or 'none'} | runs rotated {s['runs_rotated']} | "
            f"stale {s['stale'] or 'none'} | recovered {s['recovered'] or 'none'} | alert {'SENT' if s['alert_sent'] else 'none'}")
