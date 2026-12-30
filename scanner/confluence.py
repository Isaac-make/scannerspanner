"""Cross-Compare Confluence Engine: `python -m scanner confluence [--dry-run]`.

Read-only over the three independent scanners (it never changes their files, triggers or
schedules); it only writes its own data/confluence_state.json and data/confluence_ledger.csv.

Hits read (newest per scanner per ticker, signal date inside the rolling window, default 45 days):
  COMMERCE         data/paper_ledger.csv rows that were pushed (alerted = yes), and active
                   WATCH entries in data/state.json that were pushed (alerted_at)
  INSIDER_CLUSTER  data/insider_ledger.csv rows (INSIDER_CLUSTER and INSIDER_SINGLE_LARGE: a single
                   CEO / CFO / President / Director buying >= $250k votes as the insider source too),
                   and INSIDER_CLUSTER:<ticker> / INSIDER_SINGLE_LARGE:<ticker> stamps in
                   data/insider_state.json (the intraday Form 4 watcher stamps there too)
  PEAD             data/pead_ledger.csv rows, and PEAD_BREAKOUT:<ticker> stamps in
                   data/pead_state.json (the intraday 8-K watcher's EARNINGS_8K stamps are not PEAD)
  UK_RNS           data/uk_rns_ledger.csv rows and stamps in data/uk_rns_state.json
                   (UK_RNS_UPGRADE, UK_RNS_COMMERCIAL and UK_PDMR_BUY all vote as the one UK_RNS source)
  OPTIONS_SWEEP    data/options_ledger.csv rows and stamps in data/options_state.json
  MATERIAL_8K      data/material_8k_ledger.csv rows and MATERIAL_8K:<ticker> stamps in
                   data/material_8k_state.json (8-K Item 1.01 / 7.01 / 8.01 + >= +5% on >= 2x volume)
  WIDENET          data/widenet_ledger.csv rows and stamps in data/widenet_state.json
                   (WIDENET_SOCIAL, WIDENET_CATALYST, WIDENET_FILING, WIDENET_13D, WIDENET_13G and
                   WIDENET_RVOL all vote as the one WIDENET source)

Two or more distinct sources on the same ticker inside the window. Among the original three
scanners the labels are unchanged:
  COMMERCE + INSIDER_CLUSTER   -> [CONFLUENCE | PRE_JUMP_DOUBLE]  (highest pre-earnings conviction)
  COMMERCE/INSIDER + PEAD      -> [CONFLUENCE | 2/3]
  all three                    -> [CONFLUENCE | 3/3]
When UK_RNS or OPTIONS_SWEEP is one of the votes:
  two PRE-JUMP sources         -> [CONFLUENCE | PRE_JUMP_PAIR]    (e.g. COMMERCE + OPTIONS_SWEEP,
                                                                   UK_RNS + COMMERCE)
  any other pair               -> [CONFLUENCE | 2/5]
  three, four or five sources  -> [CONFLUENCE | 3/5] ... [CONFLUENCE | 5/5]
When MATERIAL_8K (a PRE-JUMP source) is one of the votes, out of six:
  two PRE-JUMP sources         -> [CONFLUENCE | PRE_JUMP_PAIR]    (e.g. MATERIAL_8K + INSIDER_CLUSTER)
  any other pair               -> [CONFLUENCE | 2/6]              (MATERIAL_8K + PEAD)
  three to six sources         -> [CONFLUENCE | 3/6] ... [CONFLUENCE | 6/6]
When WIDENET (a PRE-JUMP source) is one of the votes, out of seven:
  two PRE-JUMP sources         -> [CONFLUENCE | PRE_JUMP_PAIR]    (e.g. WIDENET + INSIDER_CLUSTER,
                                                                   WIDENET + OPTIONS_SWEEP)
  any other pair               -> [CONFLUENCE | 2/7]              (WIDENET + PEAD)
  three to seven sources       -> [CONFLUENCE | 3/7] ... [CONFLUENCE | 7/7]
When REVISIONS (analyst revision breadth, scanner/quant/revisions.py: data/revisions_ledger.csv rows
and REVISION_MOMENTUM:<ticker> stamps in data/revisions_state.json; a PRE-JUMP source) is one of
the votes, out of eight: two PRE-JUMP sources -> PRE_JUMP_PAIR, otherwise 2/8 ... 8/8. Such a
combination is NEVER pushed: it is logged with alerted = False and held for the 22:45 UTC digest.
  The confluence ledger has no widenet_date column (its schema is frozen for the 30-day test):
  the WIDENET date and signal are in its `scanners` and `summary` columns.
  INDEX_INCLUSION  data/index_inclusion_ledger.csv rows until their effective date (backfilled rows never vote);
                   a PRE-JUMP source, counted out of nine (PRE_JUMP_PAIR, otherwise 2/9 ... 9/9), pushed as usual
Every new overlap also gets the short-squeeze multiplier tag when short interest qualifies.
Each combination (ticker + exact scanner set) alerts once per window: high-priority push first,
then a ledger row and a dedupe stamp, both written atomically. --dry-run writes and sends nothing.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import config, csvlog, timing
from .catalysts import squeeze
from .state import atomic_write_text

log = logging.getLogger(__name__)

COMMERCE, INSIDER_CLUSTER, PEAD = timing.COMMERCE, timing.INSIDER_CLUSTER, timing.PEAD
UK_RNS, OPTIONS_SWEEP, MATERIAL_8K = timing.UK_RNS, timing.OPTIONS_SWEEP, timing.MATERIAL_8K
WIDENET = timing.WIDENET
INDEX_INCLUSION = timing.INDEX_INCLUSION
REVISIONS = timing.REVISIONS
WIDENET_TYPES = (timing.WIDENET_SOCIAL, timing.WIDENET_CATALYST, timing.WIDENET_FILING,
                 timing.WIDENET_13D, timing.WIDENET_13G, timing.WIDENET_RVOL)
SCANNERS = (COMMERCE, INSIDER_CLUSTER, PEAD, UK_RNS, OPTIONS_SWEEP, MATERIAL_8K, WIDENET, REVISIONS, INDEX_INCLUSION)
DIGEST_ONLY = {REVISIONS}                                     # sources whose combinations are held, never pushed
CORE = {COMMERCE, INSIDER_CLUSTER, PEAD}                      # the original three scanners
PRE_JUMP = {COMMERCE, INSIDER_CLUSTER, UK_RNS, OPTIONS_SWEEP, MATERIAL_8K, WIDENET, REVISIONS, INDEX_INCLUSION}  # sources that fire before the move
UK_RNS_TYPES = (timing.UK_RNS_UPGRADE, timing.UK_RNS_COMMERCIAL, timing.UK_PDMR_BUY)
PRE_JUMP_DOUBLE, PRE_JUMP_PAIR = "PRE_JUMP_DOUBLE", "PRE_JUMP_PAIR"
DEFAULTS = {"window_days": 45, "min_scanners": 2,
            "sizing_gbp": {PRE_JUMP_DOUBLE: 2000, "3/3": 2500, "2/3": 1500, PRE_JUMP_PAIR: 2000,
                           "2/5": 1500, "3/5": 2500, "4/5": 3000, "5/5": 3500,
                           "2/6": 1500, "3/6": 2500, "4/6": 3000, "5/6": 3500, "6/6": 4000,
                           "2/7": 1500, "3/7": 2500, "4/7": 3000, "5/7": 3500, "6/7": 4000, "7/7": 4500,
                           "2/8": 1500, "3/8": 2500, "4/8": 3000, "5/8": 3500, "6/8": 4000, "7/8": 4500, "8/8": 5000,
                           "2/9": 1500, "3/9": 2500, "4/9": 3000, "5/9": 3500, "6/9": 4000, "7/9": 4500, "8/9": 5000, "9/9": 5000}}
LEDGER_FIELDS = ["date", "run_utc", "ticker", "label", "scanners", "commerce_date", "insider_date", "pead_date",
                 "uk_rns_date", "options_date", "material_8k_date", "days_to_earnings", "timing", "squeeze",
                 "target_gbp", "summary", "alerted"]
DATE_COLUMN = {COMMERCE: "commerce_date", INSIDER_CLUSTER: "insider_date", PEAD: "pead_date",
               UK_RNS: "uk_rns_date", OPTIONS_SWEEP: "options_date", MATERIAL_8K: "material_8k_date"}


def _dir(data_dir=None) -> Path:
    return Path(data_dir or config.DATA_DIR)


def state_path(data_dir=None) -> Path:
    return _dir(data_dir) / "confluence_state.json"


def ledger_path(data_dir=None) -> Path:
    return _dir(data_dir) / "confluence_ledger.csv"


def _csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.error("[ERROR] %s unreadable (%s): treated as empty", path.name, type(exc).__name__)
        return {}


def _d(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def in_window(d: Optional[date], today: date, window_days: int) -> bool:
    """Signal dates 0 .. window_days-1 days old count (45 days: today and the 44 before it)."""
    return d is not None and 0 <= (today - d).days < window_days


# ---------------------------------------------------------------- reading the three scanners

def read_hits(today: date, window_days: int = 45, data_dir=None) -> list[dict]:
    """[{scanner, ticker, date, summary, source}] for every hit inside the window. Disk only."""
    d = _dir(data_dir)
    hits = []
    for r in _csv(d / "paper_ledger.csv"):
        if (r.get("alerted") or "").lower() == "yes":
            summary = f"{r['layer']}: {r.get('phrase', '')}" if r.get("layer") and not r.get("phrase", "").startswith(r["layer"]) \
                else (r.get("phrase") or "")
            hits.append({"scanner": COMMERCE, "ticker": r["ticker"], "date": _d(r.get("entry_date")),
                         "summary": summary[:120], "source": "paper_ledger.csv"})
    for t, w in ((_json(d / "state.json").get("watch")) or {}).items():
        if isinstance(w, dict) and w.get("alerted_at"):
            hits.append({"scanner": COMMERCE, "ticker": t, "date": _d(w["alerted_at"]),
                         "summary": f"WATCH {w.get('layer')}: {w.get('detail')}"[:120], "source": "state.json"})
    for scanner, kind, types in ((INSIDER_CLUSTER, "insider", ("INSIDER_CLUSTER", "INSIDER_SINGLE_LARGE")),
                                 (PEAD, "pead", ("PEAD_BREAKOUT",))):
        for r in _csv(d / f"{kind}_ledger.csv"):
            if r.get("type") not in types:
                continue
            if r["type"] == "INSIDER_SINGLE_LARGE":
                summary = f"INSIDER_SINGLE_LARGE: one insider bought ${float(r.get('total_usd') or 0):,.0f}"
            elif r["type"] == "INSIDER_CLUSTER":
                summary = f"{r.get('insider_count')} insiders bought ${float(r.get('total_usd') or 0):,.0f}"
            else:
                summary = (f"EPS {float(r.get('eps_surprise_pct') or 0):+.1f}%, reaction "
                           f"{float(r.get('reaction_gain_pct') or 0):+.1f}%, volume {r.get('volume_multiple')}x")
            hits.append({"scanner": scanner, "ticker": r["ticker"], "date": _d(r.get("date")), "summary": summary,
                         "source": f"{kind}_ledger.csv"})
        for k, when in (_json(d / f"{kind}_state.json").get("alerted") or {}).items():
            t_, _, ticker = k.partition(":")
            if t_ in types and ticker:
                hits.append({"scanner": scanner, "ticker": ticker, "date": _d(when), "summary": f"{t_} alert",
                             "source": f"{kind}_state.json"})
    for scanner, kind, types in ((UK_RNS, "uk_rns", UK_RNS_TYPES),
                                 (OPTIONS_SWEEP, "options", (OPTIONS_SWEEP,)),
                                 (MATERIAL_8K, "material_8k", (MATERIAL_8K,)),
                                 (WIDENET, "widenet", WIDENET_TYPES),
                                 (REVISIONS, "revisions", (timing.REVISION_MOMENTUM,))):
        for r in _csv(d / f"{kind}_ledger.csv"):
            if r.get("type") not in types:
                continue
            if scanner == UK_RNS:
                extra = f" (£{float(r['value_gbp']):,.0f})" if r.get("value_gbp") else ""
                summary = f"{r['type']}{extra}: {r.get('headline', '')}"
            elif scanner == MATERIAL_8K:
                summary = (f"8-K Item {r.get('items')} filed {r.get('filed')}, {float(r.get('move_pct') or 0):+.1f}% "
                           f"on {r.get('volume_multiple')}x volume")
            elif scanner == WIDENET:
                summary = f"{r['type']}: {r.get('signal_detail', '')}"
            elif scanner == REVISIONS:
                summary = (f"{r.get('up_30d')} up / {r.get('down_30d')} down EPS revisions in 30d "
                           f"({r.get('breadth_pct')}% breadth)")
            else:
                summary = (f"{int(float(r.get('call_volume') or 0)):,} calls = {r.get('volume_oi_ratio')}x OI, "
                           f"C/P {r.get('call_put_ratio')}, 30d {r.get('return_30d_pct')}%")
            hits.append({"scanner": scanner, "ticker": r["ticker"], "date": _d(r.get("date")), "summary": summary[:120],
                         "source": f"{kind}_ledger.csv"})
        for k, when in (_json(d / f"{kind}_state.json").get("alerted") or {}).items():
            t_, _, ticker = k.partition(":")
            if t_ in types and ticker:
                hits.append({"scanner": scanner, "ticker": ticker, "date": _d(when), "summary": f"{t_} alert",
                             "source": f"{kind}_state.json"})
    for r in _csv(d / "index_inclusion_ledger.csv"):   # votes until its effective date: after it the funds have bought
        eff = _d(r.get("effective_date"))
        if r.get("type") == INDEX_INCLUSION and r.get("trade_mode") != "BACKFILL" and eff and eff >= today:
            hits.append({"scanner": INDEX_INCLUSION, "ticker": r["ticker"], "date": _d(r.get("date")),
                         "summary": f"joins the {r.get('index_name')}, effective {eff.isoformat()}", "source": "index_inclusion_ledger.csv"})
    return [h for h in hits if in_window(h["date"], today, window_days)]


def by_ticker(hits: list[dict]) -> dict[str, dict[str, dict]]:
    """Pure: newest hit per scanner per ticker (a ledger row beats a bare state stamp on the same day)."""
    out: dict[str, dict[str, dict]] = {}
    for h in hits:
        cur = out.setdefault(h["ticker"], {}).get(h["scanner"])
        better = cur is None or h["date"] > cur["date"] or (h["date"] == cur["date"] and "ledger" in h["source"]
                                                              and "ledger" not in cur["source"])
        if better:
            out[h["ticker"]][h["scanner"]] = h
    return out


def label(scanners) -> str:
    s = set(scanners)
    if s <= CORE:  # the original three scanners: labels unchanged
        if len(s) >= 3:
            return "3/3"
        return PRE_JUMP_DOUBLE if s == {COMMERCE, INSIDER_CLUSTER} else "2/3"
    if len(s) == 2 and s <= PRE_JUMP:
        return PRE_JUMP_PAIR
    return f"{len(s)}/{_of(s)}"


def _of(scanners) -> int:
    """How many sources a combination is counted out of: 3 (original), 5, 6 with MATERIAL_8K, 7 with WIDENET,
    8 with REVISIONS, 9 with INDEX_INCLUSION."""
    s = set(scanners)
    return 3 if s <= CORE else 9 if INDEX_INCLUSION in s else 8 if REVISIONS in s else 7 if WIDENET in s else 6 if MATERIAL_8K in s else 5


def overlaps(hits: list[dict], min_scanners: int = 2) -> list[dict]:
    """Pure: tickers flagged by >= min_scanners distinct scanners."""
    out = []
    for t, per in sorted(by_ticker(hits).items()):
        if len(per) >= min_scanners:
            scs = [s for s in SCANNERS if s in per]
            out.append({"ticker": t, "scanners": scs, "label": label(scs), "hits": {s: per[s] for s in scs}})
    return out


def combo_key(o: dict) -> str:
    return f"{o['ticker']}:{'+'.join(o['scanners'])}"


# ---------------------------------------------------------------- alerting

def alert_text(o: dict, sizing: dict) -> tuple[str, str]:
    """Pure: (title, body) of the confluence push."""
    of = _of(o["scanners"])
    lines = [f"Scanners agreeing: {' + '.join(o['scanners'])} ({len(o['scanners'])}/{of})"]
    for s in o["scanners"]:
        h = o["hits"][s]
        lines.append(f"- {timing.prefix(s)} {h['date'].isoformat()}: {h['summary']}")
    lines.append(timing.line(o.get("pre_earnings")))
    if o.get("squeeze"):
        lines.append(squeeze.line(o["squeeze"]))
    gbp = sizing.get(o["label"])
    lines.append(f"Target size: £{gbp:,.0f} paper position ({o['label']}, confluence.sizing_gbp)" if gbp
                 else "Target size: not configured")
    return f"[CONFLUENCE | {o['label']}] {o['ticker']}{squeeze.suffix(o.get('squeeze'))}", "\n".join(lines)


def _default_send(title: str, body: str) -> int:
    from .notify import _send
    return _send(title, body)  # Priority: high


def run(dry_run: bool = False, now: Optional[datetime] = None, data_dir=None, cfg: Optional[dict] = None,
        send: Callable = _default_send, earnings_fn: Optional[Callable] = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = now.date()
    c = {**DEFAULTS, **(cfg if cfg is not None else (config.settings().get("confluence") or {}))}
    window_days, sizing = int(c["window_days"]), {**DEFAULTS["sizing_gbp"], **(c.get("sizing_gbp") or {})}
    sp, lp = state_path(data_dir), ledger_path(data_dir)
    st = _json(sp)
    st["alerted"] = {k: v for k, v in (st.get("alerted") or {}).items() if in_window(_d(v), today, window_days)}

    found = overlaps(read_hits(today, window_days, data_dir), int(c["min_scanners"]))
    new, dupes, rows, sent = [], [], [], 0
    run_utc = now.isoformat(timespec="minutes")
    for o in found:
        k = combo_key(o)
        if k in st["alerted"]:
            dupes.append(k)
            continue
        try:
            days = (earnings_fn or timing.next_earnings_days)(o["ticker"], now)
        except Exception as exc:
            log.info("next earnings failed for %s: %s", o["ticker"], type(exc).__name__)
            days = None
        o["pre_earnings"] = timing.pre_earnings(days)
        o["squeeze"] = squeeze.check(o["ticker"])  # multiplier tag, never a gate
        title, body = alert_text(o, sizing)
        new.append(k)
        held = bool(DIGEST_ONLY & set(o["scanners"]))
        if dry_run:
            print(f"[dry-run] would {'hold for the digest' if held else 'push (high)'}: {title}\n  " + body.replace("\n", "\n  "))
            continue
        if held:
            n = 0  # a revisions vote: logged, held for the 22:45 UTC digest, no daytime push
        else:
            try:
                n = send(title, body)  # alert first ...
            except Exception as exc:
                log.error("confluence push failed for %s: %s", k, exc)
                n = 0
        sent += n
        st["alerted"][k] = today.isoformat()  # ... record second
        hd = {s: o["hits"][s]["date"].isoformat() for s in o["scanners"]}
        rows.append({"date": today.isoformat(), "run_utc": run_utc, "ticker": o["ticker"], "label": o["label"],
                     "scanners": "+".join(o["scanners"]), **{DATE_COLUMN[s]: d for s, d in hd.items() if s in DATE_COLUMN},
                     "days_to_earnings": o["pre_earnings"]["days_to_earnings"], "timing": o["pre_earnings"]["timing"],
                     "squeeze": squeeze.ledger_value(o["squeeze"]),
                     "target_gbp": sizing.get(o["label"]),
                     "summary": " | ".join(f"{s}: {o['hits'][s]['summary']}" for s in o["scanners"]), "alerted": bool(n)})
    summary = {"run_utc": run_utc, "window_days": window_days, "dry_run": dry_run,
               "overlaps": [f"{combo_key(o)} [{o['label']}]" for o in found], "new": new,
               "duplicates_suppressed": dupes, "pushes_sent": sent}
    if not dry_run and rows:  # nothing new -> nothing written (no empty commits)
        old = lp.read_text(encoding="utf-8") if lp.exists() else ""
        atomic_write_text(lp, csvlog.append_text(old, rows, LEDGER_FIELDS))  # keeps scorecard columns
        st["last_run"] = summary
        atomic_write_text(sp, json.dumps(st, indent=1, sort_keys=True, default=str) + "\n")
    return {"summary": summary, "overlaps": found}


def report(out: dict) -> str:
    s = out["summary"]
    lines = [f"Confluence {s['run_utc']} ({s['window_days']}-day window)"
             + (" (dry run: nothing written or sent)" if s["dry_run"] else ""),
             f"  overlaps {s['overlaps'] or 'none'}",
             f"  new {s['new'] or 'none'} | suppressed (once per window) {s['duplicates_suppressed'] or 'none'}"
             f" | pushes sent {s['pushes_sent']}"]
    return "\n".join(lines)
