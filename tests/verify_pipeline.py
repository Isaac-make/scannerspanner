"""End-to-end replay smoke test: known mock payloads through every scanner engine, dry run, no network.

    python tests/verify_pipeline.py        # runs these checks with pytest and prints a pass / fail report
    pytest tests/verify_pipeline.py        # same checks inside the normal suite

Every engine runs on its public entry point with injected fakes, in a temp data dir or dry-run mode:
COMMERCE, INSIDER_CLUSTER, UK_RNS (contract win + PDMR pence maths), OPTIONS_SWEEP, PEAD, MATERIAL_8K
(commercial vs routine 8-K), confluence's 45-day overlap, the scorecard's entry session and GBX maths,
merge3.py's three-way merge of concurrent ledger / state edits, the dashboard script parsing every
ledger header, the system heartbeat (per-engine health, near-misses, its dashboard rendering) and the
22:45 UTC proof-of-life digest (dry run: printed, never sent), and Task E's thread-safe SEC token bucket,
the 13D / 13G parser, the RVOL >= 3.0x detector, the market-wide EDGAR poller, the UK RNS fast poller and
mid-loop instant ntfy dedupe, and Task F's Scoreboard Verdict (friction-adjusted hit rates,
£1,000-per-alert virtual P&L, PROVEN EDGE / TESTING / NO EDGE, the digest's standings), and Task G's
dashboard (four panels in order, signal feed, health pill / heartbeat drawer, no requests for missing files), and
Task H's open-trade mark-to-market (scorecard_marks.json, entry wait text, net £1,000 P&L, Open P&L pill), and
Task I's Wide-Net noise filters (bullish-only prediction-market jumps inside 20-85%, RVOL breakouts of +4% to
+18% after a -15%..+15% month on liquid names) and the NTFY_TOPIC env audit of every alerting workflow, and
the two-tier phone routing (only CONFLUENCE / INSIDER_CLUSTER / PEAD / UK upgrade / PDMR >= £100k / PROVEN EDGE
engines push by day; the rest log silently) with the 22:45 UTC digest's top-5 held alerts, open-trade marks
and verdict line, and clock.yml's 22:45 Mon-Fri scorecard dispatch, and Task J's Open Trades tracker
(data/open_trades.json: net % and £1,000 value after US / UK friction, pending entries, the dashboard table)
and Wide-Net precision gates (13G >= +50% to >= 7.5%, RVOL top-25% close above the 50-day average,
sub-$250M biotech 8-Ks skipped, <= 5 Wide-Net alerts per UTC day, strongest first).
The live data/ directory is hashed before and after: nothing here may touch it.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scanner import confluence, csvlog, heartbeat, ledger, notify, scorecard, timing, wide_net  # noqa: E402
from scanner.catalysts import (DATA_MISSING, HIT, INSIDER_CLUSTER, NO_SIGNAL, PEAD_BREAKOUT,  # noqa: E402
                               fast_watch as fw, insider, options_flow as opt, pead, squeeze, store, uk_rns as rns)
from scanner.commerce import run as commerce  # noqa: E402
from scanner.config import DATA_DIR  # noqa: E402
from tests import test_catalysts as tcat, test_commerce as tc, test_fast_watch as tfw, test_new_checkers as tnc  # noqa: E402
from tests import test_dashboard as tdash  # noqa: E402

_PROVEN_ENGINES = notify.proven_engines  # the real one (conftest pins it per test to "no engine proven")

NODE = shutil.which("node")
JS = ROOT / "assets" / "catalysts.js"


def _data_hash() -> str:
    h = hashlib.md5()
    for p in sorted(Path(DATA_DIR).rglob("*")):
        if p.is_file() and "runs" not in p.relative_to(DATA_DIR).parts:
            h.update(str(p.relative_to(DATA_DIR)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


@pytest.fixture(scope="module", autouse=True)
def live_data_untouched():
    before = _data_hash()
    yield
    assert _data_hash() == before, "a replay check modified the live data/ directory"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(squeeze, "check", lambda t, timeout=None: None)        # no Yahoo short-interest calls
    monkeypatch.setattr(timing, "next_earnings_days", lambda t, now=None: None)


# ---------------------------------------------------------------- engines

def test_commerce_replay_watch_without_writing(tmp_path):
    deps = tc.fake_deps(layer_c=tc.UNC, news_demand=lambda *a: dict(tc.NEWS_HIT))
    lp = (tmp_path / "paper_ledger.csv", tmp_path / "paper_ledger.jsonl")
    r = commerce.scan([tc.co("AAA", "WHOLESALE_ONLY")], deadline=1e9, dry_run=True, deps=deps, now=tc.NOW,
                      state_path=tmp_path / "state.json", ledger_paths=lp)
    rec = r["records"][0]
    assert rec["outcome"] == "WATCH" and rec["layer_b"]["press_boost"] is True
    assert not lp[0].exists(), "dry run wrote the paper ledger"


def test_commerce_ledger_rows_carry_their_alert_time(tmp_path):
    deps = tc.fake_deps(layer_c=tc.UNC, news_demand=lambda *a: dict(tc.NEWS_HIT))
    lp = (tmp_path / "paper_ledger.csv", tmp_path / "paper_ledger.jsonl")
    commerce.scan([tc.co("AAA", "WHOLESALE_ONLY")], deadline=1e9, deps=deps, now=tc.NOW,
                  state_path=tmp_path / "state.json", ledger_paths=lp)
    row, = csv.DictReader(open(lp[0], encoding="utf-8"))
    assert row["alert_utc"] == tc.NOW.isoformat(timespec="minutes") and row["entry_date"] == tc.NOW.date().isoformat()


def test_insider_cluster_replay():
    hit = insider.cluster("ELF", [tcat.buy("a", 60_000), tcat.buy("b", 45_000)], tcat.TODAY)
    assert hit["status"] == HIT and hit["type"] == INSIDER_CLUSTER and hit["insider_count"] == 2
    assert insider.cluster("ELF", [tcat.buy("a", 60_000)], tcat.TODAY)["status"] != HIT


def test_uk_rns_replay_contract_win_and_pdmr_pence():
    sigs, _ = rns.news_signals({"ticker": "W7L.L"}, "Warpaint has signed a new supply agreement with Tesco "
                                                   "covering 600 stores.")
    assert [s["type"] for s in sigs] == [rns.COMMERCIAL]
    up, _ = rns.news_signals({"ticker": "W7L.L"}, "Trading is ahead of the Board's expectations.")
    assert [s["type"] for s in up] == [rns.UPGRADE]
    # 100,000 shares at 55.0p = £55,000, not £5.5m: pence are divided by 100
    p = rns.pdmr_buy(tnc.mar("Market purchase of shares", "Price(s) Volume(s) 55.0p 100,000"))
    assert p["status"] == HIT and p["value_gbp"] == 55000.0


def test_options_sweep_replay_dry_run(tmp_path):
    chains = [tnc.chain(cv=1200, coi=300, pv=200)]
    closes = tnc.uptrend_closes(tnc.TODAY)
    out = opt.scan(dry_run=True, now=tnc.NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={},
                   fetch=lambda sym, today, lo, hi: (chains, closes), send=tfw.never, data_dir=tmp_path,
                   earnings_fn=lambda t, now: None, catalyst_fn=lambda t: ["INSIDER 2026-12-07"])
    assert out["summary"]["hits"] == ["OPTIONS_SWEEP:ELF"] and list(tmp_path.iterdir()) == []


def test_pead_replay():
    b = tcat.bars()
    r = pead.evaluate("ELF", tcat.report(b=b), b, tcat.NOW)
    assert r["status"] == HIT and r["type"] == PEAD_BREAKOUT and r["reaction_gain_pct"] == 8.0
    empty = pead.check({"ticker": "W7L.L"}, tcat.NOW, fetch=lambda s: ([], b))
    assert empty["status"] == DATA_MISSING                     # no earnings dates is never "0 signals"


def test_material_8k_replay_commercial_fires_routine_does_not():
    subs = tfw.subs_8k([("8-K", tfw.M1, tfw.TODAY.isoformat(), "1.01,9.01", "elf8k.htm")])

    def check(text):
        return fw.material_check({"ticker": "ELF", "geo": "US"}, tfw.TODAY,
                                 get=lambda u: tfw.Resp(text if u.endswith(".txt") else "", data=subs),
                                 bars_fn=lambda t: tfw.bars(10.6, 2200), cik_lookup=lambda t: tfw.ELF)
    hit = check(tfw.ELF_8K_TEXT)
    assert hit["status"] == HIT and "distribution agreement" in hit["catalyst"]
    assert check(tfw.ROUTINE_8K_TEXT)["status"] == NO_SIGNAL
    assert check("")["status"] == DATA_MISSING


def test_material_8k_keeps_the_sec_acceptance_time():
    assert fw.accepted_utc("2026-12-07T16:05:12.000Z") == "2026-12-07T16:05:12+00:00"
    assert fw.accepted_utc("2026-12-07T11:05:12-05:00") == "2026-12-07T16:05:12+00:00"
    assert fw.accepted_utc(None) is None and "accepted_utc" in store.MATERIAL_FIELDS


def test_confluence_45_day_overlap_replay(tmp_path):
    now = datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc)

    def seed(kind, typ, ticker, day):
        store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": ticker, "type": typ, "alerted": True}],
                            store.ledger_path(kind, tmp_path))
    seed(store.INSIDER, INSIDER_CLUSTER, "ELF", now.date() - timedelta(days=40))   # inside 45 days
    seed(store.PEAD, PEAD_BREAKOUT, "ELF", now.date())
    seed(store.INSIDER, INSIDER_CLUSTER, "CROX", now.date() - timedelta(days=50))  # outside
    seed(store.PEAD, PEAD_BREAKOUT, "CROX", now.date())
    before = sorted(p.name for p in tmp_path.iterdir())
    out = confluence.run(dry_run=True, now=now, data_dir=tmp_path, cfg={}, send=tfw.never,
                         earnings_fn=lambda t, n: None)
    assert [o["ticker"] for o in out["overlaps"]] == ["ELF"]
    assert sorted(p.name for p in tmp_path.iterdir()) == before          # dry run: nothing written


# ---------------------------------------------------------------- scorecard

def _sessions(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_scorecard_aout_replay_from_the_pead_ledger():
    """The AOUT row as logged in data/pead_ledger.csv (Sunday 2026-12-06 18:25 UTC, close 19.25)."""
    row = {"date": "2026-12-06", "run_utc": "2026-12-06T18:25+00:00", "ticker": "AOUT", "close": "19.25"}
    ds = _sessions(date(2026, 12, 7), 25)
    bars = [(d, 19.0 + i * 0.1, 19.1 + i * 0.1, 18.9 + i * 0.1, 19.0 + i * 0.1) for i, d in enumerate(ds)]
    cells = scorecard.score_row(row, "date", bars)
    assert cells["price_0d"] == 19.0                     # Monday's close, not the 19.25 seen at alert time
    assert cells["ret_1d_pct"] == round((19.1 / 19.0 - 1) * 100, 2)
    assert cells["ret_20d_pct"] == round((21.0 / 19.0 - 1) * 100, 2)
    line = scorecard.summarize("PEAD", [{**row, **cells}])
    assert (line["alerts"], line["scored_5d"]) == (1, 1)


def test_scorecard_gbx_returns_are_unit_free():
    ds = _sessions(date(2026, 11, 2), 25)
    pence = [(d, 250.0 + i, 251.0 + i, 249.0 + i, 250.0 + i) for i, d in enumerate(ds)]
    gbp = scorecard.to_gbp(pence, "GBp")
    row = {"date": "2026-11-02", "run_utc": "2026-11-02T07:05+00:00", "ticker": "W7L.L"}
    a, b = scorecard.score_row(row, "date", gbp), scorecard.score_row(row, "date", pence)
    assert a["price_0d"] == 2.5 and b["price_0d"] == 250.0
    assert all(a[f"ret_{n}d_pct"] == b[f"ret_{n}d_pct"] for n in (1, 5, 10, 20))


def test_scorecard_after_close_alert_enters_next_session():
    ds = _sessions(date(2026, 11, 2), 25)
    bars = [(d, 10 + i, 10 + i, 10 + i, 10.0 + i) for i, d in enumerate(ds)]
    late = {"date": "2026-11-02", "run_utc": "2026-11-02T21:30+00:00", "ticker": "ELF"}
    assert scorecard.score_row(late, "date", bars)["price_0d"] == 11.0


# ---------------------------------------------------------------- merge3

def _merge3():
    spec = importlib.util.spec_from_file_location("merge3", ROOT / ".github" / "actions" / "commit-data" / "merge3.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_merge3_keeps_rows_from_concurrent_ledger_appends():
    m = _merge3()
    f = store.MATERIAL_FIELDS
    base = csvlog.render(f, [{"date": "2026-12-04", "ticker": "ELF", "type": "MATERIAL_8K", "accession": "a0"}])
    remote = csvlog.append_text(base, [{"date": "2026-12-07", "ticker": "CROX", "type": "MATERIAL_8K",
                                        "accession": "a1"}], f)
    ours = csvlog.append_text(base, [{"date": "2026-12-07", "ticker": "DECK", "type": "MATERIAL_8K",
                                      "accession": "a2", "catalyst": "distribution agreement"}], f)
    merged = m.merge_csv(base, remote, ours)
    assert [r["accession"] for r in csvlog.parse(merged)[1]] == ["a0", "a1", "a2"]
    assert merged == csvlog.merge_rows(base, remote, ours)          # the Action and the package agree
    # the scorecard filled remote's copy of a row while ours appended: one row, scores kept, nothing lost
    scored = csvlog.render(f + csvlog.SCORE_COLS, [{**r, "price_0d": "10.0"} if r["accession"] == "a0" else r
                                                   for r in csvlog.parse(remote)[1]])
    out = csvlog.parse(m.merge_csv(base, scored, ours))[1]
    assert [r["accession"] for r in out] == ["a0", "a1", "a2"] and out[0]["price_0d"] == "10.0"


def test_merge3_keeps_keys_from_concurrent_state_edits():
    m = _merge3()
    base = json.dumps({"alerted": {"MATERIAL_8K:ELF": "2026-12-01"}, "last_run": {"hits": 0}})
    remote = json.dumps({"alerted": {"MATERIAL_8K:ELF": "2026-12-01", "UK_RNS_COMMERCIAL:W7L.L": "2026-12-07"},
                         "last_run": {"hits": 1}})
    ours = json.dumps({"alerted": {"MATERIAL_8K:ELF": "2026-12-01", "MATERIAL_8K:CROX": "2026-12-07"},
                       "last_run": {"hits": 2}})
    merged = json.loads(m.merge_text("data/x_state.json", base, remote, ours))
    assert set(merged["alerted"]) == {"MATERIAL_8K:ELF", "UK_RNS_COMMERCIAL:W7L.L", "MATERIAL_8K:CROX"}
    assert merged["last_run"] == {"hits": 2}                         # newer write wins on a scalar


def test_merge3_keeps_both_engines_from_concurrent_heartbeat_writes():
    m = _merge3()
    e = lambda t, n: heartbeat.entry(t, n, 0)
    base = json.dumps({"engines": {"PEAD": e("2026-12-06T21:35+00:00", 260)}, "updated": "2026-12-06T21:35+00:00"})
    remote = json.dumps({"engines": {"PEAD": e("2026-12-06T21:35+00:00", 260),
                                     "UK_RNS": e("2026-12-07T12:30+00:00", 48)}, "updated": "2026-12-07T12:30+00:00"})
    ours = json.dumps({"engines": {"PEAD": e("2026-12-06T21:35+00:00", 260),
                                   "OPTIONS_SWEEP": e("2026-12-07T12:31+00:00", 212)}, "updated": "2026-12-07T12:31+00:00"})
    merged = json.loads(m.merge_text("data/heartbeat.json", base, remote, ours))
    assert set(merged["engines"]) == {"PEAD", "UK_RNS", "OPTIONS_SWEEP"}
    assert merged["engines"]["UK_RNS"]["tickers"] == 48 and merged["engines"]["OPTIONS_SWEEP"]["tickers"] == 212


# ---------------------------------------------------------------- dashboard

def _js(expr: str, data=None):
    prog = (f"const C = require({json.dumps(str(JS))});"
            "const D = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            f"Promise.resolve(({expr})).then(v => process.stdout.write(JSON.stringify(v)));")
    r = subprocess.run([NODE, "-e", prog], input=json.dumps(data), capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_parses_every_ledger_header_and_new_tags():
    rows = {
        "paper_ledger.csv": (ledger.FIELDS, {"entry_date": "2026-12-07", "ticker": "AAA", "alert_utc": "2026-12-07T11:00+00:00"}),
        "insider_ledger.csv": (store.LEDGER_FIELDS, {"date": "2026-12-07", "ticker": "ELF", "type": INSIDER_CLUSTER}),
        "pead_ledger.csv": (store.LEDGER_FIELDS, {"date": "2026-12-06", "ticker": "AOUT", "type": PEAD_BREAKOUT}),
        "uk_rns_ledger.csv": (rns.LEDGER_FIELDS, {"date": "2026-12-07", "ticker": "W7L.L", "type": rns.COMMERCIAL,
                                                  "evidence": 'new supply agreement, "600 stores"'}),
        "options_ledger.csv": (opt.LEDGER_FIELDS, {"date": "2026-12-07", "ticker": "ELF", "type": "OPTIONS_SWEEP"}),
        "material_8k_ledger.csv": (store.MATERIAL_FIELDS, {"date": "2026-12-07", "ticker": "CROX", "type": "MATERIAL_8K",
                                                           "catalyst": "distribution agreement",
                                                           "accepted_utc": "2026-12-07T16:05:12+00:00"}),
        "confluence_ledger.csv": (confluence.LEDGER_FIELDS, {"date": "2026-12-07", "ticker": "ELF", "label": "2/3"}),
        "widenet_ledger.csv": (wide_net.LEDGER_FIELDS, {"date": "2026-12-07", "ticker": "KTOS", "type": "WIDENET_FILING",
                                                        "signal_detail": '$310.0M award = 27% of revenue, "Air Force"'}),
    }
    files = {name: csvlog.render(f + csvlog.SCORE_COLS, [r]) for name, (f, r) in rows.items()}
    expr = """C.load('data/', async url => {
      const name = url.replace(/^data\\//, '').replace(/\\?.*$/, '');
      if (!(name in D)) return { ok: false };
      const body = D[name];
      return { ok: true, text: async () => body, json: async () => body };
    }).then(x => x.scanners.map(s => [s.key, s.rows.map(r => [r.ticker, r.type || r.label || ''])]))"""
    got = dict((k, v) for k, v in _js(expr, files))
    assert got["MATERIAL_8K"] == [["CROX", "MATERIAL_8K"]] and got["UK_RNS"] == [["W7L.L", rns.COMMERCIAL]]
    assert all(got[k] for k in got), got                              # every ledger parsed to one row
    for name, (f, r) in rows.items():                                  # headers round-trip exactly
        assert _js("C.parseCSV(D)", files[name]) == csvlog.parse(files[name])[1]


# ---------------------------------------------------------------- heartbeat + daily digest

HB_NOW = datetime(2026, 12, 7, 22, 45, tzinfo=timezone.utc)


def _seed_heartbeat(d: Path) -> None:
    """One evening of engine runs in a temp data dir, recorded the way the CLI records them."""
    run = lambda h, m=0: datetime(2026, 12, 7, h, m, tzinfo=timezone.utc).isoformat(timespec="minutes")
    lag = {"ticker": "GIII", "outcome": "REJECTED_LAG: 9 mainstream finance stories in 30d",
           "layer_b": {"hits": ["news", "news_quiet_wall_street"], "min_sources": 2}}
    weak = {"ticker": "COCO", "outcome": "SEARCH WEAK (1/3 free sources (autocomplete); needs 2)",
            "layer_b": {"hits": ["autocomplete"], "min_sources": 2}}
    heartbeat.record("COMMERCE", heartbeat.entry(run(18, 6), 260, [], 0, heartbeat.commerce_near([lag, weak]),
                                                 warn=2), data_dir=d)
    one = {"ticker": "CROX", "type": INSIDER_CLUSTER, "status": NO_SIGNAL, "insider_count": 1, "total_usd": 180000.0}
    heartbeat.record("INSIDER", heartbeat.entry(run(21, 35), 260, [], 48, heartbeat.insider_near([one])), data_dir=d)
    elf = {"ticker": "ELF", "type": PEAD_BREAKOUT, "status": NO_SIGNAL,
           "gates": {"eps": {"status": "PASS"}, "reaction": {"status": "PASS"}, "volume": {"status": "PASS"},
                     "high": {"status": "FAIL"}}}
    heartbeat.record("PEAD", heartbeat.entry(run(21, 35), 260, [], 10, heartbeat.pead_near([elf]), error=1),
                     data_dir=d)
    heartbeat.record("SCORECARD", heartbeat.entry(run(22, 45), 1, 0), data_dir=d)
    store.append_ledger([{"date": "2026-12-06", "run_utc": "2026-12-06T18:25+00:00", "ticker": "AOUT",
                          "type": PEAD_BREAKOUT, "close": 19.25, "alerted": True}], store.ledger_path(store.PEAD, d))
    store.append_ledger([{"date": "2026-12-07", "run_utc": run(21, 35), "ticker": "DECK", "type": INSIDER_CLUSTER,
                          "alerted": True}], store.ledger_path(store.INSIDER, d))


def test_heartbeat_records_each_engine_and_its_near_misses(tmp_path):
    _seed_heartbeat(tmp_path)
    hb = heartbeat.load(tmp_path)
    assert set(hb["engines"]) == {"COMMERCE", "INSIDER", "PEAD", "SCORECARD"}
    c = hb["engines"]["COMMERCE"]
    assert (c["tickers"], c["hits"], c["warn"], c["error"]) == (260, 0, 2, 0)
    assert [m["ticker"] for m in c["near_misses"]] == ["GIII", "COCO"]
    assert [m["score"] for m in c["near_misses"]] == [0.9, 0.3]
    d = insider.DEFAULTS
    want = round(0.95 * max(180000 / d["min_total_usd"] * 0.5, 180000 / d["min_single_usd"]), 2)
    assert hb["engines"]["INSIDER"]["near_misses"][0]["score"] == want
    assert hb["engines"]["PEAD"]["near_misses"][0]["detail"] == "3/4 PEAD gates pass; failed high"
    # a dry run never writes the heartbeat
    heartbeat.record("UK_RNS", heartbeat.entry("2026-12-07T07:05+00:00", 48, 0), dry_run=True, data_dir=tmp_path)
    assert "UK_RNS" not in heartbeat.load(tmp_path)["engines"]


def test_heartbeat_counts_warnings_and_errors_per_engine():
    import logging
    c = heartbeat.Counter()
    for name, lvl in (("scanner.catalysts.pead", logging.WARNING), ("scanner.catalysts.pead", logging.ERROR),
                      ("scanner.sources.news", logging.WARNING), ("yfinance", logging.ERROR),
                      ("scanner.catalysts.insider", logging.INFO)):
        c.handle(logging.LogRecord(name, lvl, __file__, 1, "x", None, None))
    assert c.for_engine("PEAD", primary=False) == {"warn": 1, "error": 1}
    assert c.for_engine("INSIDER", primary=True) == {"warn": 1, "error": 0}     # takes the shared news warning
    assert c.for_engine("INSIDER", primary=False) == {"warn": 0, "error": 0}    # INFO and yfinance never count


def test_daily_digest_dry_run_prints_and_sends_nothing(tmp_path, capsys):
    _seed_heartbeat(tmp_path)
    out = heartbeat.send_digest(dry_run=True, now=HB_NOW, data_dir=tmp_path, send=tfw.never)
    assert out["sent"] == 0 and out["dry_run"] is True
    assert out["title"] == "Scanner daily 2026-12-07: 4/9 engines ran, 1 new alert"
    lines = out["body"].splitlines()
    assert lines[0] == "Engines today: COMMERCE, INSIDER, PEAD, SCORECARD | health 2 warn / 1 error"
    assert lines[1] == "Not run today: UK_RNS, OPTIONS_SWEEP, MATERIAL_8K, WIDENET, CONFLUENCE"
    assert lines[2] == "New alerts today: 1 (INSIDER 1)"
    assert lines[3].startswith("Top near-miss: GIII (COMMERCE, 90% of trigger): demand confirmed")
    assert lines[4] == ("Open ledger positions (2): DECK INSIDER 2026-12-07 awaiting first close; "
                        "AOUT PEAD 2026-12-06 awaiting first close")
    assert "[dry-run] would push daily digest: Scanner daily 2026-12-07" in capsys.readouterr().out
    assert sorted(f.name for f in tmp_path.iterdir()) == ["heartbeat.json", "insider_ledger.csv", "pead_ledger.csv"]


def test_daily_digest_goes_out_once_even_on_a_quiet_day(tmp_path):
    sent = []
    out = heartbeat.send_digest(now=HB_NOW, data_dir=tmp_path, send=lambda t, b: sent.append((t, b)) or 1)
    assert out["sent"] == 1 and len(sent) == 1
    assert sent[0][0] == "Scanner daily 2026-12-07: 0/9 engines ran, 0 new alerts"
    assert "Top near-miss: none recorded" in sent[0][1] and "Open ledger positions (0): none" in sent[0][1]


def test_ntfy_topic_never_reaches_the_logs(monkeypatch, caplog):
    topic = "scanner-test-topic-9f3k2"
    monkeypatch.setenv("NTFY_TOPIC", topic)
    monkeypatch.delenv("NTFY_SERVER", raising=False)
    monkeypatch.delenv("WEBHOOK_URL", raising=False)

    class Refused:
        def post(self, url, **kw):
            raise RuntimeError(f"403 Client Error: Forbidden for url: {url}")
    monkeypatch.setattr(notify.http, "session", lambda: Refused())
    assert notify._send("t", "b") == 0
    assert "ntfy failed" in caplog.text and "<redacted>" in caplog.text
    assert topic not in caplog.text


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_heartbeat_rows_and_near_misses(tmp_path):
    _seed_heartbeat(tmp_path)
    hb = json.loads(heartbeat.path(tmp_path).read_text(encoding="utf-8"))
    scanners = [{"key": "PEAD", "rows": [{"ticker": "AOUT", "price_0d": "19.0"}]},
                {"key": "INSIDER", "rows": [{"ticker": "DECK", "price_0d": ""}]}]
    got = _js("({rows: C.heartbeatRows(D.hb, D.sc), near: C.nearMisses(D.hb, 10), none: C.heartbeatRows(null, [])})",
              {"hb": hb, "sc": scanners})
    assert [r["engine"] for r in got["rows"]] == heartbeat.ENGINES                  # same 9 engines, same order
    rows = {r["engine"]: r for r in got["rows"]}
    assert (rows["COMMERCE"]["status"], rows["COMMERCE"]["tickers"], rows["COMMERCE"]["warn"]) == ("WARN", 260, 2)
    assert (rows["PEAD"]["status"], rows["PEAD"]["total_signals"]) == ("ERROR", 1)
    assert (rows["INSIDER"]["status"], rows["INSIDER"]["error"], rows["INSIDER"]["total_signals"]) == ("OK", 0, 1)
    assert (rows["SCORECARD"]["status"], rows["SCORECARD"]["total_signals"]) == ("OK", 1)   # rows with an entry
    assert rows["UK_RNS"]["status"] == "NO_RUN" and rows["UK_RNS"]["run_utc"] is None
    scores = [m["score"] for m in got["near"]]
    assert got["near"][0]["ticker"] == "GIII" and scores == sorted(scores, reverse=True) and len(scores) == 4
    assert all(r["status"] == "NO_RUN" for r in got["none"])                         # no heartbeat file yet


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_page_script_parses():
    """index.html's inline script (heartbeat section included) is valid JavaScript."""
    import re
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    code = max(re.findall(r"<script>(.*?)</script>", html, re.S), key=len)
    assert "heartbeatHTML" in code and "nearMisses" in code
    r = subprocess.run([NODE, "-e", "new Function(require('fs').readFileSync(0, 'utf8'))"], input=code,
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------- Task E: limiter, 13D/13G, RVOL, instant alerts

def _windows_ok(starts: list[float], limit: int = 8) -> int:
    """The most calls inside any closed 1-second window starting at a call."""
    starts = sorted(starts)
    return max((sum(1 for t in starts if s <= t <= s + 1.0) for s in starts), default=0)


def test_sec_token_bucket_caps_any_one_second_window_at_8_across_threads():
    import threading
    from scanner import limits
    from scanner.commerce import sec_revenue
    assert isinstance(sec_revenue.LIMITER, limits.TokenBucket) and sec_revenue.LIMITER.rate <= 8
    frozen = limits.TokenBucket(limits.SEC_RATE, clock=lambda: 100.0)   # 12 threads x 10 calls at one instant
    starts, lock = [], threading.Lock()

    def worker():
        for _ in range(10):
            s = frozen.reserve()
            with lock:
                starts.append(s)

    ts = [threading.Thread(target=worker) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(starts) == 120 and len(set(starts)) == 120          # every caller got its own slot
    assert _windows_ok(starts) == 8                                # never 9 in any closed 1 s window
    assert max(starts) - min(starts) == pytest.approx(119 / limits.SEC_RATE)


def test_sec_token_bucket_real_threads_and_every_sec_call_goes_through_it(monkeypatch):
    import threading
    import time as _t
    from scanner import http, limits
    from scanner.commerce import sec_revenue
    bucket = limits.TokenBucket(limits.SEC_RATE)
    starts, lock = [], threading.Lock()
    real = bucket.reserve

    def spy():
        s = real()
        with lock:
            starts.append(s)
        return s

    bucket.reserve = spy
    t0 = _t.monotonic()
    ts = [threading.Thread(target=lambda: [bucket.wait() for _ in range(3)]) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(starts) == 24 and _windows_ok(starts) <= 8
    assert _t.monotonic() - t0 >= 23 / limits.SEC_RATE - 0.05       # 24 calls really took >= ~3.1 s
    # insider._sec_get (used by fast_watch, wide_net and filing_poller) waits at the shared limiter
    before = sec_revenue.LIMITER.calls
    monkeypatch.setattr(http, "get", lambda url, **kw: type("R", (), {"text": "", "url": url})())
    insider._sec_get("https://www.sec.gov/x")
    assert sec_revenue.LIMITER.calls == before + 1


ACTIVIST_13D = """<edgarSubmission><headerData><submissionType>SCHEDULE 13D</submissionType></headerData><formData>
<coverPageHeader><dateOfEvent>12/01/2026</dateOfEvent><issuerInfo><issuerCIK>0000012345</issuerCIK>
<issuerName>Acme Brands, Inc.</issuerName></issuerInfo></coverPageHeader>
<reportingPersons><reportingPersonInfo><reportingPersonName>Lever Capital LP</reportingPersonName>
<percentOfClass>6.2</percentOfClass><aggregateAmountOwned>3100000.00</aggregateAmountOwned></reportingPersonInfo>
<reportingPersonInfo><reportingPersonName>Lever GP LLC</reportingPersonName><percentOfClass>0</percentOfClass>
</reportingPersonInfo></reportingPersons>
<items1To7><item4><transactionPurpose>The Reporting Persons acquired the Shares because they believe the Shares are
undervalued. The Reporting Persons intend to engage with the Board regarding a review of strategic alternatives
in order to unlock shareholder value, and may seek board representation.</transactionPurpose></item4></items1To7>
</formData></edgarSubmission>"""
PASSIVE_13D = ACTIVIST_13D.replace(
    ACTIVIST_13D[ACTIVIST_13D.index("<transactionPurpose>"):ACTIVIST_13D.index("</transactionPurpose>")],
    "<transactionPurpose>The Reporting Persons acquired the Shares for investment purposes. Except as set forth "
    "herein, the Reporting Persons have no present plans or proposals that relate to a sale of the company or "
    "changes to the board of directors.")


def _13g(form: str, pct: str, prev: str = "") -> str:
    return (f"<edgarSubmission><headerData><submissionType>{form}</submissionType>"
            + (f"<previousAccessionNumber>{prev}</previousAccessionNumber>" if prev else "")
            + "</headerData><formData><coverPageHeader><amendmentNo>2</amendmentNo><issuerInfo><issuerCik>0000012345"
              "</issuerCik><issuerName>Acme Brands, Inc.</issuerName></issuerInfo></coverPageHeader>"
              "<coverPageHeaderReportingPersonDetails><reportingPersonName>Big Holder LLC</reportingPersonName>"
              f"<reportingPersonBeneficiallyOwnedAggregateNumberOfShares>1000</reportingPersonBeneficiallyOwnedAggregateNumberOfShares>"
              f"<classPercent>{pct}</classPercent></coverPageHeaderReportingPersonDetails></formData></edgarSubmission>")


def test_13d_13g_parser_activist_purpose_and_stake_raise():
    from scanner import filing_poller as fp
    d = fp.parse_ownership(ACTIVIST_13D)
    assert (d["form"], d["issuer_cik"], d["issuer"], d["percent"]) == ("SCHEDULE 13D", 12345, "Acme Brands, Inc.", 6.2)
    assert d["filers"] == ["Lever Capital LP", "Lever GP LLC"]
    v = fp.classify_13d(d)
    assert v["status"] == HIT and "undervalued" in v["evidence"]
    p = fp.classify_13d(fp.parse_ownership(PASSIVE_13D))       # "investment purposes" + negated plans
    assert p["status"] == NO_SIGNAL and "investment purposes" in p["reason"]
    assert fp.classify_13d({**d, "form": "SCHEDULE 13D/A"})["status"] == NO_SIGNAL   # amendments are not new 13Ds
    # 13G/A: >= +50% relative raise over the filing it amends, to >= 7.5% (the accession's leading zeros restored)
    g = fp.parse_ownership(_13g("SCHEDULE 13G/A", "10.0", "1376474-24-000692"))
    assert g["previous_accession"] == "0001376474-24-000692" and g["percent"] == 10.0
    prev = fp.parse_ownership(_13g("SCHEDULE 13G", "6.0"))
    hit = fp.classify_13g(g, prev)
    assert hit["status"] == HIT and hit["raise_pct"] == 66.7 and "6% -> 10%" in hit["evidence"]
    assert fp.classify_13g(fp.parse_ownership(_13g("SCHEDULE 13G/A", "7.0", "1-24-1")), prev)["status"] == NO_SIGNAL
    assert fp.classify_13g(prev, None)["status"] == NO_SIGNAL                         # an initial 13G
    assert fp.classify_13g(g, None)["status"] == DATA_MISSING                         # previous stake unreadable
    # pre-XML filings: Item 4 and the percent of class from the submission text
    t = fp.parse_ownership_text("CONFORMED SUBMISSION TYPE: SC 13D\n<p>Percent of class represented by amount in "
                                "row (11) 8.1%</p> Item 4. Purpose of Transaction. We intend to nominate directors "
                                "and pursue a proxy contest. Item 5. Interest")
    assert t["form"] == "SC 13D" and t["percent"] == 8.1 and fp.classify_13d(t)["status"] == HIT


class _R:
    def __init__(self, text="", data=None):
        self.text, self._data = text, data

    def json(self):
        return self._data


def _sec_fake(docs: dict, calls: list):
    def get(url):
        calls.append(url)
        for k, v in docs.items():
            if k in url:
                return v
        raise RuntimeError(f"unexpected url {url}")
    return get


LIQUID = {"close": 24.0, "ret30": 3.0, "adv": 9_000_000.0}
LINK = "https://www.sec.gov/Archives/edgar/data/12345/000110465926000001/0001104659-26-000001-index.htm"
E13D = {"form": "SCHEDULE 13D", "name": "Acme Brands, Inc.", "cik": 12345, "role": "Subject",
        "accession": "0001104659-26-000001", "link": LINK, "updated": "2026-12-07T15:02:11-05:00"}


def test_edgar_atom_titles_with_a_spaced_form_parse():
    """getcurrent titles read 'SCHEDULE 13D - <name> (<cik>) (Subject)': the form has a space."""
    atom = ('<feed xmlns="http://www.w3.org/2005/Atom">'
            + "".join(f'<entry><title>{t}</title><link href="{LINK}"/><summary>&lt;b&gt;Filed:&lt;/b&gt; 2026-12-07 '
                      f'AccNo: x</summary><updated>2026-12-07T11:56:12-05:00</updated>'
                      f'<id>urn:tag:sec.gov,2008:accession-number=0001104659-26-00000{i}</id></entry>'
                      for i, t in enumerate(["SCHEDULE 13D - SITEGROUND CAPITAL LTD (0002164892) (Filed by)",
                                             "SCHEDULE 13D - LanzaTech Global, Inc. (0001843724) (Subject)",
                                             "SCHEDULE 13G/A - NCR Voyix Corp (0000070866) (Subject)",
                                             "8-K - Acme - Holdings Inc (0000012345) (Filer)"]))
            + "</feed>")
    es = fw.parse_atom(atom)
    assert [(e["form"], e["cik"], e["role"]) for e in es] == [
        ("SCHEDULE 13D", 2164892, "Filed by"), ("SCHEDULE 13D", 1843724, "Subject"),
        ("SCHEDULE 13G/A", 70866, "Subject"), ("8-K", 12345, "Filer")]
    assert es[3]["name"] == "Acme - Holdings Inc" and es[1]["filed"] == "2026-12-07"


def test_13d_liquidity_gate_runs_before_any_document_request():
    from scanner import filing_poller as fp
    calls = []
    get = _sec_fake({"index.json": _R(data={"directory": {"item": [{"name": "primary_doc.xml"}]}}),
                     "primary_doc.xml": _R(ACTIVIST_13D)}, calls)
    r = fp.evaluate("13D", E13D, "ACME", get, lambda t: LIQUID, cap_fn=lambda t: 2e9)
    assert r["status"] == HIT and r["type"] == timing.WIDENET_13D and "Lever Capital LP" in r["reason"]
    assert [c.rsplit("/", 1)[-1] for c in calls] == ["index.json", "primary_doc.xml"]
    for liq, why in (({**LIQUID, "close": 1.5}, "price $1.50 < $2.00"),
                     ({**LIQUID, "adv": 900_000.0}, "< $2,000,000"),
                     ({**LIQUID, "ret30": 22.0}, "already ran +22.0% in 30d")):
        calls.clear()
        r = fp.evaluate("13D", E13D, "ACME", get, lambda t, l=liq: l)
        assert r["status"] == NO_SIGNAL and why in r["reason"] and calls == []       # no SEC request spent


def _rows(n_prior: int = 60, prior_vol: float = 1_000_000, today_vol: float = 3_200_000, last: float = 10.5,
          prev: float = 10.0, high: Optional[float] = None, low: Optional[float] = None):
    """(date, close, volume, high, low) bars: flat at `prev`, today closing at `last` (by default at its high)."""
    start = date(2026, 9, 11)
    rows = [(start + timedelta(days=i), prev, prior_vol, prev, prev) for i in range(n_prior)]
    return rows + [(start + timedelta(days=n_prior), last, today_vol, last if high is None else high,
                    round(min(last, prev) * 0.98, 4) if low is None else low)]


def test_rvol_detector_needs_4pct_on_3x_volume_and_quiet_news():
    from scanner import rvol
    s = rvol.rvol_stats(_rows())
    assert s["rvol"] == 3.2 and s["pct_1d"] == 5.0 and s["adv"] == 10_000_000 and s["ret30_prior"] == 0.0
    hit = rvol.rvol_signal("ACME", s, news_48h=1)
    assert hit["status"] == HIT and hit["type"] == timing.WIDENET_RVOL and "3.2x 20-day volume" in hit["reason"]
    assert rvol.rvol_signal("ACME", rvol.rvol_stats(_rows(today_vol=2_900_000)), 0)["status"] == NO_SIGNAL   # 2.9x
    assert rvol.rvol_signal("ACME", rvol.rvol_stats(_rows(today_vol=3_000_000)), 0)["status"] == HIT         # 3.0x exactly
    assert rvol.rvol_signal("ACME", rvol.rvol_stats(_rows(last=10.3)), 0)["status"] == NO_SIGNAL            # +3%
    noisy = rvol.rvol_signal("ACME", s, news_48h=5)
    assert noisy["status"] == NO_SIGNAL and "has a story" in noisy["reason"]
    assert rvol.rvol_signal("ACME", s, None)["status"] == DATA_MISSING
    cheap = rvol.rvol_stats(_rows(last=1.6, prev=1.5, prior_vol=5_000_000, today_vol=20_000_000))
    assert "price $1.60 < $3.00" in rvol.rvol_signal("PENNY", cheap, 0)["reason"]
    uk = rvol.rvol_stats(_rows(last=46.0, prev=44.0, prior_vol=9_000_000, today_vol=30_000_000), "UK")
    assert "price 46.00p < 75p" in rvol.rvol_signal("TINY.L", uk, 0, "UK")["reason"]
    # the module: screener -> volume prefilter -> exact 20-day RVOL -> news only for full passes
    asked = []
    out, errs = rvol.module({}, datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc), {"rvol_regions": ["US"]},
                            screen_fn=lambda r: [{"ticker": "ACME", "volume": 3.2e6, "avg3m": 1e6, "region": "US"},
                                                 {"ticker": "SLOW", "volume": 1.1e6, "avg3m": 1e6, "region": "US"}],
                            daily_fn=lambda t: _rows(), news_fn=lambda t, now: asked.append(t) or 0)
    assert errs == [] and [(r["ticker"], r["status"]) for r in out] == [("ACME", HIT)] and asked == ["ACME"]
    assert rvol.open_regions(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)) == ["US", "UK"]
    assert rvol.open_regions(datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)) == []      # Sunday


# ---------------------------------------------------------------- Task I: Wide-Net noise filters + ntfy env audit

def test_widenet_catalyst_fires_only_on_bullish_jumps_inside_20_to_85pct():
    c = wide_net.DEFAULTS
    assert (c["min_prob_shift"], c["prob_band"]) == (0.15, [0.20, 0.85])
    tsla = {"question": "Tesla and SpaceX merger officially announced by December 31?", "oneDayPriceChange": -0.48,
            "volume24hr": 5e5, "lastTradePrice": 0.30, "slug": "tsla-spacex"}       # 7 Dec live hit: -48 pts, still 30%
    poly = [tsla,
            {"question": "up 16 to 19%", "oneDayPriceChange": 0.16, "volume24hr": 5e5, "lastTradePrice": 0.19},
            {"question": "up 20 to 90%", "oneDayPriceChange": 0.20, "volume24hr": 5e5, "lastTradePrice": 0.90},
            {"question": "up 15 to 20%", "oneDayPriceChange": 0.15, "volume24hr": 5e5, "lastTradePrice": 0.20},
            {"question": "up 15 to 85%", "oneDayPriceChange": 0.15, "volume24hr": 5e5, "lastTradePrice": 0.85},
            {"question": "up 14 to 50%", "oneDayPriceChange": 0.14, "volume24hr": 5e5, "lastTradePrice": 0.50}]
    assert [m["question"] for m in wide_net.prob_shift_polymarket(poly, c)] == ["up 15 to 20%", "up 15 to 85%"]
    km = lambda last, prev: {"title": f"{prev}->{last}", "last_price_dollars": str(last), "previous_price_dollars": str(prev),
                             "volume_24h_fp": "500"}
    kal = [{"category": "Companies", "title": "Tesla", "series_ticker": "KXTSLA",
            "markets": [km(0.30, 0.78), km(0.50, 0.35), km(0.92, 0.60), km(0.49, 0.35)]}]
    assert [m["question"] for m in wide_net.prob_shift_kalshi(kal, c)] == ["0.35->0.5"]  # -48 / >85% / +14 rejected
    assert all(m["shift"] > 0 for m in wide_net.prob_shift_kalshi(kal, c))


def _path(old: float, prev: float, last: float, prior_vol: float = 1_000_000, today_vol: float = 3_500_000,
          high: Optional[float] = None, low: Optional[float] = None):
    """60 calendar-day sessions: `old` up to 30 days before yesterday, then `prev`; today closes at `last`
    (by default at the day's high, the low 2% under the lower of yesterday's and today's close)."""
    start = date(2026, 9, 11)
    rows = [(start + timedelta(days=i), old if i <= 29 else prev, prior_vol, old if i <= 29 else prev,
             old if i <= 29 else prev) for i in range(60)]
    return rows + [(start + timedelta(days=60), last, today_vol, last if high is None else high,
                    round(min(last, prev) * 0.98, 4) if low is None else low)]


def test_widenet_rvol_wants_a_controlled_breakout_not_a_chased_spike():
    from scanner import rvol
    sig = lambda rows, region="US", t="X": rvol.rvol_signal(t, rvol.rvol_stats(rows, region), 0, region)
    good = rvol.rvol_stats(_path(10.0, 10.4, 11.18))                      # +7.5% on 3.5x, +4% over 30 days
    assert (good["pct_1d"], good["rvol"], good["ret30_prior"]) == (7.5, 3.5, 4.0)
    assert rvol.rvol_signal("GOOD", good, 0)["status"] == HIT
    wff = rvol.rvol_stats(_path(10.0, 5.42, 15.539, prior_vol=2_000_000, today_vol=7_000_000))  # 7 Dec live hit
    assert (wff["pct_1d"], wff["ret30_prior"]) == (186.7, -45.8)
    r = rvol.rvol_signal("WFF", wff, 0)
    assert r["status"] == NO_SIGNAL and "already-chased spike (> +18%)" in r["reason"]
    twg = sig(_path(5.0, 5.0, 8.0, prior_vol=2_000_000, today_vol=10_000_000), t="TWG")   # +60% on a flat month
    assert twg["status"] == NO_SIGNAL and "+60.0% today" in twg["reason"]
    bounce = sig(_path(10.0, 5.42, 5.80, prior_vol=2_000_000, today_vol=7_000_000))       # +7% after -45.8%
    assert bounce["status"] == NO_SIGNAL and "fell -45.8% in 30d" in bounce["reason"]
    assert sig(_path(10.0, 10.0, 11.80))["status"] == HIT                                # +18.0% exactly
    assert sig(_path(10.0, 10.0, 11.81))["status"] == NO_SIGNAL                          # +18.1%
    assert sig(_path(10.0, 11.5, 12.5))["status"] == HIT                                 # 30d +15.0%
    assert "already ran +15.5% in 30d" in sig(_path(10.0, 11.55, 12.5))["reason"]
    assert sig(_path(10.0, 8.5, 9.2))["status"] == HIT                                   # 30d -15.0%
    assert "fell -15.5% in 30d" in sig(_path(10.0, 8.45, 9.2))["reason"]
    assert "price $2.90 < $3.00" in sig(_path(2.6, 2.7, 2.90, prior_vol=5_000_000, today_vol=20_000_000))["reason"]
    assert sig(_path(2.9, 3.0, 3.20, prior_vol=2_000_000, today_vol=7_000_000))["status"] == HIT     # $3.20, $6M/day
    thin = sig(_path(10.0, 10.0, 10.75, prior_vol=490_000, today_vol=1_715_000))                    # $4.9M/day
    assert thin["status"] == NO_SIGNAL and "avg daily value $4,900,000 < 5,000,000" in thin["reason"]
    assert "price 70.00p < 75p" in sig(_path(65.0, 66.0, 70.0, 9e6, 3.2e7), "UK")["reason"]
    assert sig(_path(78.0, 80.0, 86.0, 6e6, 2.1e7), "UK")["status"] == HIT                        # 86p, £4.8M/day
    asked = []                                                             # the module: no news request for rejects
    rows = {"GOOD": _path(10.0, 10.4, 11.18), "WFF": _path(10.0, 5.42, 15.539, 2e6, 7e6),
            "TWG": _path(5.0, 5.0, 8.0, 2e6, 1e7)}
    out, errs = rvol.module({}, datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc), {"rvol_regions": ["US"]},
                            screen_fn=lambda r: [{"ticker": t, "volume": 3.5e6, "avg3m": 1e6, "region": "US"} for t in rows],
                            daily_fn=rows.get, news_fn=lambda t, now: asked.append(t) or 0)
    assert errs == [] and sorted((r["ticker"], r["status"]) for r in out) == \
        [("GOOD", HIT), ("TWG", NO_SIGNAL), ("WFF", NO_SIGNAL)] and asked == ["GOOD"]


ALERTING = {"daily-scan.yml", "uk-rns-watch.yml", "options-watch.yml", "catalyst-scan.yml", "fast-catalyst-watch.yml",
            "rns-fast-watch.yml", "scorecard.yml", "widenet.yml", "manual-lookup.yml", "notify-test.yml"}
SILENT = {"backtest.yml", "track-position.yml", "qvm.yml"}   # run the scanner but never push (no notify call on their path)


def test_every_alerting_workflow_gets_ntfy_topic_from_secrets():
    import yaml
    wf = ROOT / ".github" / "workflows"
    runs_scanner = {p.name for p in wf.glob("*.yml") if "python -m scanner" in p.read_text(encoding="utf-8")}
    assert runs_scanner == ALERTING | SILENT, "a workflow runs the scanner: classify it as ALERTING or SILENT"
    clock = (wf / "clock.yml").read_text(encoding="utf-8")
    routed = {p.name for p in wf.glob("*.yml") if p.name != "clock.yml" and p.stem in clock}
    assert routed & ALERTING and routed <= ALERTING | SILENT | {"tests.yml"}
    for name in sorted(ALERTING):
        doc = yaml.safe_load((wf / name).read_text(encoding="utf-8"))
        top = doc.get("env") or {}
        for job_id, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if "python -m scanner" not in (step.get("run") or ""):
                    continue
                env = {**top, **(job.get("env") or {}), **(step.get("env") or {})}
                assert env.get("NTFY_TOPIC") == "${{ secrets.NTFY_TOPIC }}", \
                    f"{name} / {job_id} / {step.get('name')}: NTFY_TOPIC must come from secrets.NTFY_TOPIC"


@pytest.mark.proven_edge
def test_instant_alerts_fire_mid_loop_once_per_key_across_threads_and_polls(tmp_path):
    import threading
    sent, lock = [], threading.Lock()

    def send(title, body):
        with lock:
            sent.append(title)
        return 1

    sp = tmp_path / "widenet_state.json"
    st = store.load(sp)
    al = store.InstantAlerter(st, date(2026, 12, 7), 14, False, send, lambda s: (f"[X] {s['ticker']}", "b"),
                              lambda s, ok: {"ticker": s["ticker"], "alerted": ok}, path=sp)
    sig = {"type": timing.WIDENET_13D, "ticker": "ACME"}
    ts = [threading.Thread(target=al, args=(dict(sig),)) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sent == ["[X] ACME"] and len(al.dupes) == 7 and len(al.rows) == 1
    assert store.load(sp)["alerted"] == {"WIDENET_13D:ACME": "2026-12-07"}     # saved the moment it was pushed
    again = store.InstantAlerter(store.load(sp), date(2026, 12, 8), 14, False, send, lambda s: ("t", "b"), path=sp)
    assert again(dict(sig)) is None and sent == ["[X] ACME"]                   # next poll / next job: no repeat


@pytest.mark.proven_edge
def test_market_poller_pushes_a_13d_mid_loop_once_and_runs_confluence(tmp_path):
    from scanner import filing_poller as fp, wide_net as wn
    sent, conf, calls = [], [], []
    docs = {"type=SCHEDULE+13D": _R("13D"), "type=SCHEDULE+13G": _R("none"), "type=8-K": _R("none"),
            "index.json": _R(data={"directory": {"item": [{"name": "primary_doc.xml"}]}}),
            "primary_doc.xml": _R(ACTIVIST_13D)}
    feed = lambda text: [E13D, {**E13D, "cik": 999, "role": "Filed by"}] if text == "13D" else []
    sp, lp = tmp_path / wn.STATE_FILE, tmp_path / wn.LEDGER_FILE
    p = fp.MarketPoller(store.load(sp), {12345: "ACME"}, set(), date(2026, 12, 7), False,
                        lambda t, b: sent.append((t, b)) or 1, state_path=sp, ledger_path=lp,
                        get=_sec_fake(docs, calls), liq_fn=lambda t: LIQUID, parse_feed=feed, cap_fn=lambda t: 2e9,
                        now_fn=lambda: datetime(2026, 12, 7, 20, 3, tzinfo=timezone.utc),
                        confluence_fn=lambda: conf.append(1), enrich=lambda s: s.update(pre_earnings={}))
    assert p.run() == ["WIDENET_13D:ACME"] and p.run() == []                   # second pass: same filing, no push
    assert [t for t, _ in sent] == ["[PRE-JUMP | WIDENET_13D] ACME"] and conf == [1]
    assert "undervalued" in sent[0][1] and "6.2% of class" in sent[0][1] and "$24.00" in sent[0][1]
    st = store.load(sp)
    assert st["alerted"] == {"WIDENET_13D:ACME": "2026-12-07"} and "13d:0001104659-26-000001" in st["seen"]
    rows = list(csv.DictReader(open(lp, encoding="utf-8")))
    assert [(r["ticker"], r["type"], r["engine"], r["source"]) for r in rows] == [("ACME", "WIDENET_13D", "WIDENET", "edgar_13d")]
    assert sum(1 for c in calls if c.endswith("primary_doc.xml")) == 1         # the filing was read once
    # confluence counts the new types as the one PRE-JUMP WIDENET source
    assert timing.WIDENET_13D in confluence.WIDENET_TYPES and timing.WIDENET_RVOL in confluence.WIDENET_TYPES


TODAY_PAGE = """<table><tbody>
<tr><td>07 Dec 2026 09:31 AM</td><td><a class="regulatory source-RNS">RNS</a></td><td>
<div class="align-items-center d-flex"><div><a href="https://www.investegate.co.uk/company/ACME">Acme plc (ACME)</a></div></div></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/acme--acme/contract-win/9912950">Contract Win</a></td></tr>
<tr><td>07 Dec 2026 09:30 AM</td><td><a class="regulatory source-RNS">RNS</a></td><td>
<div class="align-items-center d-flex"><div><a href="https://www.investegate.co.uk/company/OTHR">Other plc (OTHR)</a></div></div></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/other--othr/results/9912949">Results</a></td></tr>
</tbody></table>"""


@pytest.mark.proven_edge
def test_uk_rns_fast_poller_alerts_mid_loop_once_and_resumes(tmp_path):
    now = datetime(2026, 12, 7, 9, 33, tzinfo=timezone.utc)
    sent, conf, reads = [], [], []

    def get(url):
        if "today-announcements" in url:
            return _R(TODAY_PAGE if url.endswith("page=1") else "")
        reads.append(url)
        return _R("<p>Acme plc is pleased to announce a major contract win with a leading UK retailer, worth "
                  "£12m over three years.</p>")

    kw = dict(now_fn=lambda: now, companies=[{"ticker": "ACME.L"}], get=get, data_dir=tmp_path,
              send=lambda t, b: sent.append(t) or 1, confluence_fn=lambda: conf.append(1),
              squeeze_fn=lambda t: None, clock=lambda: 0.0, sleep=lambda s: None)
    out = rns.fast_watch(max_iterations=2, interval_seconds=180, duration_minutes=10, **kw)
    assert out["iterations"] == 2 and out["alerts"] == ["UK_RNS_COMMERCIAL:ACME.L"] and len(reads) == 1
    assert sent == ["[PRE-JUMP | UK_RNS_COMMERCIAL] ACME.L"] and conf == [1]
    st = store.load(tmp_path / "uk_rns_state.json")
    assert st["fast_last_id"] == {"date": "2026-12-07", "id": 9912950} and "UK_RNS_COMMERCIAL:ACME.L" in st["alerted"]
    assert len(list(csv.DictReader(open(tmp_path / "uk_rns_ledger.csv", encoding="utf-8")))) == 1
    out2 = rns.fast_watch(max_iterations=1, **kw)                               # the 11:45 job resumes: no repeat
    assert out2["announcements"] == 0 and sent == ["[PRE-JUMP | UK_RNS_COMMERCIAL] ACME.L"] and len(reads) == 1
    dry = rns.fast_watch(dry_run=True, **{**kw, "data_dir": tmp_path / "dry"})
    assert dry["alerts"] == ["UK_RNS_COMMERCIAL:ACME.L"] and len(sent) == 1 and not (tmp_path / "dry").exists()


def test_merge_catalyst_state_folds_the_pollers_files(tmp_path):
    base, ours = tmp_path / "base", tmp_path / "ours"
    base.mkdir(), ours.mkdir()
    store.save({"alerted": {"WIDENET_SOCIAL:GME": "2026-12-06"}, "seen": {"8k:a": "2026-12-06"}, "mentions": {"x": 1}},
               base / "widenet_state.json")
    store.save({"alerted": {"WIDENET_13D:ACME": "2026-12-07"}, "seen": {"13d:b": "2026-12-07"}}, ours / "widenet_state.json")
    store.save({"alerted": {"UK_RNS_COMMERCIAL:ACME.L": "2026-12-07"}}, ours / "uk_rns_state.json")
    done = store.merge_dir(ours, base)
    assert sorted(done) == ["uk_rns_state.json", "widenet_state.json"]
    m = store.load(base / "widenet_state.json")
    assert m["alerted"] == {"WIDENET_SOCIAL:GME": "2026-12-06", "WIDENET_13D:ACME": "2026-12-07"}
    assert m["seen"] == {"8k:a": "2026-12-06", "13d:b": "2026-12-07"} and m["mentions"] == {"x": 1}


def test_shared_run_cache_makes_one_request_per_key_across_threads():
    import threading
    import time as _t
    from scanner.cache import TTLCache
    c, n = TTLCache(), []

    def fetch():
        n.append(1)
        _t.sleep(0.05)
        return {"close": 1.0}

    out = []
    ts = [threading.Thread(target=lambda: out.append(c.get_or_set(("liquidity", "ACME"), fetch))) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(n) == 1 and out == [{"close": 1.0}] * 8 and c.misses == 1 and c.hits == 7


# ---------------------------------------------------------------- Task F: Scoreboard Verdict

VERDICT_ROWS = [
    {"ticker": "AAA", "ret_5d_pct": "-0.05"},                         # US: net +5d -0.20 -> loss
    {"ticker": "BBB", "ret_5d_pct": "0.20", "ret_20d_pct": "4.15"},   # US: +5d net +0.05; trade = net +20d +4.00
    {"ticker": "CCC.L", "ret_5d_pct": "0.50", "ret_20d_pct": "-1.40"},  # UK: +5d net -0.10; trade -2.00
    {"ticker": "DDD.L", "ret_5d_pct": "0.80"},                        # UK: net +0.20 -> win
    {"ticker": "EEE", "ret_5d_pct": ""},                              # open: no +5d close yet
]


def test_scoreboard_friction_adjusted_hit_rates_and_expectancy():
    assert scorecard.friction("BBB") == 0.15 and scorecard.friction("CCC.L") == 0.60   # Trading 212: 0% commission
    assert scorecard.net_ret({"ticker": "X", "ret_5d_pct": "0.15"}, 5) == pytest.approx(0.0)   # a 0.15% US gain is flat
    assert scorecard.net_ret({"ticker": "X.L", "ret_5d_pct": "0.59"}, 5) < 0                   # under 0.60% is a UK loss
    assert scorecard.trade_ret(VERDICT_ROWS[1]) == pytest.approx(4.0)                         # +20d wins over +5d
    assert scorecard.trade_ret(VERDICT_ROWS[4]) is None
    v = scorecard.verdict("COMMERCE", VERDICT_ROWS)
    assert (v["engine"], v["alerts"], v["scored"], v["open"], v["scored_20d"], v["wins"]) == ("COMMERCE", 5, 4, 1, 2, 2)
    assert v["hit_5d_pct"] == 50.0 and v["hit_20d_pct"] == 50.0      # raw +5d: 4/4 positive, net of friction 2/4
    assert v["avg_win_pct"] == 2.1 and v["avg_loss_pct"] == -1.1     # (4.00 + 0.20) / 2, (-0.20 - 2.00) / 2
    assert v["expectancy_pct"] == 0.5                                 # (-0.20 + 4.00 - 2.00 + 0.20) / 4
    assert v["expectancy_pct"] == pytest.approx(0.5 * 2.1 + 0.5 * -1.1)  # = hit% x avg win + miss% x avg loss
    assert scorecard.verdict("OPTIONS", [])["engine"] == "OPTIONS_SWEEP"


def test_scoreboard_1000_gbp_per_alert_virtual_pnl():
    v = scorecard.verdict("PEAD", VERDICT_ROWS)
    assert v["pnl_gbp"] == pytest.approx(20.0)                        # £1,000 x (-0.20 + 4.00 - 2.00 + 0.20)%
    one = scorecard.verdict("UK_RNS", [{"ticker": "ACME.L", "ret_5d_pct": "-4.20"}])
    assert one["pnl_gbp"] == pytest.approx(-48.0)                     # £1,000 x (-4.20 - 0.60)% = -£48.00
    assert scorecard.gbp(-50.0) == "-£50.00" and scorecard.gbp(1234.5) == "+£1,234.50"
    assert scorecard.verdict("WIDENET", [])["pnl_gbp"] == 0


def test_scoreboard_verdict_badges():
    vb = scorecard.verdict_badge
    assert vb(4, 9.0) == "TESTING"                       # < 5 scored: never judged, however good
    assert vb(5, 0.51) == "PROVEN EDGE" and vb(40, 3.2) == "PROVEN EDGE"
    assert vb(5, 0.5) == "TESTING" and vb(5, 0.0) == "TESTING"      # positive but not above +0.5%
    assert vb(5, -0.01) == "NO EDGE" and vb(12, -2.4) == "NO EDGE"
    assert vb(0, None) == "TESTING"
    win = [{"ticker": f"W{i}", "ret_5d_pct": "2.30"} for i in range(5)]          # net +2.00 each
    lose = [{"ticker": f"L{i}.L", "ret_5d_pct": "0.50"} for i in range(5)]       # net -0.10 each (UK spread + stamp duty)
    assert scorecard.verdict("INSIDER", win)["verdict"] == "PROVEN EDGE"
    assert scorecard.verdict("INSIDER", win[:4])["verdict"] == "TESTING"
    assert scorecard.verdict("UK_RNS", lose)["verdict"] == "NO EDGE"             # raw +0.50% is a loss after costs
    assert scorecard.verdict("UK_RNS", lose)["hit_5d_pct"] == 0.0


def test_scoreboard_tops_the_summary_and_keeps_the_return_columns():
    vs = [scorecard.verdict("COMMERCE", VERDICT_ROWS), scorecard.verdict("OPTIONS", [])]
    md = scorecard.markdown([scorecard.summarize("COMMERCE", VERDICT_ROWS)], date(2026, 12, 20), vs)
    assert md.index("## Scoreboard Verdict") < md.index("## Forward returns") < md.index("| Scanner | Alerts |")
    assert "| COMMERCE | 5 | 4 / 1 | 50.0% | 50.0% | +2.10% | -1.10% | +0.50% | +£20.00 | **TESTING** |" in md
    assert "| OPTIONS_SWEEP | 0 | 0 / 0 | — | — | — | — | — | +£0.00 | **TESTING** |" in md
    assert "All engines: 2/4 winning trades, simulated P&L +£20.00." in md
    # the forward-return columns the scorecard fills are unchanged
    assert set(scorecard.SCORE_COLS) >= {"price_0d", "ret_1d_pct", "ret_5d_pct", "ret_10d_pct", "ret_20d_pct",
                                         "max_gain_20d_pct"}


def test_scorecard_run_writes_the_verdict_from_the_ledgers(tmp_path):
    days = _sessions(date(2026, 11, 2), 30)
    bars = {"AOUT": [(d, 10.0, 10.0 * 1.02 ** i, 9.9, 10.0 * 1.01 ** i) for i, d in enumerate(days)]}
    store.append_ledger([{"date": "2026-11-02", "run_utc": "2026-11-02T14:00+00:00", "ticker": "AOUT",
                          "type": PEAD_BREAKOUT, "alerted": True}], store.ledger_path(store.PEAD, tmp_path))
    out = scorecard.run(now=datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path,
                        fetch=lambda t, s: bars)
    v = {x["engine"]: x for x in out["verdicts"]}["PEAD"]
    assert v["scored"] == 1 and v["wins"] == 1 and v["verdict"] == "TESTING"
    assert v["pnl_gbp"] == pytest.approx(1000 * ((1.01 ** 20 - 1) * 100 - 0.15) / 100, abs=0.06)
    md = (tmp_path / scorecard.SUMMARY).read_text(encoding="utf-8")
    assert md.startswith("# 30-day paper ledger scorecard") and "## Scoreboard Verdict" in md and "| PEAD | 1 | 1 / 0 |" in md


def test_daily_digest_carries_the_scoreboard_standings(tmp_path):
    store.append_ledger([{"date": "2026-11-20", "run_utc": "2026-11-20T21:35+00:00", "ticker": "DECK",
                          "type": INSIDER_CLUSTER, "alerted": True, "ret_5d_pct": 3.15, "ret_20d_pct": 6.15}],
                        store.ledger_path(store.INSIDER, tmp_path), store.LEDGER_FIELDS + ["ret_5d_pct", "ret_20d_pct"])
    store.append_ledger([{"date": "2026-11-21", "run_utc": "2026-11-21T07:10+00:00", "ticker": "ACME.L",
                          "type": "UK_RNS_COMMERCIAL", "alerted": True, "ret_5d_pct": -1.4}],
                        tmp_path / "uk_rns_ledger.csv", rns.LEDGER_FIELDS + ["ret_5d_pct"])
    out = heartbeat.send_digest(dry_run=True, now=HB_NOW, data_dir=tmp_path)
    lines = out["body"].splitlines()
    assert lines[-2] == "Scoreboard W/scored: COM 0/0 INS 1/1 PEAD 0/0 RNS 0/1 OPT 0/0 8K 0/0 WN 0/0 CONF 0/0"
    assert lines[-1] == "Sim £1,000/alert P&L: +£40.00 total | INS +£60.00 RNS -£20.00"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_scoreboard_matches_the_python_maths():
    sets = {"COMMERCE": VERDICT_ROWS, "OPTIONS": [{"ticker": f"W{i}", "ret_5d_pct": "2.30"} for i in range(5)],
            "UK_RNS": [{"ticker": f"L{i}.L", "ret_5d_pct": "0.50", "ret_20d_pct": "-3.1"} for i in range(6)],
            "WIDENET": []}
    js = _js("Object.fromEntries(Object.entries(D).map(([k, rows]) => [k, C.verdict(k, rows)]))", sets)
    for k, rows in sets.items():
        assert js[k] == scorecard.verdict(k, rows), k
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'panel("01", "Scoreboard Verdict", "Is it right or wrong?' in html and "CAT.verdicts" in html


# ---------------------------------------------------------------- Task G: dashboard redesign

PAGE = ROOT / "index.html"
MANIFEST = ROOT / "assets" / "data-files.json"
AOUT_ROW = {"date": "2026-12-06", "run_utc": "2026-12-06T18:25+00:00", "ticker": "AOUT", "type": PEAD_BREAKOUT,
            "eps_surprise_pct": "54.55", "reaction_gain_pct": "13.45", "volume_multiple": "3.53", "close": "19.25",
            "stop_loss": "18.78", "exit_date": "2027-02-01", "squeeze": "NO_TENSION", "alerted": "True"}


def _page(expr: str, data=None):
    """Run index.html's inline script in Node against a stub DOM (C = catalysts.js, DATA = data), then
    evaluate `expr` in the page's own scope (its top-level consts / lets / functions)."""
    prog = f"""(() => {{
const vm = require('vm'), fs = require('fs');
const C = require({json.dumps(str(JS))});
const DATA = JSON.parse(fs.readFileSync(0, 'utf8'));
const el = () => ({{ innerHTML: '', className: '', href: '', onclick: null }}), els = {{}};
Object.assign(globalThis, {{
  Catalysts: C, C, DATA, window: globalThis,
  location: {{ hostname: 'isaac-make.github.io', pathname: '/scannerspanner/', hash: '' }},
  document: {{ getElementById: id => (els[id] = els[id] || el()), querySelectorAll: () => [], querySelector: () => null,
               addEventListener() {{}}, removeEventListener() {{}}, body: {{ classList: {{ add() {{}}, remove() {{}} }} }} }},
  addEventListener() {{}}, scrollTo() {{}}, fetch: () => new Promise(() => {{}}), ELS: els,
}});
const html = fs.readFileSync({json.dumps(str(PAGE))}, 'utf8');
const code = [...html.matchAll(/<script>([\\s\\S]*?)<\\/script>/g)].map(m => m[1]).sort((a, b) => b.length - a.length)[0];
vm.runInThisContext(code);
Promise.resolve(vm.runInThisContext({json.dumps("(" + expr + ")")})).then(v => process.stdout.write(JSON.stringify(v)));
}})();
"""
    r = subprocess.run([NODE, "-e", prog], input=json.dumps(data), capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _fake_fetch(files: dict) -> str:
    """A fetch() over `files` (name -> body) that records every URL asked for in globalThis.ASKED."""
    return """(globalThis.ASKED = [], async url => {
      const name = url.replace(/^(data|assets)\\//, '').replace(/\\?.*$/, '');
      ASKED.push(name);
      if (!(name in FILES)) return { ok: false, status: 404 };
      const body = FILES[name];
      return { ok: true, text: async () => body, json: async () => (typeof body === 'string' ? JSON.parse(body) : body) };
    })""".replace("FILES", files)


def _hb(engines: dict) -> dict:
    return {"updated": "2026-12-07T21:40+00:00", "engines": engines}


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_asks_only_for_files_the_pages_manifest_lists():
    pead = csvlog.render(store.LEDGER_FIELDS + csvlog.SCORE_COLS, [AOUT_ROW])
    present = {"data-files.json": {"files": ["site.json", "pead_ledger.csv", "pead_state.json", None]},
               "pead_ledger.csv": pead, "pead_state.json": {"last_run": {"tickers": 101, "hits": 1}}}
    expr = f"""(async () => {{
      const f = {_fake_fetch("D.files")};
      const x = await C.load('data/', f, 'assets/data-files.json');
      return {{ asked: ASKED, rows: x.scanners.map(s => s.rows.length), files: x.data_files }};
    }})()"""
    got = _js(expr, {"files": present})
    assert got["asked"][0] == "data-files.json"
    assert sorted(got["asked"][1:]) == ["pead_ledger.csv", "pead_state.json"]   # no request for a file not there: no 404
    assert got["rows"] == [0, 0, 1, 0, 0, 0, 0, 0] and got["files"] == ["pead_ledger.csv", "pead_state.json", "site.json"]
    # the list cannot be trusted -> every file is tried, as before (and a missing one is still just empty)
    for manifest in ("{% comment %}raw Liquid{% endcomment %}{\"files\": [{% for f in x %}]}",   # opened without Jekyll
                     {"files": ["pead_ledger.csv"]},                                            # no site.json: looks wrong
                     None):                                                                     # 404
        files = {"pead_ledger.csv": pead} | ({} if manifest is None else {"data-files.json": manifest})  # tries 8 ledgers, 6 states, heartbeat, marks, open trades, learnings, QVM + backtest, revisions, pairs, sizes, megatrend
        got = _js(expr, {"files": files})
        assert len(got["asked"]) == 1 + 8 + 6 + 10 and got["files"] is None and got["rows"][2] == 1, manifest
    page = PAGE.read_text(encoding="utf-8")
    assert 'Catalysts.load("data/", fetch, "assets/data-files.json")' in page


def test_pages_manifest_template_renders_valid_json():
    """assets/data-files.json is a Jekyll page: front matter, then one Liquid loop over site.static_files.
    Render it the way Jekyll would for a sample site and check the dashboard gets plain JSON."""
    import re
    text = MANIFEST.read_text(encoding="utf-8")
    assert text.startswith("---\n") and "\nlayout: null\n" in text.split("---")[1]
    body = text.split("---", 2)[2]
    body = re.sub(r"{% comment %}.*?{% endcomment %}", "", body, flags=re.S)
    m = re.fullmatch(r'\s*(.*?){% for f in site\.static_files %}{% assign p = f\.path \| split: "/" %}'
                     r'{% if p\.size == 3 and p\[1\] == "data" %}(.*?){% endif %}{% endfor %}(.*?)\s*', body, re.S)
    assert m, body
    head, item, tail = m.groups()
    paths = ["/data/site.json", "/data/pead_ledger.csv", "/data/runs/2026-12-07.json", "/assets/catalysts.js",
             "/data/cache/x.json", "/index.html", "/data/heartbeat.json"]
    names = [p.rsplit("/", 1)[1] for p in paths if len(p.split("/")) == 3 and p.split("/")[1] == "data"]
    out = (head.replace("{{ site.time | date_to_xmlschema }}", "2026-12-07T18:00:00+00:00")
           + "".join(item.replace("{{ f.name }}", n) for n in names) + tail)
    doc = json.loads(out)
    assert doc["files"] == ["site.json", "pead_ledger.csv", "heartbeat.json", None]
    if NODE:
        got = _js("""C.dataFiles('assets/data-files.json', async () => ({ ok: true, json: async () => D }))
                     .then(s => s && [...s].sort())""", doc)
        assert got == ["heartbeat.json", "pead_ledger.csv", "site.json"]


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_signal_feed_rows_newest_first_with_new_hits_flagged():
    sc = [{"key": "PEAD", "date": "date", "rows": [AOUT_ROW]},
          {"key": "OPTIONS", "date": "date", "rows": [{"date": "2026-12-01", "run_utc": "2026-12-01T19:50+00:00", "ticker": "CROX",
                                                     "trigger": "SWEEP", "call_volume": "5200", "volume_oi_ratio": "4.1",
                                                     "spot": "101.5", "ret_5d_pct": "3.0", "ret_20d_pct": ""}]},
          {"key": "UK_RNS", "date": "date", "rows": [{"date": "2026-12-07", "run_utc": "2026-12-07T07:10+00:00", "ticker": "W7L.L",
                                                    "type": "UK_RNS_COMMERCIAL", "headline": "Supply deal", "price_0d": "412.5"}]},
          {"key": "COMMERCE", "date": "entry_date", "rows": [{"entry_date": "2026-11-20", "ticker": "ELF", "layer": "B",
                                                             "phrase": "sold out", "entry_price": "88"}]}]
    got = _js("C.signalFeed(D, '2026-12-07T18:00:00Z')", sc)
    assert [f["ticker"] for f in got] == ["W7L.L", "AOUT", "CROX", "ELF"]
    w, a, c, e = got
    assert (w["tag"], w["uk"], w["entry"], w["is_new"], w["summary"]) == ("UK_RNS", True, 412.5, True, "UK_RNS_COMMERCIAL · Supply deal")
    assert (a["tag"], a["entry"], a["stop"], a["is_new"], a["ret_pct"]) == ("PEAD", 19.25, 18.78, True, None)
    assert a["summary"] == "EPS surprise +54.5% · reaction +13.4% · 3.53× volume" and a["alerted"] is True
    assert a["alert_utc"] == "2026-12-06T18:25+00:00"
    assert (c["tag"], c["entry"], c["ret_pct"], c["ret_horizon"], c["is_new"]) == ("OPTIONS_SWEEP", 101.5, 3.0, 5, False)
    assert c["net_pct"] == pytest.approx(2.85) and c["summary"] == "SWEEP · 5,200 calls · vol/OI 4.1"   # 3.00 - 0.15
    assert (e["alert_utc"], e["summary"], e["entry"]) == ("2026-11-20T00:00:00+00:00", "B · sold out", 88)
    assert _js("C.signalFeed(D, '2026-12-10T18:00:00Z').map(f => f.is_new)", sc) == [False] * 4   # 72 h later: nothing new


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_health_pill_and_heartbeat_drawer_open_only_on_warn_or_error():
    ok = {"run_utc": "2026-12-07T21:35+00:00", "tickers": 260, "hits": 0, "warn": 0, "error": 0}
    for engines, pill, opened in (({}, "0/9 Engines Healthy", False),
                                  ({"PEAD": ok, "INSIDER": ok}, "2/9 Engines Healthy", False),
                                  ({"PEAD": ok, "UK_RNS": ok | {"warn": 2}}, "1/9 Engines Healthy", True),
                                  ({"PEAD": ok | {"error": 1}}, "0/9 Engines Healthy", True)):
        got = _page("""(() => { CAT = { scanners: C.SCANNERS.map(s => ({ ...s, rows: [] })), heartbeat: DATA, verdicts: [] };
          headerBar(); return { pill: ELS.pill.innerHTML, cls: ELS.pill.className, hb: heartbeatHTML(),
                                sum: C.healthSummary(C.heartbeatRows(DATA, CAT.scanners)) }; })()""", _hb(engines))
        assert got["pill"] == f"<i></i>{pill}", engines
        assert ('<details class="drawer" open>' in got["hb"]) is opened, engines
        assert got["sum"]["alert"] is opened
    assert got["cls"] == "pill bad"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_renders_five_sections_in_order_with_the_signal_spotlight():
    fresh = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="minutes")   # NEW = within 72 h of now
    pead = csvlog.render(store.LEDGER_FIELDS + csvlog.SCORE_COLS, [AOUT_ROW | {"run_utc": fresh}])
    near = [{"ticker": f"N{i}", "score": round(0.95 - i / 20, 2), "detail": f"gate {i}"} for i in range(7)]
    hb = _hb({"PEAD": {"run_utc": "2026-12-07T21:35+00:00", "tickers": 101, "hits": 1, "warn": 0, "error": 0, "near_misses": near}})
    files = {"data-files.json": {"files": ["site.json", "pead_ledger.csv", "heartbeat.json"]}, "pead_ledger.csv": pead, "heartbeat.json": hb}
    got = _page(f"""(async () => {{
      CAT = await C.load('data/', {_fake_fetch("DATA")}, 'assets/data-files.json');
      D = {{ generated: '2026-12-07T12:33:00+00:00' }};
      location.hash = '';
      render();
      return {{ main: ELS.main.innerHTML, foot: ELS.foot.innerHTML, pill: ELS.pill.innerHTML, upd: ELS.updated.innerHTML }};
    }})()""", files)
    main = got["main"]
    ids = ['id="scoreboard"', 'id="signals-feed"', 'id="quant"', 'id="near-misses"', 'id="heartbeat"']
    assert [main.index(i) for i in ids] == sorted(main.index(i) for i in ids)          # 01 -> 05, in this order
    assert main.count('<section class="panel"') == 5
    assert "<h2>Institutional Quant Suite (QVM Core · Revisions · Pairs · Kelly Sizing)</h2>" in main and "<b>No portfolio yet</b>" in main
    assert "<h2>Scoreboard Verdict</h2>" in main and "Is it right or wrong?" in main and "PROVEN EDGE = expectancy above +0.50%" in main
    assert "<h2>Live signals</h2>" in main and '<div class="spot is-new">' in main and "<b>AOUT</b>" in main
    assert "EPS surprise +54.5% · reaction +13.4% · 3.53× volume" in main and "$19.25" in main and "$18.78" in main
    assert '<button data-feed="PEAD" aria-pressed="false">PEAD 1</button>' in main
    assert main.count('data-l="Closeness"') == 7 and "Show 2 more</summary>" in main      # 5 shown, 2 in the drawer
    assert '<details class="drawer">' in main                                           # all ran engines OK: collapsed
    assert got["pill"] == "<i></i>1/9 Engines Healthy"
    assert got["upd"].startswith("Updated <b>2026-12-07 21:40 UTC</b>")                 # newest of site / heartbeat / runs
    assert '<a href="#rules"' in got["foot"] and '<a href="#today"' in got["foot"]      # deep dives kept, out of the way


def test_page_is_dark_and_responsive_with_no_sidebar():
    page = PAGE.read_text(encoding="utf-8")
    assert "color-scheme: dark;" in page and '<meta name="viewport" content="width=device-width' in page
    assert '<header class="bar">' in page and 'id="pill"' in page and 'id="updated"' in page and "ScannerSpanner</a>" in page
    assert 'class="side"' not in page and 'id="tabs"' not in page
    assert "@media (max-width: 760px)" in page and "table.rt, .rt tbody, .rt tr, .rt td { display: block;" in page
    assert "scoreboardHTML() + feedHTML() + quantPanel() + nearHTML() + heartbeatHTML()" in page


# ---------------------------------------------------------------- Task H: open trades marked to market

def _pead_bars(days):
    return {"AOUT": [(d, 10.0, 10.0 * 1.01 ** i, 9.9, 10.0 * 1.01 ** i) for i, d in enumerate(days)]}


def test_scorecard_marks_open_trades_day_by_day_without_touching_ledger_schemas(tmp_path):
    days = _sessions(date(2026, 11, 2), 30)
    lp = store.ledger_path(store.PEAD, tmp_path)
    store.append_ledger([{"date": "2026-11-02", "run_utc": "2026-11-02T14:00+00:00", "ticker": "AOUT",
                          "type": PEAD_BREAKOUT, "alerted": True}], lp)
    header0 = csvlog.read(lp)[0]
    at = lambda k: datetime.combine(days[k], datetime.min.time(), timezone.utc).replace(hour=23)
    run = lambda k, dry=False: scorecard.run(dry_run=dry, now=at(k), data_dir=tmp_path, fetch=lambda t, s: _pead_bars(days))
    mp = tmp_path / scorecard.MARKS

    out = run(0, dry=True)                                       # dry run: computed, nothing written
    assert out["marks"][0]["sessions"] == 0 and not mp.exists() and out["written"] == []
    run(0)
    doc = json.loads(mp.read_text(encoding="utf-8"))
    assert doc["marks"] == [{"engine": "PEAD", "ticker": "AOUT", "date": "2026-11-02", "alert_utc": "2026-11-02T14:00+00:00",
                             "entry_date": "2026-11-02", "entry_close": 10.0, "last_date": "2026-11-02",
                             "last_close": 10.0, "sessions": 0, "currency": "USD"}]
    for k in (2, 4):                                             # days 2 and 4: no ledger cell for them, the marks file has them
        run(k)
        m = json.loads(mp.read_text(encoding="utf-8"))["marks"][0]
        assert (m["sessions"], m["last_date"], m["last_close"]) == (k, days[k].isoformat(), round(10.0 * 1.01 ** k, 4))
    header, rows = csvlog.read(lp)
    assert header == csvlog.union(header0, scorecard.SCORE_COLS)  # the ledger keeps exactly its columns + the score cells
    assert rows[0]["price_1d"] and rows[0]["ret_5d_pct"] == ""
    run(5)                                                       # +5d in: scored, no longer open
    assert json.loads(mp.read_text(encoding="utf-8")) == {"as_of": None, "marks": []}
    assert csvlog.read(lp)[1][0]["ret_5d_pct"] == "5.1"
    assert scorecard.MARKS not in {f for _, f, _ in scorecard.LEDGERS}


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_open_trade_waits_for_its_entry_close_then_says_when():
    aout = "2026-12-06T18:25+00:00"                              # Sunday evening alert
    got = _js("""({
      closes: [C.sessionCloseUtc('2026-12-07', false), C.sessionCloseUtc('2026-07-07', false),
               C.sessionCloseUtc('2026-12-07', true), C.sessionCloseUtc('2026-07-07', true)].map(x => new Date(x).toISOString()),
      entry: new Date(C.entryCloseUtc(Date.parse(D.aout), false)).toISOString(),
      fri: new Date(C.entryCloseUtc(Date.parse('2026-12-04T21:30:00Z'), false)).toISOString(),
      tonight: C.markToMarket({ ticker: 'AOUT' }, Date.parse(D.aout), null, '2026-12-07T18:40:00Z'),
      sunday: C.markToMarket({ ticker: 'AOUT' }, Date.parse(D.aout), null, '2026-12-06T19:00:00Z').note,
      after: C.markToMarket({ ticker: 'AOUT' }, Date.parse(D.aout), null, '2026-12-07T21:30:00Z').note,
      uk: C.markToMarket({ ticker: 'W7L.L' }, Date.parse('2026-07-07T10:00:00Z'), null, '2026-07-07T12:00:00Z').note,
    })""", {"aout": aout})
    assert got["closes"] == ["2026-12-07T21:00:00.000Z", "2026-07-07T20:00:00.000Z",   # US close, winter / summer time
                             "2026-12-07T16:30:00.000Z", "2026-07-07T15:30:00.000Z"]   # London close, winter / summer time
    assert got["entry"] == "2026-12-07T21:00:00.000Z"                                    # Sunday alert -> Monday's close
    assert got["fri"] == "2026-12-07T21:00:00.000Z"                                      # after Friday's close -> Monday
    assert got["tonight"] == {"status": "waiting", "entry_close_utc": "2026-12-07T21:00:00.000Z",
                              "note": "Enters at tonight's US close (21:00 UTC)"}
    assert got["sunday"] == "Enters at the US close on Mon 7 Dec (21:00 UTC)"
    assert got["after"] == "Entered at the US close (21:00 UTC) · priced by the 22:45 UTC scorecard"
    assert got["uk"] == "Enters at today's London close (15:30 UTC)"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_open_trade_mark_to_market_net_of_friction_and_open_pnl():
    mark = {"engine": "PEAD", "ticker": "AOUT", "date": "2026-12-06", "entry_date": "2026-12-07", "entry_close": 19.25,
            "last_date": "2026-12-09", "last_close": 19.70, "sessions": 2, "currency": "USD"}
    got = _js("""({
      marks: C.markToMarket({ ticker: 'AOUT' }, 0, D.mark, '2026-12-09T23:00:00Z'),
      ledger: C.markToMarket({ ticker: 'AOUT', price_0d: '19.25', price_1d: '19.00', ret_1d_pct: '-1.3' }, 0, null, 'x'),
      ret1: C.markToMarket({ ticker: 'AOUT', price_0d: '20', ret_1d_pct: '1.5' }, 0, null, 'x'),
      day0: C.markToMarket({ ticker: 'AOUT', price_0d: '19.25' }, 0, null, 'x'),
      uk: C.markToMarket({ ticker: 'W7L.L', price_0d: '4.125', price_1d: '4.25' }, 0, null, 'x'),
      scored: C.markToMarket({ ticker: 'AOUT', price_0d: '19.25', ret_5d_pct: '3.1' }, 0, D.mark, 'x'),
    })""", {"mark": mark})
    m = got["marks"]
    assert (m["status"], m["entry"], m["last"], m["change"], m["sessions"], m["last_date"], m["source"]) == \
        ("marked", 19.25, 19.7, 0.45, 2, "2026-12-09", "marks")
    assert (m["ret_pct"], m["net_pct"], m["pnl_gbp"]) == (2.34, 2.19, 21.88)              # +$0.45 (+2.2% / +£21.88)
    assert (got["ledger"]["last"], got["ledger"]["net_pct"], got["ledger"]["source"]) == (19.0, -1.45, "ledger")
    assert (got["ret1"]["last"], got["ret1"]["net_pct"], got["ret1"]["pnl_gbp"]) == (20.3, 1.35, 13.5)
    assert (got["day0"]["sessions"], got["day0"]["net_pct"], got["day0"]["pnl_gbp"]) == (0, -0.15, -1.5)   # entry day: costs only
    assert (got["uk"]["net_pct"], got["uk"]["pnl_gbp"]) == (2.43, 24.3)                    # 3.03% - 0.60% UK spread + stamp duty
    assert got["scored"] is None                                                           # +5d in: the Scoreboard owns it
    sc = [{"key": "PEAD", "date": "date", "rows": [{"date": "2026-12-06", "run_utc": "2026-12-06T18:25+00:00", "ticker": "AOUT", "close": "19.25"},
                                                  {"date": "2026-12-07", "run_utc": "2026-12-07T15:00+00:00", "ticker": "SONO"},
                                                  {"date": "2026-11-20", "ticker": "LWAY", "price_0d": "10", "ret_5d_pct": "4"}]},
          {"key": "UK_RNS", "date": "date", "rows": [{"date": "2026-12-04", "run_utc": "2026-12-04T07:10+00:00", "ticker": "W7L.L",
                                                    "price_0d": "4.125", "price_1d": "4.25"}]}]
    feed = _js("(() => { const f = C.signalFeed(D.sc, '2026-12-09T23:00:00Z', 72, [D.mark]);"
               " return { rows: f.map(x => [x.ticker, x.mtm && x.mtm.status, x.entry, x.entry_ref]), open: C.openPnl(f) }; })()",
               {"sc": sc, "mark": mark})
    assert feed["rows"] == [["SONO", "waiting", None, True], ["AOUT", "marked", 19.25, False],
                            ["W7L.L", "marked", 4.125, False], ["LWAY", None, 10, False]]
    assert feed["open"] == {"pnl_gbp": 46.18, "marked": 2, "waiting": 1}                   # 21.88 + 24.30


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_live_signals_show_entry_wait_then_daily_progress_and_open_pnl_pill():
    pead = csvlog.render(store.LEDGER_FIELDS + csvlog.SCORE_COLS, [AOUT_ROW])
    base = {"data-files.json": {"files": ["site.json", "pead_ledger.csv"]}, "pead_ledger.csv": pead}
    mark = {"engine": "PEAD", "ticker": "AOUT", "date": "2026-12-06", "entry_date": "2026-12-07", "entry_close": 19.25,
            "last_date": "2026-12-09", "last_close": 19.70, "sessions": 2, "currency": "USD"}
    marked = base | {"data-files.json": {"files": ["site.json", "pead_ledger.csv", "scorecard_marks.json"]},
                     "scorecard_marks.json": {"as_of": "2026-12-09", "marks": [mark]}}
    expr = f"""(async () => {{
      NOW = () => DATA.now;
      CAT = await C.load('data/', {_fake_fetch("DATA.files")}, 'assets/data-files.json');
      return {{ feed: feedHTML(), score: scoreboardHTML() }};
    }})()"""
    got = _page(expr, {"files": base, "now": "2026-12-07T18:40:00Z"})
    assert "Enters at tonight&#39;s US close (21:00 UTC)" in got["feed"]                    # spotlight + row
    assert got["feed"].count('<span class="wait">') == 2 and "$19.25 <span class=\"dim\" title=" in got["feed"]
    assert "Open P&amp;L · awaiting entry close" in got["score"] and "0 scored · 1 open" in got["score"]
    got = _page(expr, {"files": marked, "now": "2026-12-09T23:00:00Z"})
    assert '<span class="pos">+$0.45 (+2.2% / +£21.88)</span> <span class="dim">day 2</span>' in got["feed"]
    assert "$19.70 <span class=\"dim\">12-09</span>" in got["feed"]                       # latest close and its session
    assert '<em class="mtm pos"' in got["score"] and "Open P&amp;L +£21.88</em>" in got["score"]


# ---------------------------------------------------------------- Task I: two-tier phone routing + 22:45 digest

def _sig(typ, ticker, **kw):
    return {"type": typ, "ticker": ticker, "status": HIT, **kw}


ROUTED = [_sig("WIDENET_RVOL", "WFF"), _sig("OPTIONS_SWEEP", "ELF"), _sig("MATERIAL_8K", "SONO"),
          _sig("COMMERCE", "GIII"), _sig("WIDENET_CATALYST", "TSLA"), _sig("INSIDER_SINGLE_LARGE", "CROX"),
          _sig("UK_RNS_COMMERCIAL", "W7L.L"), _sig("UK_PDMR_BUY", "SML.L", value_gbp=60_000.0),
          _sig("CONFLUENCE", "DECK"), _sig("INSIDER_CLUSTER", "LWAY"), _sig("PEAD_BREAKOUT", "AOUT"),
          _sig("UK_RNS_UPGRADE", "ACME.L"), _sig("UK_PDMR_BUY", "BIG.L", value_gbp=150_000.0)]
PRIORITY = ["DECK", "LWAY", "AOUT", "ACME.L", "BIG.L"]


def test_only_high_conviction_signals_ping_the_phone_the_rest_log_silently(tmp_path, capsys):
    assert [s["ticker"] for s in ROUTED if notify.route(s, set())[0]] == PRIORITY
    sent = []
    st = {"alerted": {}}
    out = store.alert_new(ROUTED, st, date(2026, 12, 7), 14, False, lambda t, b: sent.append(t) or 1,
                          lambda s: (f"[{s['type']}] {s['ticker']}", "b"),
                          lambda s, ok: {"ticker": s["ticker"], "type": s["type"], "alerted": ok})
    assert [t.split()[-1] for t in sent] == PRIORITY and out["pushes_sent"] == 5
    # every signal is still stamped and logged: the held ones as alerted = False (no phone push)
    assert len(st["alerted"]) == len(ROUTED) and len(out["rows"]) == len(ROUTED)
    assert {r["ticker"] for r in out["rows"] if not r["alerted"]} == {s["ticker"] for s in ROUTED} - set(PRIORITY)
    store.alert_new([_sig("WIDENET_RVOL", "TWG"), _sig("PEAD_BREAKOUT", "ELF")], {"alerted": {}}, date(2026, 12, 7),
                    14, True, tfw.never, lambda s: (f"[{s['type']}] {s['ticker']}", "b"),
                    lambda s, ok: {})
    dry = capsys.readouterr().out
    assert "[dry-run] would hold for the 22:45 UTC digest (WIDENET_RVOL is logged for the 22:45 UTC digest): " \
           "[WIDENET_RVOL] TWG" in dry and "[dry-run] would push: [PEAD_BREAKOUT] ELF" in dry
    # the mid-loop instant alerter (Wide-Net 13D/13G, RNS fast poller, insider / PEAD scan): same routing
    sp = tmp_path / "widenet_state.json"
    al = store.InstantAlerter(store.load(sp), date(2026, 12, 7), 14, False, lambda t, b: sent.append(t) or 1,
                              lambda s: (f"[X] {s['ticker']}", "b"), lambda s, ok: {"ticker": s["ticker"], "alerted": ok}, path=sp)
    sent.clear()
    assert al(_sig("WIDENET_RVOL", "WFF")) is False and al(_sig("INSIDER_CLUSTER", "DECK")) is True
    assert sent == ["[X] DECK"] and al.rows == [{"ticker": "WFF", "alerted": False}, {"ticker": "DECK", "alerted": True}]
    assert set(store.load(sp)["alerted"]) == {"WIDENET_RVOL:WFF", "INSIDER_CLUSTER:DECK"}   # held one stamped too
    # a real engine end to end: the options sweep logs its ledger row and dedupe stamp but sends nothing
    o, osent = tnc.opt_scan(tmp_path)
    rows = list(csv.DictReader(open(tmp_path / "options_ledger.csv", encoding="utf-8")))
    assert osent == [] and o["summary"]["pushes_sent"] == 0
    assert [(r["ticker"], r["type"], r["alerted"]) for r in rows] == [("ELF", "OPTIONS_SWEEP", "False")]
    assert "OPTIONS_SWEEP:ELF" in json.loads((tmp_path / "options_state.json").read_text(encoding="utf-8"))["alerted"]


def test_a_proven_edge_engine_pings_at_once(tmp_path, monkeypatch):
    rows = [{"date": f"2026-11-{d:02d}", "ticker": f"W{d}", "type": "WIDENET_RVOL", "alerted": False, "ret_5d_pct": 2.0}
            for d in range(2, 7)]                                         # 5 scored, net +1.70% each: PROVEN EDGE
    store.append_ledger(rows, tmp_path / "widenet_ledger.csv", wide_net.LEDGER_FIELDS + ["ret_5d_pct"])
    proven = _PROVEN_ENGINES(tmp_path)
    assert proven == {"WIDENET"}
    assert notify.route(_sig("WIDENET_RVOL", "WFF"), proven) == (True, "WIDENET holds PROVEN EDGE")
    assert notify.route(_sig("OPTIONS_SWEEP", "ELF"), proven)[0] is False             # still TESTING
    monkeypatch.setattr(notify, "proven_engines", lambda data_dir=None: proven)
    sent = []
    store.alert_new([_sig("WIDENET_RVOL", "WFF"), _sig("OPTIONS_SWEEP", "ELF")], {"alerted": {}}, date(2026, 12, 7), 14,
                    False, lambda t, b: sent.append(t) or 1, lambda s: (s["ticker"], "b"), lambda s, ok: {})
    assert sent == ["WFF"]
    monkeypatch.setattr(notify, "_send", lambda t, b, urgent=False: sent.append(t) or 1)  # commerce WATCH: held
    monkeypatch.setattr(commerce, "alert_text", lambda r: (f"[PRE-JUMP | COMMERCE] WATCH {r['ticker']}", "b"))
    assert notify.alert_commerce([{"ticker": "GIII"}]) == 0 and sent == ["WFF"]


def _seed_digest_day(d: Path) -> None:
    today = "2026-12-07"
    wn = lambda t, typ, detail, **kw: {"date": today, "run_utc": f"{today}T18:15+00:00", "ticker": t, "type": typ,
                                       "engine": "WIDENET", "signal_detail": detail, "alerted": False, **kw}
    store.append_ledger([wn("WFF", "WIDENET_RVOL", "+7.5% on 3.5x 20-day volume", timing="PRE_EARNINGS_WINDOW (20d to earnings)"),
                         wn("TWG", "WIDENET_RVOL", "+6.1% on 3.2x 20-day volume"),
                         wn("TSLA", "WIDENET_CATALYST", "Polymarket: odds up 18 pts"),
                         wn("XYZ", "WIDENET_SOCIAL", "Reddit authors +400%")], d / "widenet_ledger.csv", wide_net.LEDGER_FIELDS)
    from scanner.catalysts import options_flow
    store.append_ledger([{"date": today, "run_utc": f"{today}T19:45+00:00", "ticker": "ELF", "type": "OPTIONS_SWEEP",
                          "squeeze": "SQUEEZE_TENSION", "reason": "calls 4.0x open interest", "alerted": False}],
                        d / "options_ledger.csv", options_flow.LEDGER_FIELDS)
    store.append_ledger([{"date": today, "run_utc": f"{today}T21:35+00:00", "ticker": "DECK", "type": INSIDER_CLUSTER,
                          "reason": "3 insiders bought $410,000", "alerted": True}], store.ledger_path(store.INSIDER, d))
    store.append_ledger([{"date": today, "run_utc": f"{today}T21:35+00:00", "ticker": "AOUT", "type": PEAD_BREAKOUT,
                          "reason": "EPS +31% beat, +12% on 3.1x volume", "alerted": False}],   # push failed
                        store.ledger_path(store.PEAD, d))
    store.append_ledger([{"date": today, "run_utc": f"{today}T22:03+00:00", "ticker": "USNA", "type": "MATERIAL_8K",
                          "items": "8.01", "move_pct": 10.58, "volume_multiple": 2.56, "catalyst": "strategic collaboration",
                          "squeeze": "NO_TENSION", "alerted": False}], store.ledger_path(store.MATERIAL, d), store.MATERIAL_FIELDS)
    (d / scorecard.MARKS).write_text(json.dumps({"as_of": "2026-12-09", "marks": [
        {"engine": "PEAD", "ticker": "LWAY", "date": "2026-12-04", "entry_date": "2026-12-04", "entry_close": 19.25,
         "last_date": "2026-12-07", "last_close": 19.70, "sessions": 2, "currency": "USD"}]}), encoding="utf-8")


def test_digest_lists_top_5_held_alerts_open_marks_and_the_verdict(tmp_path, capsys):
    _seed_digest_day(tmp_path)
    held = heartbeat.held_today(tmp_path, HB_NOW.date(), scorecard.verdicts(tmp_path))
    assert [(h["ticker"], h["score"]) for h in held] == [("AOUT", 1.0), ("USNA", 0.9), ("ELF", 0.7), ("WFF", 0.65),
                                                          ("TWG", 0.55), ("TSLA", 0.45), ("XYZ", 0.35)]   # DECK pinged already
    out = heartbeat.send_digest(now=HB_NOW, data_dir=tmp_path, send=lambda t, b: 1)
    lines = out["body"].splitlines()
    i = lines.index("Held for the digest today: 7 (top 5 by conviction)")
    assert lines[i + 1:i + 6] == ["  1. AOUT PEAD_BREAKOUT: EPS +31% beat, +12% on 3.1x volume",
                                  "  2. USNA MATERIAL_8K: strategic collaboration (Item 8.01) +10.6% on 2.6x volume",
                                  "  3. ELF OPTIONS_SWEEP: calls 4.0x open interest",       # squeeze tag +0.1
                                  "  4. WFF WIDENET_RVOL: +7.5% on 3.5x 20-day volume",     # pre-earnings +0.1
                                  "  5. TWG WIDENET_RVOL: +6.1% on 3.2x 20-day volume"]
    assert lines[i + 6] == "Open trades MTM (1, +£21.88): LWAY PEAD day 2 +2.2% net +£21.88"
    assert lines[i + 7] == "Scoreboard Verdict: PROVEN EDGE none | TESTING 8 engines | NO EDGE none"
    assert lines[-2].startswith("Scoreboard W/scored: ") and lines[-1].startswith("Sim £1,000/alert P&L: ")
    assert out["title"] == "Scanner daily 2026-12-07: 0/9 engines ran, 8 new alerts" and out["sent"] == 1
    assert "daily digest: sent to 1 channel(s)" in capsys.readouterr().out
    assert len(out["body"].encode("utf-8")) < 4096                                   # one ntfy message
    quiet = heartbeat.send_digest(dry_run=True, now=HB_NOW, data_dir=tmp_path / "none")["body"]
    assert "Held for the digest today: 0" in quiet and "Open trades MTM: none marked yet" in quiet


def test_clock_dispatches_the_scorecard_digest_at_2245_utc_mon_to_fri(monkeypatch):
    for day in range(7, 14):                                              # Mon 7 .. Sun 13 Dec 2026
        for hm in ("22:45", "22:59"):                                     # any ping inside the 15-min slot
            _, runs, _ = tdash._run_clock(monkeypatch, f"2026-12-{day:02d}T{hm}")
            assert [r[2] for r in runs] == (["scorecard.yml"] if day <= 11 else []), (day, hm)
    _, runs, _ = tdash._run_clock(monkeypatch, "2026-12-07T22:50", dispatched_already={"scorecard.yml"})
    assert runs == []                                                     # one digest per evening, never two


# ---------------------------------------------------------------- Task J: Open Trades tracker + Wide-Net precision

def _ot_ledgers(d: Path) -> None:
    store.append_ledger([{"date": "2026-12-07", "run_utc": "2026-12-07T14:00+00:00", "ticker": "AOUT", "type": PEAD_BREAKOUT,
                          "alerted": True}], store.ledger_path(store.PEAD, d))
    store.append_ledger([{"date": "2026-12-08", "run_utc": "2026-12-08T22:00+00:00", "ticker": "DECK", "type": INSIDER_CLUSTER,
                          "alerted": True},                                     # after the US close: enters Wed
                         {"date": "2026-11-20", "run_utc": "2026-11-20T15:00+00:00", "ticker": "GONE",
                          "type": INSIDER_CLUSTER, "alerted": True}],           # never priced, too old: not a trade
                        store.ledger_path(store.INSIDER, d))
    store.append_ledger([{"date": "2026-12-07", "run_utc": "2026-12-07T07:10+00:00", "ticker": "W7L.L",
                          "type": "UK_RNS_COMMERCIAL", "alerted": True}], d / "uk_rns_ledger.csv", rns.LEDGER_FIELDS)


OT_BARS = {"AOUT": [(date(2026, 12, 7), 10.0, 10.1, 9.9, 10.0), (date(2026, 12, 8), 10.2, 10.6, 10.1, 10.5)],
           "W7L.L": [(date(2026, 12, 7), 4.0, 4.0, 4.0, 4.0), (date(2026, 12, 8), 3.95, 3.97, 3.88, 3.9)],
           "DECK": [(date(2026, 12, 8), 150.0, 151.0, 149.0, 150.5)]}


def test_open_trades_json_net_returns_and_1000_values_after_friction(tmp_path):
    _ot_ledgers(tmp_path)
    now = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    out = scorecard.run(now=now, data_dir=tmp_path, fetch=lambda t, s: OT_BARS, open_trades_only=True)
    assert out["written"] == [scorecard.OPEN_TRADES]                       # backfill mode: nothing else touched
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.name != scorecard.OPEN_TRADES} == before
    doc = json.loads((tmp_path / scorecard.OPEN_TRADES).read_text(encoding="utf-8"))
    tr = {t["ticker"]: t for t in doc["trades"]}
    assert [t["ticker"] for t in doc["trades"]] == ["DECK", "AOUT", "W7L.L"]  # newest alert first; GONE dropped
    a = tr["AOUT"]                                                         # US: +5.00% gross - 0.15% spread
    assert (a["status"], a["entry_close"], a["latest_close"], a["sessions"], a["ret_pct"], a["current_ret_pct"],
            a["current_value_gbp"], a["pnl_gbp"]) == ("open", 10.0, 10.5, 1, 5.0, 4.85, 1048.5, 48.5)
    w = tr["W7L.L"]                                                        # London: -2.50% gross - 0.60% spread + stamp duty
    assert (w["currency"], w["friction_pct"], w["current_ret_pct"], w["current_value_gbp"], w["pnl_gbp"]) == \
        ("GBP", 0.6, -3.1, 969.0, -31.0)
    dk = tr["DECK"]                                                        # awaiting its first close: neutral
    assert (dk["status"], dk["entry_close"], dk["current_ret_pct"], dk["current_value_gbp"], dk["pnl_gbp"]) == \
        ("pending", None, 0.0, 1000.0, 0.0)
    assert dk["entry_close_utc"] == "2026-12-09T21:00+00:00" and dk["note"] == "Pending the Wed 9 Dec close"
    assert scorecard.pending_note(datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc),
                                  datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)) == "Pending today's close"
    assert doc["totals"] == {"open": 2, "pending": 1, "stopped": 0, "stake_gbp": 3000.0, "value_gbp": 3017.5, "pnl_gbp": 17.5}
    assert doc["as_of"] == "2026-12-08"
    # +5d in: the trade is scored, it leaves the open book; the nightly run writes the file with the rest
    full = scorecard.run(now=datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path, fetch=lambda t, s: {
        **OT_BARS, "AOUT": OT_BARS["AOUT"] + [(date(2026, 12, d), 10.5, 10.6, 10.4, 10.6) for d in (9, 10, 11, 14)]})
    assert "AOUT" not in {t["ticker"] for t in full["open_trades"]["trades"]} and scorecard.OPEN_TRADES in full["written"]


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_open_trades_table_renders_green_red_values_and_portfolio_total(tmp_path):
    _ot_ledgers(tmp_path)
    doc = scorecard.run(dry_run=True, now=datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path,
                        fetch=lambda t, s: OT_BARS)["open_trades"]
    got = _js("C.openTrades(D.doc, '2026-12-09T15:00:00Z')", {"doc": doc})
    assert [t["note"] for t in got["trades"]] == ["Pending today's close", "day 1", "day 1"]
    assert got["totals"] == {"count": 3, "open": 2, "pending": 1, "stake_gbp": 3000, "value_gbp": 3017.5, "pnl_gbp": 17.5,
                             "ret_pct": 0.58}
    files = {"data-files.json": {"files": ["site.json", "open_trades.json"]}, "open_trades.json": doc}
    expr = f"""(async () => {{
      NOW = () => DATA.now;
      CAT = await C.load('data/', {_fake_fetch("DATA.files")}, 'assets/data-files.json');
      return feedHTML();
    }})()"""
    html = _page(expr, {"files": files, "now": "2026-12-09T15:00:00Z"})
    assert html.index("Open trades") < html.index("No alerts yet")              # top of Section 02
    assert '<b class="pos">+4.85%</b>' in html and '<b class="pos">£1,048.50</b> <span class="pos">(+£48.50)</span>' in html
    assert '<b class="neg">-3.10%</b>' in html and '<b class="neg">£969.00</b> <span class="neg">(-£31.00)</span>' in html
    assert "£3.90 <span" in html and "$10.50 <span" in html                    # London priced in £ by the scorecard
    assert '<span class="wait">Pending today&#39;s close</span>' in html and '<b class="flat">0.00%</b>' in html
    assert "Total open portfolio · 3 trades" in html and '<b class="pos">£3,017.50</b>' in html
    assert "net of 0.15% US / 0.60% UK friction" in html
    empty = _page(expr, {"files": {"data-files.json": {"files": ["site.json"]}}, "now": "2026-12-09T15:00:00Z"})
    assert "No open trades" in empty


def test_13g_needs_a_50pct_jump_to_at_least_7_5pct():
    from scanner import filing_poller as fp
    g = lambda form, pct: fp.parse_ownership(_13g(form, pct, "1-24-1" if "/A" in form else ""))
    prev = g("SCHEDULE 13G", "6.0")
    assert fp.classify_13g(g("SCHEDULE 13G/A", "10.0"), prev)["status"] == HIT          # +66.7% to 10%
    assert fp.classify_13g(g("SCHEDULE 13G/A", "9.0"), prev)["status"] == HIT           # +50% exactly, 9%
    r = fp.classify_13g(g("SCHEDULE 13G/A", "7.4"), prev)                                # +23%: routine rebalance
    assert r["status"] == NO_SIGNAL and "< +50% (a routine rebalance)" in r["reason"]
    small = fp.classify_13g(g("SCHEDULE 13G/A", "7.0"), g("SCHEDULE 13G", "4.0"))         # +75% but only 7%
    assert small["status"] == NO_SIGNAL and "now 7% of the class (< 7.5%)" in small["reason"]
    shares = fp.classify_13g({"form": "SCHEDULE 13G/A", "shares": 2000.0}, {"shares": 1000.0})
    assert shares["status"] == NO_SIGNAL and "percent of class unknown" in shares["reason"]


def test_rvol_needs_a_strong_close_above_the_50_day_average():
    from scanner import rvol
    sig = lambda rows: rvol.rvol_signal("X", rvol.rvol_stats(rows), 0)
    strong = rvol.rvol_stats(_path(10.0, 10.4, 11.18, high=11.28, low=10.38))           # closed at 89% of the range
    assert (strong["close_pos"], strong["sma50"] < 11.18) == (0.889, True)
    hit = rvol.rvol_signal("GOOD", strong, 0)
    assert hit["status"] == HIT and "closed at 89% of the day's range, above the 50-day average" in hit["reason"]
    wick = sig(_path(10.0, 10.4, 11.18, high=12.40, low=10.40))                           # spiked to +19%, faded: 39%
    assert wick["status"] == NO_SIGNAL and "closed at 39% of today's range: a fading wick" in wick["reason"]
    half = sig(_path(10.0, 10.4, 11.18, high=11.60, low=10.80))                           # 47%: bottom half
    assert half["status"] == NO_SIGNAL and "fading wick" in half["reason"]
    edge = rvol.rvol_stats(_path(10.0, 10.4, 11.18, high=11.40, low=10.50))               # 75.6%: top quarter
    assert edge["close_pos"] >= 0.75 and rvol.rvol_signal("E", edge, 0)["status"] == HIT
    # +7% breakout after a slide: 30d only -12% (inside the band) but still below the 50-day average
    down = [(date(2026, 9, 11) + timedelta(days=i), 14.0 if i < 20 else 11.4 if i <= 29 else 10.0, 1e6, 0, 0) for i in range(60)]
    down.append((date(2026, 11, 10), 10.7, 3.5e6, 10.7, 10.3))
    st = rvol.rvol_stats(down)
    assert st["ret30_prior"] == -12.28 and st["sma50"] > 10.7
    below = rvol.rvol_signal("DOWN", st, 0)
    assert below["status"] == NO_SIGNAL and "at or below its 50-day average" in below["reason"]
    short = rvol.rvol_signal("NEW", rvol.rvol_stats(_rows(n_prior=40)), 0)                # 41 sessions: no 50-day SMA
    assert short["status"] == NO_SIGNAL and "no 50-day moving average" in short["reason"]
    nohl = rvol.rvol_stats([r[:3] for r in _path(10.0, 10.4, 11.18)])
    assert rvol.rvol_signal("NOHL", nohl, 0)["status"] == DATA_MISSING                   # no high / low: unconfirmed


def test_widenet_8k_skips_sub_250m_biotech_but_keeps_real_contracts(tmp_path):
    from scanner import filing_poller as fp
    text = ("Item 1.01 Entry into a Material Definitive Agreement. On December 7, 2026 the Company entered into a "
            "multi-year supply agreement with a national retailer to distribute its products in 2,000 stores. ") * 3
    e = {"form": "8-K", "name": "Nuvo Therapeutics Inc.", "cik": 777, "accession": "0000777-26-000001", "link": LINK,
         "items": ["1.01"], "filed": "2026-12-07"}
    ev = lambda e_, cap, body=text: fp.evaluate("8-K", e_, "NUVO", _sec_fake({}, []), lambda t: LIQUID,
                                                text_fn=lambda cik, acc: body, cap_fn=lambda t: cap)
    r = ev(e, 120e6)
    assert r["status"] == NO_SIGNAL and "market cap $120M < $300M (size floor)" in r["reason"]   # Task L floor first
    assert ev(e, None)["status"] == NO_SIGNAL                                            # unknown cap: skipped too
    assert ev(e, 900e6)["status"] == HIT                                                  # a $900M biotech's deal stands
    acme = {**e, "name": "Acme Brands, Inc."}
    assert ev(acme, 400e6)["status"] == HIT                                               # a $400M consumer company's contract
    assert "size floor" in ev(acme, 120e6)["reason"]                                      # Task L: a $120M micro-cap is below it
    trial = text + " Topline data from the Phase 2 clinical trial are expected in 2027."
    assert ev(acme, 120e6, trial)["status"] == NO_SIGNAL                                  # clinical language in the filing
    routine = "Item 5.02 Departure of Directors. The Company announced the retirement of its CFO. " * 4
    assert ev(acme, 5e9, routine)["status"] == NO_SIGNAL                                  # no contract / guidance named


def test_widenet_daily_cap_keeps_the_5_strongest_unique_tickers_per_utc_day(tmp_path):
    from scanner import filing_poller as fp
    now = datetime(2026, 12, 8, 20, 15, tzinfo=timezone.utc)
    lp = tmp_path / wide_net.LEDGER_FILE
    store.append_ledger([{"date": "2026-12-08", "ticker": "OLD", "type": "WIDENET_SOCIAL", "alerted": False},
                         {"date": "2026-12-07", "ticker": "YDAY", "type": "WIDENET_RVOL", "alerted": False}],
                        lp, wide_net.LEDGER_FIELDS)                        # one row already today; yesterday's don't count
    store.save({"alerted": {"WIDENET_RVOL:DUP": "2026-12-05"}}, tmp_path / wide_net.STATE_FILE)
    h = lambda t, typ, src="x", **kw: {"ticker": t, "type": typ, "source": src, "status": HIT, "reason": f"{typ} {t}", **kw}
    hits = [h("SOC", "WIDENET_SOCIAL", closeness=1.0), h("G13", "WIDENET_13G", "edgar_13g"),
            h("RV2", "WIDENET_RVOL", rvol=3.5), h("ACT", "WIDENET_RVOL", rvol=9.0), h("RV1", "WIDENET_RVOL", rvol=6.0),
            h("ACT", "WIDENET_13D", "edgar_13d"), h("GUID", "WIDENET_FILING", "edgar_8k"), h("DUP", "WIDENET_RVOL", rvol=4)]
    assert sorted(wide_net.strength(x) for x in hits)[-3:] == [3.09, 4.0, 5.0]
    out = wide_net.scan(now=now, cfg={**wide_net.DEFAULTS, "min_baseline_days": 3}, data_dir=tmp_path, companies=[],
                        sec_rows=[], posts_fn=lambda subs, since, pages: ([], []), bsky=lambda q, d: (None, "off"),
                        fetchers={k: (lambda c: []) for k in ("apple", "steam", "polymarket", "kalshi")},
                        awards_fn=lambda c: [], filings_fn=lambda c: [], text_fn=lambda cik, acc: "",
                        revenue_fn=lambda t: None, market_fn=lambda t: {"close": 24.0, "ret30": 3.0, "market_cap": 2e9},
                        send=tfw.never, squeeze_fn=lambda t: None, earnings_fn=lambda t, now: None,
                        extra_modules={"rvol": lambda: ([dict(x) for x in hits], [])})
    s = out["summary"]
    rows = [r for r in csv.DictReader(open(lp, encoding="utf-8")) if r["date"] == "2026-12-08"]
    assert [r["ticker"] for r in rows] == ["OLD", "RV2", "RV1", "ACT", "GUID"]         # 5 per UTC day, 1 per ticker
    assert [r["type"] for r in rows if r["ticker"] == "ACT"] == ["WIDENET_13D"]          # the stronger of ACT's two
    assert sorted(c.split(":")[1] for c in s["capped"]) == ["ACT", "G13", "SOC"]
    assert any("daily cap reached (5 Wide-Net alerts today)" in c for c in s["capped"])
    assert any("ACT already logged by Wide-Net today" in c for c in s["capped"])
    assert s["duplicates_suppressed"] == ["WIDENET_RVOL:DUP"]                           # 14-day dupes cost no slot
    assert "daily cap: not logged" in wide_net.report(out)
    # the warm-loop poller shares the cap through the ledger: today's 5 are in, a new 13D is not logged
    sent, conf = [], []
    docs = {"type=SCHEDULE+13D": _R("13D"), "type=SCHEDULE+13G": _R("none"), "type=8-K": _R("none"),
            "index.json": _R(data={"directory": {"item": [{"name": "primary_doc.xml"}]}}), "primary_doc.xml": _R(ACTIVIST_13D)}
    p = fp.MarketPoller(store.load(tmp_path / wide_net.STATE_FILE), {12345: "ACME"}, set(), date(2026, 12, 8), False,
                        lambda t, b: sent.append(t) or 1, state_path=tmp_path / wide_net.STATE_FILE, ledger_path=lp,
                        get=_sec_fake(docs, []), liq_fn=lambda t: LIQUID, cap_fn=lambda t: 2e9,
                        parse_feed=lambda text: [E13D] if text == "13D" else [], max_per_day=5,
                        now_fn=lambda: now, confluence_fn=lambda: conf.append(1), enrich=lambda s_: s_.update(pre_earnings={}))
    assert p.run() == [] and sent == [] and conf == []
    assert p.capped == ["WIDENET_13D:ACME: daily cap reached (5 Wide-Net alerts today)"]
    assert len([r for r in csv.DictReader(open(lp, encoding="utf-8")) if r["date"] == "2026-12-08"]) == 5


# ---------------------------------------------------------------- Task K: trade learnings & adaptation diagnostics
from scanner import learnings  # noqa: E402

SAMPLE_0 = "Collecting sample (0/5 scored) — tracking hold-time decay, prior run-up & liquidity splits."


def _wn_trade(t, run, cap, squeeze, r1, r5, r20, day=2):
    """A scored Wide-Net row; returns are given NET of the 0.15% US friction (raw = net + 0.15)."""
    raw = lambda v: f"{v + 0.15:.2f}"
    return {"date": f"2026-11-{day:02d}", "run_utc": f"2026-11-{day:02d}T14:00+00:00", "ticker": t, "type": "WIDENET_FILING",
            "move_30d_pct": str(run), "market_cap_usd": str(cap), "squeeze": squeeze,
            "ret_1d_pct": raw(r1), "ret_5d_pct": raw(r5), "ret_20d_pct": raw(r20)}


LEARN_ROWS = [  # net: +1d, +5d, +20d (trade = +20d)
    _wn_trade("AAA", 2, 2e9, "SQUEEZE_TENSION", 2, 5, 4),        # low run, liquid, squeeze, confirmed
    _wn_trade("BBB", 3, 3e9, "NO_TENSION", 1, 4, 3),             # low run, liquid, confirmed
    _wn_trade("CCC", 4, 3e8, "", 0, 2, 1),                       # low run, thin ($300M)
    _wn_trade("DDD", 10, 5e9, "", 1, 1, -2),                     # ran +10% first
    _wn_trade("EEE", 12, 2e8, "SQUEEZE_TENSION", 0, 0, -3),      # ran +12%, thin
    _wn_trade("FFF", 6, 4e9, "", 1, 2, 0),                       # +6%: neither run-up bucket
]
CONFIRMS = [{"date": "2026-11-20", "ticker": "AAA"}, {"date": "2026-10-01", "ticker": "BBB"}, {"date": "2026-08-01", "ticker": "CCC"}]


def test_learnings_features_run_up_liquidity_and_confluence():
    days = _sessions(date(2026, 11, 2), 30)
    bars = [(d, 0, 0, 0, round(10 + 0.1 * i, 2)) for i, d in enumerate(days)]
    row = {"date": days[25].isoformat(), "run_utc": f"{days[25].isoformat()}T14:00+00:00", "ticker": "AOUT"}
    assert learnings.run_up(row, "date", bars) == pytest.approx((12.4 / 10.3 - 1) * 100, abs=0.01)   # close before entry vs 21 sessions earlier
    assert learnings.run_up({**row, "run_30d_pct": "7.5"}, "date", bars) == 7.5                    # the scanner's own column wins
    assert learnings.run_up({**row, "date": days[5].isoformat(), "run_utc": ""}, "date", bars) is None   # not 21 sessions of history
    lt = learnings.liquidity_tier
    assert (lt("ACME", 4e8), lt("ACME", 6e8), lt("ACME", None)) == ("b", "a", None)                # US: < $500M is thin
    assert (lt("NXT.L", None), lt("NXT.L", 4.5e8), lt("NXT.L", 6e8)) == ("b", "b", "a")            # London: < £400M or unknown
    doc = learnings.analyze([("WIDENET", "date", LEARN_ROWS), ("INSIDER", "date", CONFIRMS)], today=date(2026, 12, 20))
    wn = next(c for c in doc["engines"] if c["engine"] == "WIDENET")
    assert wn["dimensions"]["confluence"]["a_n"] == 2 and wn["dimensions"]["confluence"]["b_n"] == 4   # CCC: 93 days apart


def test_learnings_collect_a_sample_below_5_scored_trades():
    doc = learnings.analyze([("PEAD", "date", LEARN_ROWS[:4]), ("UK_RNS", "date", [])], today=date(2026, 12, 20))
    pead, rns = doc["engines"]
    assert (pead["status"], pead["scored"], pead["message"]) == ("collecting", 4,
        "Collecting sample (4/5 scored) — tracking hold-time decay, prior run-up & liquidity splits.")
    assert pead["top_subfilter"] is None and pead["top_adjustment"] is None and pead["note"] is None
    assert rns["message"] == SAMPLE_0 and doc["top_learning"] is None


def test_learnings_surface_the_winning_sub_filter_and_parameter_adjustment():
    doc = learnings.analyze([("WIDENET", "date", LEARN_ROWS), ("INSIDER", "date", CONFIRMS)], today=date(2026, 12, 20))
    wn = doc["engines"][0]
    d = wn["dimensions"]
    assert (d["hold"]["avg_1d"], d["hold"]["avg_5d"], d["hold"]["avg_20d"], d["hold"]["shape"]) == (0.83, 2.33, 0.5, "pops_early")
    assert d["hold"]["adjustment"] == "Shorten target hold from 20d to 5d"
    assert (d["run_up"]["a_avg"], d["run_up"]["b_avg"], d["run_up"]["spread"]) == (2.67, -2.5, 5.17)
    assert (d["liquidity"]["a_avg"], d["liquidity"]["b_avg"]) == (1.25, -1.0)      # mid/large vs thin
    assert (d["squeeze"]["a_avg"], d["squeeze"]["b_avg"]) == (0.5, 0.5)
    assert (d["confluence"]["a_avg"], d["confluence"]["b_avg"]) == (3.5, -1.0)
    assert (wn["status"], wn["scored"], wn["note"]) == ("adapt", 6, "Adapt filter — do not discard engine.")
    assert wn["top_subfilter"] == "Wins +2.7% avg when 30d prior run < +5% vs. -2.5% when > +8% (n=3/2)"
    assert wn["top_adjustment"] == "Tighten the prior run-up cap: skip alerts after a > +8% 30-day run (prefer < +5%)"
    assert doc["top_learning"] == ("Top Learning: WIDENET Wins +2.7% avg when 30d prior run < +5% vs. -2.5% when > +8% (n=3/2)"
                                   " -> Tighten the prior run-up cap: skip alerts after a > +8% 30-day run (prefer < +5%)."
                                   " Adapt filter — do not discard engine.")
    # the hold-time shape wins when it is the strongest finding; late peakers are told to hold
    late = [_wn_trade(f"L{i}", 6, 1e9, "", 0, 0.5, 3) for i in range(5)]
    card = learnings.analyze([("PEAD", "date", late)])["engines"][0]
    assert card["top_adjustment"] == "Hold to +20d: do not exit at +5d"
    assert card["top_subfilter"] == "Starts slow (+0.5% at +5d) and peaks at +20d (+3.0%)"
    # a lopsided split (fewer than 2 trades on a side) is never a finding
    assert learnings.split([{"trade": 1.0, "squeeze": "a"}] * 5, "squeeze")["winner"] is None


def test_learnings_render_in_the_summary_after_the_verdict(tmp_path):
    doc = learnings.analyze([("WIDENET", "date", LEARN_ROWS), ("PEAD", "date", [])], today=date(2026, 12, 20))
    vs = [scorecard.verdict("WIDENET", LEARN_ROWS), scorecard.verdict("PEAD", [])]
    md = scorecard.markdown([scorecard.summarize("WIDENET", LEARN_ROWS)], date(2026, 12, 20), vs, doc)
    assert md.index("## Scoreboard Verdict") < md.index("## Engine Learnings & Recommended Adaptations") < md.index("## Forward returns")
    assert "- **PEAD**: " + SAMPLE_0 in md
    assert ("- **WIDENET** (6 scored): #1 winning sub-filter: Wins +2.7% avg when 30d prior run < +5% vs. -2.5% when > +8% (n=3/2)"
            " · #1 parameter adjustment: Tighten the prior run-up cap") in md
    assert "**Adapt filter — do not discard engine.**" in md and "  - hold: Peaks at +5d (+2.3% avg) and gives back to +0.5% by +20d" in md
    assert md.rstrip().endswith("|")                                                 # forward-return table still last


def test_scorecard_run_writes_learnings_json_without_touching_ledger_rows(tmp_path):
    days = _sessions(date(2026, 11, 2), 30)
    bars = {"AOUT": [(d, 10.0, 10.0 * 1.02 ** i, 9.9, 10.0 * 1.01 ** i) for i, d in enumerate(days)]}
    store.append_ledger([{"date": "2026-11-02", "run_utc": "2026-11-02T14:00+00:00", "ticker": "AOUT",
                          "type": PEAD_BREAKOUT, "alerted": True}], store.ledger_path(store.PEAD, tmp_path))
    out = scorecard.run(now=datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path, fetch=lambda t, s: bars)
    assert learnings.LEARNINGS in out["written"]
    doc = json.loads((tmp_path / learnings.LEARNINGS).read_text(encoding="utf-8"))
    assert [c["engine"] for c in doc["engines"]] == [v["engine"] for v in out["verdicts"]]   # every engine, Scoreboard order
    pead = next(c for c in doc["engines"] if c["engine"] == "PEAD")
    assert (pead["scored"], pead["status"], pead["dimensions"]["hold"]["n_20d"]) == (1, "collecting", 1)
    assert pead["message"].startswith("Collecting sample (1/5 scored)") and doc["top_learning"] is None
    assert "## Engine Learnings & Recommended Adaptations" in (tmp_path / scorecard.SUMMARY).read_text(encoding="utf-8")
    hdr = (tmp_path / "pead_ledger.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "learn" not in hdr and "run_up" not in hdr                                # diagnostics never add ledger columns
    again = scorecard.run(now=datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path, fetch=lambda t, s: bars)
    assert again["written"] == []                                                    # unchanged: nothing rewritten
    dry = scorecard.run(dry_run=True, now=datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path,
                        fetch=lambda t, s: bars)
    assert dry["written"] == [] and dry["learnings"]["as_of"] == "2026-12-22"


def test_digest_appends_the_top_learning_once_an_engine_has_5_scored(tmp_path):
    _seed_digest_day(tmp_path)
    body = heartbeat.send_digest(dry_run=True, now=HB_NOW, data_dir=tmp_path)["body"]
    assert "Top Learning" not in body and body.splitlines()[-1].startswith("Sim £1,000/alert P&L: ")   # < 5 scored: no line
    doc = learnings.analyze([("WIDENET", "date", LEARN_ROWS)], today=HB_NOW.date())
    (tmp_path / learnings.LEARNINGS).write_text(json.dumps(doc), encoding="utf-8")
    lines = heartbeat.send_digest(dry_run=True, now=HB_NOW, data_dir=tmp_path)["body"].splitlines()
    assert lines[-1] == doc["top_learning"] and lines[-1].startswith("Top Learning: WIDENET Wins +2.7% avg")
    assert lines[-2].startswith("Sim £1,000/alert P&L: ")


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_learnings_card_collecting_and_adapt():
    doc = learnings.analyze([("WIDENET", "date", LEARN_ROWS), ("PEAD", "date", [])], today=date(2026, 12, 20))
    vs = [scorecard.verdict("WIDENET", LEARN_ROWS), scorecard.verdict("PEAD", [])]
    got = _js("C.learningCards(D.doc, D.vs)", {"doc": doc, "vs": vs})
    wn, pead = got["cards"]
    assert (wn["status"], wn["scored"], wn["note"]) == ("adapt", 6, "Adapt filter — do not discard engine.")
    assert wn["subfilter"] == doc["engines"][0]["top_subfilter"] and wn["adjustment"] == doc["engines"][0]["top_adjustment"]
    assert pead == {"engine": "PEAD", "status": "collecting", "scored": 0, "message": SAMPLE_0}
    assert got["top"] == doc["top_learning"] and got["as_of"] == "2026-12-20"
    none = _js("C.learningCards(null, D.vs)", {"vs": vs})                               # no file yet: counts still live
    assert none["cards"][0]["message"] == "Diagnostics update at the 22:45 UTC scorecard." and none["top"] is None
    files = {"data-files.json": {"files": ["site.json", "learnings.json"]}, "learnings.json": doc}
    expr = f"""(async () => {{
      NOW = () => DATA.now;
      CAT = await C.load('data/', {_fake_fetch("DATA.files")}, 'assets/data-files.json');
      return scoreboardHTML();
    }})()"""
    html = _page(expr, {"files": files, "now": "2026-12-20T12:00:00Z"})
    assert "Engine Learnings &amp; Recommended Adaptations" in html and html.index("</table>") < html.index("Engine Learnings")
    assert html.count('<li class="lc collecting">') == 8 and SAMPLE_0.replace("&", "&amp;") in html   # no ledgers: 0/5 everywhere
    assert html.index("Engine Learnings") < html.index("A virtual £1,000 per alert")


# ---------------------------------------------------------------- Task L: dedupe, Wide-Net floor + confluence-only, options gates
from scanner.catalysts import options_flow as optf  # noqa: E402

DDS = lambda run, **kw: {"date": "2026-12-08", "run_utc": f"2026-12-08T{run}+00:00", "ticker": "DDS",
                         "type": "INSIDER_SINGLE_LARGE", "total_usd": 515000.0, "alerted": False, **kw}


def test_insider_ledger_never_appends_a_second_row_for_the_same_ticker_and_day(tmp_path):
    lp = store.ledger_path(store.INSIDER, tmp_path)
    store.append_ledger([DDS("21:06")], lp, unique=store.INSIDER_UNIQUE)
    before = lp.read_text(encoding="utf-8")
    store.append_ledger([DDS("21:31"), {**DDS("21:31"), "type": INSIDER_CLUSTER}], lp, unique=store.INSIDER_UNIQUE)
    assert lp.read_text(encoding="utf-8") == before                                     # same ticker + day: nothing appended
    store.append_ledger([DDS("14:00", date="2026-12-09"), DDS("15:00", date="2026-12-09"), DDS("14:00", ticker="ACME")],
                        lp, unique=store.INSIDER_UNIQUE)
    rows = list(csv.DictReader(open(lp, encoding="utf-8")))
    assert [(r["ticker"], r["date"], r["run_utc"][11:16]) for r in rows] == [
        ("DDS", "2026-12-08", "21:06"), ("DDS", "2026-12-09", "14:00"), ("ACME", "2026-12-08", "14:00")]
    store.append_ledger([DDS("21:31")], lp)                                              # no `unique`: unchanged behaviour
    assert len(list(csv.DictReader(open(lp, encoding="utf-8")))) == 4


def test_one_virtual_trade_per_ticker_engine_and_day_and_never_a_watch_row():
    rows = [DDS("21:31", ret_5d_pct="-9.0"), DDS("21:06", ret_5d_pct="-9.0"),
            {"date": "2026-12-08", "run_utc": "2026-12-08T20:00+00:00", "ticker": "ACME", "ret_5d_pct": "4.15"},
            {"date": "2026-12-08", "ticker": "", "ret_5d_pct": "1.15"}, {"date": "", "ticker": "", "ret_5d_pct": "1.15"}]
    kept = scorecard.trade_rows(rows)
    assert [(r["ticker"], r.get("run_utc", "")[11:16]) for r in kept] == [("DDS", "21:06"), ("ACME", "20:00"), ("", ""), ("", "")]
    v = scorecard.verdict("INSIDER", rows)
    assert (v["alerts"], v["scored"]) == (4, 4) and v["pnl_gbp"] == pytest.approx(10 * (-9.15 + 4.0 + 1.0 + 1.0))
    wn = [{"date": "2026-12-10", "ticker": "QXL", "trade_mode": "WATCH", "ret_5d_pct": "-20"},
          {"date": "2026-12-10", "ticker": "NAVN", "trade_mode": "TRADE", "ret_5d_pct": "3.15"},
          {"date": "2026-12-10", "ticker": "OLD", "ret_5d_pct": "-1.85"}]                 # pre-Task-L row: no column
    v = scorecard.verdict("WIDENET", wn)
    assert (v["alerts"], v["scored"], v["wins"], v["pnl_gbp"]) == (2, 2, 1, 10.0)
    if NODE:  # the dashboard computes the same trades and verdicts
        js = _js("({ t: C.tradeRows(D.rows).map(r => r.ticker + (r.run_utc || '')), ins: C.verdict('INSIDER', D.rows),"
                 " wn: C.verdict('WIDENET', D.wn) })", {"rows": rows, "wn": wn})
        assert js["t"] == ["DDS2026-12-08T21:06+00:00", "ACME2026-12-08T20:00+00:00", "", ""]
        assert js["ins"] == scorecard.verdict("INSIDER", rows) and js["wn"] == v


def test_open_trades_and_learnings_count_the_dds_duplicate_once_and_skip_watch_rows(tmp_path):
    store.append_ledger([DDS("21:06"), DDS("21:31")], store.ledger_path(store.INSIDER, tmp_path))   # as merged on main
    store.append_ledger([{"date": "2026-12-08", "run_utc": "2026-12-08T00:15+00:00", "ticker": "GLOO",
                          "type": "WIDENET_FILING", "trade_mode": "WATCH"},
                         {"date": "2026-12-08", "run_utc": "2026-12-08T00:15+00:00", "ticker": "NAVN",
                          "type": "WIDENET_FILING", "trade_mode": "TRADE"}], tmp_path / wide_net.LEDGER_FILE, wide_net.LEDGER_FIELDS)
    bars = {t: [(date(2026, 12, 8), 1.0, 1.0, 1.0, 100.0), (date(2026, 12, 9), 1.0, 1.0, 1.0, 102.0)]
            for t in ("DDS", "GLOO", "NAVN")}
    out = scorecard.run(dry_run=True, now=datetime(2026, 12, 9, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path,
                        fetch=lambda t, s: bars)
    assert sorted((t["engine"], t["ticker"]) for t in out["open_trades"]["trades"]) == [("INSIDER", "DDS"), ("WIDENET", "NAVN")]
    assert out["open_trades"]["totals"]["stake_gbp"] == 2000.0 and len(out["marks"]) == 2
    lc = {c["engine"]: c["alerts"] for c in out["learnings"]["engines"]}
    assert (lc["INSIDER"], lc["WIDENET"]) == (1, 1)
    assert [r["ticker"] for r in heartbeat.held_today(tmp_path, date(2026, 12, 8))
            if r["ticker"] in ("GLOO", "NAVN")] == ["NAVN"]                                  # the digest skips WATCH rows too


def test_widenet_size_floor_rejects_the_sub_5_dollar_and_sub_300m_leaks():
    g = wide_net.size_gate
    assert g("QXL", 2.51, 1e9) == "price $2.51 < $5.00 (size floor)"
    assert g("GLOO", 2.46, 225166368) == "price $2.46 < $5.00 (size floor)"
    assert g("ELRY", 5.13, 541013632) is None and g("TLWR", 9.10, 333826976) is None
    assert g("ANGX", 5.20, 290e6) == "market cap $290M < $300M (size floor)"
    assert g("CLBT", 11.60, None) == "market cap unknown (size floor $300M)" and g("X", None, 1e9).startswith("no price")
    assert g("CHG.L", 625.79, 400e6) is None and g("CHG.L", 380.0, 400e6).startswith("price 380.00p < 400p")
    assert g("SMLL.L", 625.0, 200e6) == "market cap £200M < £236M (size floor)"


def test_poller_drops_a_sub_floor_filing_before_reading_any_sec_document():
    from scanner import filing_poller as fp
    calls = []
    get = _sec_fake({"index.json": _R(data={"directory": {"item": [{"name": "primary_doc.xml"}]}}),
                     "primary_doc.xml": _R(ACTIVIST_13D)}, calls)
    r = fp.evaluate("13D", E13D, "ACME", get, lambda t: {**LIQUID, "close": 2.74}, cap_fn=lambda t: 2e9)
    assert r["status"] == NO_SIGNAL and "price $2.74 < $5.00 (size floor)" in r["reason"] and calls == []
    r = fp.evaluate("13D", E13D, "ACME", get, lambda t: LIQUID, cap_fn=lambda t: 120e6)
    assert "market cap $120M < $300M (size floor)" in r["reason"] and calls == []
    r = fp.evaluate("13D", E13D, "ACME", get, lambda t: LIQUID, cap_fn=lambda t: 2e9)
    assert r["status"] == HIT and r["market"]["market_cap"] == 2e9                     # the cap rides on into the ledger row


def test_widenet_confluence_only_trade_mode(tmp_path):
    tm = wide_net.trade_mode
    assert tm("LEU", "WIDENET_FILING", "edgar_8k", 73.7, 1.2e9, "[SQUEEZE_TENSION 1.4x]", ["INSIDER"]) == \
        ("WATCH", "squeeze-tension tag: crowded short, watch only")                          # crowded shorts never trade
    assert tm("NAVN", "WIDENET_FILING", "edgar_8k", 28.75, 7.5e9, "NO_TENSION", [])[0] == "TRADE"   # verified 8-K, >= $500M
    assert tm("TLWR", "WIDENET_FILING", "edgar_8k", 9.10, 333826976, "", [])[0] == "WATCH"           # 8-K under $500M: solo
    assert tm("HOOD", "WIDENET_FILING", "edgar_form4", 63.9, 5e10, "", []) == \
        ("WATCH", "solo Wide-Net (confluence-only mode): no second engine within 45d")             # a Form 4 is not an 8-K
    assert tm("CLBT", "WIDENET_13D", "edgar_13d", 11.6, 6e8, "", ["INSIDER", "OPTIONS_SWEEP"]) == \
        ("TRADE", "confluence: INSIDER, OPTIONS_SWEEP within 45d")
    store.append_ledger([{"date": "2026-11-01", "ticker": "ACME", "type": INSIDER_CLUSTER}], store.ledger_path(store.INSIDER, tmp_path))
    store.append_ledger([{"date": "2026-12-10", "ticker": "ACME", "type": "OPTIONS_SWEEP"}], tmp_path / "options_ledger.csv",
                        optf.LEDGER_FIELDS)
    assert wide_net.confirmations("ACME", date(2026, 12, 15), tmp_path) == ["INSIDER", "OPTIONS_SWEEP"]   # 44 and 5 days before
    assert wide_net.confirmations("ACME", date(2026, 12, 17), tmp_path) == ["OPTIONS_SWEEP"]               # insider 46 days old
    assert wide_net.confirmations("ACME", date(2026, 12, 9), tmp_path) == ["INSIDER"]                      # never a later alert
    s = {"ticker": "ACME", "type": "WIDENET_13D", "source": "edgar_13d", "reason": "13D", "market": {"close": 24.0, "market_cap": 2e9}}
    row = wide_net._row(s, False, date(2026, 12, 15), "2026-12-15T20:00+00:00", tmp_path)
    assert (row["trade_mode"], row["mode_reason"]) == ("TRADE", "confluence: INSIDER, OPTIONS_SWEEP within 45d")
    assert wide_net._row({**s, "ticker": "SOLO"}, False, date(2026, 12, 15), "x", tmp_path)["trade_mode"] == "WATCH"


def test_options_sweep_needs_an_uptrend_and_no_earnings_in_7_trading_days():
    hit = {"ticker": "LOVE", "status": HIT, "reason": "1,200 calls = 4.0x OI"}
    gate = optf.trend_earnings_gate
    assert gate(hit, 50.0, 48.4, 12)["status"] == HIT and gate(hit, 50.0, 48.4, 12)["reason"].endswith(
        ", above 50d avg 48.40, earnings in 12 trading days")
    r = gate(hit, 47.0, 48.4, 12)
    assert r["status"] == NO_SIGNAL and "at or below its 50-day average 48.40: a falling knife" in r["reason"]   # VFC, M, BBWI
    r = gate(hit, 50.0, 48.4, 5)
    assert r["status"] == NO_SIGNAL and r["reason"].endswith("earnings in 5 trading days (<= 7): pre-earnings IV trap")  # LOVE
    assert gate(hit, 50.0, 48.4, 7)["status"] == NO_SIGNAL and gate(hit, 50.0, 48.4, 8)["status"] == HIT
    assert gate(hit, 50.0, None, 12)["status"] == DATA_MISSING and gate({**hit, "status": NO_SIGNAL}, 1, None, 0)["status"] == NO_SIGNAL
    assert gate(hit, 50.0, 48.4, None)["reason"].endswith("earnings date unknown")          # unknown never blocks
    fri = date(2026, 12, 11)
    assert (optf.trading_days_until(3, fri), optf.trading_days_until(9, fri), optf.trading_days_until(None, fri)) == (1, 5, None)   # Sat-Sun skipped
    closes = tnc.uptrend_closes(fri)
    assert optf.sma(closes, 50) == 48.4 and optf.sma(closes[:49], 50) is None
    fetch = lambda s, t, lo, hi: ([tnc.chain(cv=1200, coi=300, pv=200)], closes)
    near = optf.check({"ticker": "LOVE"}, fri, {}, fetch, earnings_fn=lambda t, now: 7)    # Fri + 7 days = 5 trading days
    far = optf.check({"ticker": "LOVE"}, fri, {}, fetch, earnings_fn=lambda t, now: 30)
    assert (near["status"], far["status"]) == (NO_SIGNAL, HIT) and "IV trap" in near["reason"]


# ---------------------------------------------------------------- Task M: learning-based gates + post-adaptation cohort
def _buy(owner, role, director=False, usd=60_000.0, day=date(2026, 12, 3)):
    return {"owner_cik": owner, "owner": owner, "role": role, "director": director, "date": day,
            "shares": usd / 20.0, "price": 20.0, "usd": usd}


def _closes(today, older, day30, recent=50.0):
    """70 daily closes: `older` 69..31 days back, `day30` exactly 30 days back, `recent` since."""
    return [(today - timedelta(days=d), older if d > 30 else day30 if d == 30 else recent) for d in range(69, -1, -1)]


def test_insider_cluster_needs_an_executive_officer_or_director_among_the_buyers():
    today = date(2026, 12, 7)
    vps = [_buy("A", "VP Sales"), _buy("B", "SVP Operations")]
    r = insider.cluster("ACME", vps, today)
    assert r["status"] == NO_SIGNAL and r["reason"] == "2 insiders bought $120,000, but none a CEO / CFO / COO / President or Director"
    assert insider.cluster("ACME", vps + [_buy("C", "Director", director=True, usd=10_000)], today)["status"] == HIT
    assert insider.cluster("ACME", [_buy("A", "VP Sales"), _buy("D", "Chief Operating Officer")], today)["status"] == HIT
    assert insider.senior({"role": "COO"}) and not insider.senior({"role": "Vice President, Operations"})
    assert insider.single_large("ACME", [_buy("D", "COO", usd=300_000)], today)["status"] == HIT       # COO now senior


def test_insider_trend_confirmation_gate_blocks_buys_into_a_downtrend():
    today, hit = date(2026, 12, 10), {"ticker": "DDS", "status": HIT, "reason": "2 insiders bought $515,000 in 30 days"}
    g = lambda closes: insider.trend_gate(hit, closes, today)
    falling = [(today - timedelta(days=d), 40.0 + d * 0.2) for d in range(69, -1, -1)]          # 30d -13%, below its 50d avg
    r = g(falling)
    assert r["status"] == NO_SIGNAL and r["reason"].endswith(
        "trend gate: close 40.00 vs 50d avg 44.90, 30d -13.0%: buying into a downtrend (need above the 50d avg or 30d +2% to +15%)")
    rising = [(today - timedelta(days=d), 50.0 - d * 0.1) for d in range(69, -1, -1)]
    assert g(rising)["status"] == HIT and "trend ok: above 50d avg" in g(rising)["reason"]
    band = g(_closes(today, 60.0, 47.6))                                                      # below avg, but 30d +5.0%
    assert band["status"] == HIT and "trend ok: 30d in +2% to +15% (close 50.00 vs 50d avg 53.75, 30d +5.0%)" in band["reason"]
    assert g(_closes(today, 60.0, 42.0))["status"] == NO_SIGNAL                                # +19% over the +15% cap
    assert g(_closes(today, 60.0, 49.5))["status"] == NO_SIGNAL                                # +1% under the +2% floor
    assert g([])["status"] == DATA_MISSING and g([(today, 50.0)])["status"] == DATA_MISSING
    assert insider.trend_gate({**hit, "status": NO_SIGNAL}, [], today)["status"] == NO_SIGNAL   # only HITs are gated


def test_evening_scan_logs_no_insider_alert_in_a_downtrend(tmp_path, monkeypatch):
    from scanner.catalysts import run as catalysts
    now = tnc.NOW
    buys = [_buy("A", "CEO", usd=80_000, day=now.date() - timedelta(days=2)),
            _buy("B", "Director", director=True, usd=80_000, day=now.date() - timedelta(days=1))]
    scan = lambda d: catalysts.scan(now=now, companies=[{"ticker": "DDS", "geo": "US"}], cfg={}, data_dir=d,
                                    pead_fn=lambda c, n, cfg: {"ticker": "DDS", "type": PEAD_BREAKOUT, "status": NO_SIGNAL},
                                    insider_fn=lambda c, d_, cfg: insider.cluster("DDS", buys, d_),
                                    send=tfw.never, earnings_fn=lambda t, n: None)
    monkeypatch.setattr(insider, "closes_fn", lambda t: [(now.date() - timedelta(days=d), 40.0 + d * 0.2) for d in range(70)])
    (tmp_path / "down").mkdir()
    scan(tmp_path / "down")
    assert not store.ledger_path(store.INSIDER, tmp_path / "down").exists()                  # held: no alert, no trade
    monkeypatch.setattr(insider, "closes_fn", lambda t: [(now.date() - timedelta(days=d), 50.0 - d * 0.1) for d in range(70)])
    (tmp_path / "up").mkdir()
    scan(tmp_path / "up")
    rows = list(csv.DictReader(open(store.ledger_path(store.INSIDER, tmp_path / "up"), encoding="utf-8")))
    assert [r["ticker"] for r in rows] == ["DDS"] and "trend ok: above 50d avg" in rows[0]["reason"]


def test_options_sweep_learning_gates_squeeze_and_catalyst(tmp_path):
    hit = {"ticker": "LOVE", "status": HIT, "reason": "1,200 calls = 4.0x OI", "squeeze": {"status": "NO_TENSION"}}
    r = opt.adapt_gate({**hit, "squeeze": {"status": squeeze.SQUEEZE_TENSION}}, ["INSIDER 2026-12-15"])
    assert r["status"] == NO_SIGNAL and "squeeze-tension tag: watch only" in r["reason"]
    r = opt.adapt_gate(hit, [])
    assert r["status"] == NO_SIGNAL and r["reason"].endswith("no catalyst in the last 5 trading days (naked sweep)")
    assert opt.adapt_gate(hit, ["MATERIAL_8K 2026-12-15"])["reason"].endswith("; catalyst: MATERIAL_8K 2026-12-15")
    thu = date(2026, 12, 17)
    assert [opt.trading_days_since(thu - timedelta(days=k), thu) for k in (0, 1, 7, 8)] == [0, 1, 5, 6]
    store.append_ledger([{"date": "2026-12-10", "ticker": "LOVE", "type": "MATERIAL_8K"}],
                        tmp_path / "material_8k_ledger.csv")                                     # exactly 5 trading days back
    store.append_ledger([{"date": "2026-12-16", "ticker": "LOVE", "type": "WIDENET_RVOL"},      # RVOL: not a catalyst
                         {"date": "2026-12-15", "ticker": "LOVE", "type": "WIDENET_FILING"}],
                        tmp_path / wide_net.LEDGER_FILE, wide_net.LEDGER_FIELDS)
    store.append_ledger([{"date": "2026-12-09", "ticker": "LOVE", "type": INSIDER_CLUSTER}],
                        store.ledger_path(store.INSIDER, tmp_path))                              # 6 trading days: too old
    assert opt.recent_catalysts("LOVE", thu, tmp_path) == ["MATERIAL_8K 2026-12-10", "WIDENET 2026-12-15"]
    assert opt.recent_catalysts("LOVE", date(2026, 12, 9), tmp_path) == ["INSIDER 2026-12-09"]  # never a later row
    assert opt.recent_catalysts("ELF", thu, tmp_path) == []
    out, _ = tnc.opt_scan(tmp_path)  # the fixture's sweep passes with its injected catalyst ...
    assert out["summary"]["new"] == ["OPTIONS_SWEEP:ELF"] and out["summary"]["adapt_blocked"] == []
    out = opt.scan(dry_run=True, now=tnc.NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={}, data_dir=tmp_path,
                   fetch=lambda s, t, lo, hi: ([tnc.chain()], tnc.uptrend_closes(tnc.NOW.date())), send=tfw.never,
                   earnings_fn=lambda t, n: None)  # ... and without one (ELF has no catalyst row) it is held
    assert out["summary"]["hits"] == [] and out["summary"]["adapt_blocked"] == [
        "ELF: no catalyst in the last 5 trading days (naked sweep)"]


def test_post_adaptation_cohort_counts_only_alerts_after_2026_12_16():
    ledgers = [("INSIDER", [{"date": "2026-12-16", "ticker": "DDS", "ret_5d_pct": "-9.15"},      # before: excluded
                            {"date": "2026-12-17", "ticker": "AAA", "ret_5d_pct": "3.15"}]),
               ("OPTIONS", [{"date": "2026-12-18", "ticker": "BBB", "ret_5d_pct": "-2.85"}]),
               ("WIDENET", [{"date": "2026-12-17", "ticker": "QXL", "trade_mode": "WATCH", "ret_5d_pct": "-20"}]),
               ("PEAD", [{"date": "2026-12-19", "ticker": "CCC"}]),
               ("CONFLUENCE", [{"date": "2026-12-18", "ticker": "AAA", "ret_5d_pct": "3.15"}])]
    c = scorecard.cohort(ledgers)
    assert {k: c[k] for k in ("alerts", "scored", "open", "wins", "win_rate_pct", "pnl_gbp")} == \
        {"alerts": 3, "scored": 2, "open": 1, "wins": 1, "win_rate_pct": 50.0, "pnl_gbp": 0.0}
    line = ("Post-Adaptation Cohort (Alerts After 2026-12-16): 1/2 scored trades won (50.0%) · "
            "simulated £1,000/alert P&L +£0.00 · 1 open of 3 alerts")
    assert scorecard.cohort_line(c) == line
    assert scorecard.cohort_line(scorecard.cohort(ledgers[:1][:0])).endswith("no alerts yet under the adapted rules.")
    md = scorecard.markdown([], date(2026, 12, 20), [scorecard.verdict(n, r) for n, r in ledgers], None, c)
    assert line in md and md.index("## Scoreboard Verdict") < md.index(line) < md.index("## Forward returns")
    if NODE:  # the dashboard's line, from the same rows
        js = _js("({ c: C.cohort(D.s), line: C.cohortLine(C.cohort(D.s)) })",
                 {"s": [{"key": n, "rows": r} for n, r in ledgers]})
        assert js["line"] == line and js["c"]["engines"] == c["engines"] == {"INSIDER": 1, "OPTIONS_SWEEP": 1, "PEAD": 1}


# ---------------------------------------------------------------- Task N: squeeze-tension exclusion for INSIDER
SQUEEZED = {"status": squeeze.SQUEEZE_TENSION, "short_pct": 0.31, "short_ratio": 7.4,   # >= 15% short, >= 5.0d cover
            "tag": "[SQUEEZE_TENSION: 31% short | 7.4d cover]", "reason": None}
CALM = {"status": squeeze.NO_TENSION, "short_pct": 0.04, "short_ratio": 1.2, "tag": None, "reason": None}


def test_insider_rejects_squeeze_tension_but_passes_trend_confirmed_c_suite_and_director_buys(tmp_path, monkeypatch):
    hit = {"ticker": "DDS", "status": HIT, "reason": "2 insiders bought $515,000 in 30 days"}
    assert [squeeze.evaluate(p, d)["status"] for p, d in ((0.15, 5.0), (0.31, 7.4), (0.31, 4.9), (0.14, 9.0))] == [
        squeeze.SQUEEZE_TENSION, squeeze.SQUEEZE_TENSION, squeeze.NO_TENSION, squeeze.NO_TENSION]   # the tag's thresholds
    r = insider.squeeze_gate({**hit, "squeeze": SQUEEZED})
    assert r["status"] == NO_SIGNAL and r["reason"].endswith(
        "; squeeze-tension tag: blocked (tagged insider buys -8.9% vs -2.9%, learnings 2026-12-18)")
    for sq in (CALM, {"status": squeeze.DATA_MISSING}, None):                                  # no tension / no data
        assert insider.squeeze_gate({**hit, "squeeze": sq})["status"] == HIT
    assert insider.squeeze_gate({**hit, "status": NO_SIGNAL, "squeeze": {"status": squeeze.SQUEEZE_TENSION}})["status"] == NO_SIGNAL
    # the evening scan: a CEO + Director cluster in an uptrend (conftest closes) ...
    from scanner.catalysts import run as catalysts
    now = tnc.NOW
    buys = [_buy("A", "CEO", usd=80_000, day=now.date() - timedelta(days=2)),
            _buy("B", "Director", director=True, usd=80_000, day=now.date() - timedelta(days=1))]
    scan = lambda d: catalysts.scan(now=now, companies=[{"ticker": "DDS", "geo": "US"}], cfg={}, data_dir=d,
                                    pead_fn=lambda c, n, cfg: {"ticker": "DDS", "type": PEAD_BREAKOUT, "status": NO_SIGNAL},
                                    insider_fn=lambda c, d_, cfg: insider.cluster("DDS", buys, d_),
                                    send=tfw.never, earnings_fn=lambda t, n: None)
    for sub in ("squeezed", "clean"):
        (tmp_path / sub).mkdir()
    monkeypatch.setattr(squeeze, "check", lambda t, timeout=None: SQUEEZED)
    out = scan(tmp_path / "squeezed")                                       # ... is held when squeeze-tagged
    assert out["summary"]["insider"]["adapt_blocked"] == ["INSIDER_CLUSTER:DDS: squeeze-tension tag"]
    assert out["summary"]["new_signals"] == [] and not store.ledger_path(store.INSIDER, tmp_path / "squeezed").exists()
    monkeypatch.setattr(squeeze, "check", lambda t, timeout=None: CALM)
    out = scan(tmp_path / "clean")                                          # ... and alerts and logs when it is not
    assert out["summary"]["insider"]["adapt_blocked"] == [] and out["summary"]["new_signals"] == ["INSIDER_CLUSTER:DDS"]
    rows = list(csv.DictReader(open(store.ledger_path(store.INSIDER, tmp_path / "clean"), encoding="utf-8")))
    assert [(r["ticker"], r["squeeze"]) for r in rows] == [("DDS", "NO_TENSION")] and "trend ok" in rows[0]["reason"]
    # the intraday Form 4 watcher: the same director's $300k buy, squeeze-tagged, is held
    monkeypatch.setattr(squeeze, "check", lambda t, timeout=None: SQUEEZED)
    sp = tmp_path / "fw" / "insider_state.json"
    sp.parent.mkdir()
    events, get, send = tfw.insider_env([tfw.atom(tfw.entry("4", "e.l.f.", tfw.ELF, "Issuer", tfw.A1))],
                                        {tfw.A1: tfw.form4_xml("0001", "Jane Doe", "2026-12-07", "P", 5000, 60.0)})
    out = fw.watch_insiders(now_fn=lambda: tfw.NOW, companies=tfw.CS, cik_lookup=lambda: {"ELF": tfw.ELF}, state_path=sp,
                            get=get, send=send, clock=tfw.Clock(), sleep=lambda s: None, max_iterations=1)
    assert out["alerts"] == [] and out["adapt_blocked"] == ["INSIDER_SINGLE_LARGE:ELF: squeeze-tension tag"]
    assert not [e for e in events if e[0] == "send"] and not (sp.parent / "insider_ledger.csv").exists()


# ---------------------------------------------------------------- Task O: QVM core portfolio
from scanner.quant import qvm_portfolio as qvm  # noqa: E402


def _series(n, start=100.0, drift=0.001, day=date(2026, 12, 18), wobble=None):
    """n daily closes ending on `day` (calendar days; fine for the pure maths)."""
    out, p = [], start
    for i in range(n):
        p *= 1 + drift + (wobble(i) if wobble else 0.0)
        out.append((day - timedelta(days=n - 1 - i), round(p, 6)))
    return out


def test_qvm_score_weights_and_hard_gates():
    assert qvm.WEIGHTS == {"croci": 0.20, "valuation": 0.20, "growth": 0.15, "sortino": 0.15, "momentum": 0.30}
    assert qvm.qvm_score({"croci": 80, "valuation": 60, "growth": 100, "sortino": 40, "momentum": 90}) == \
        round(0.20 * 80 + 0.20 * 60 + 0.15 * 100 + 0.15 * 40 + 0.30 * 90, 2) == 76.0
    assert qvm.qvm_score({"croci": 100, "valuation": None, "growth": 0, "sortino": None, "momentum": 50}) == 35.0  # missing = 0
    assert qvm.percentiles({"a": 1, "b": 2, "c": 2, "d": 3, "e": None}) == {"a": 0.0, "b": 50.0, "c": 50.0, "d": 100.0, "e": None}
    assert qvm.percentiles({"a": 10, "b": 20}, higher_better=False) == {"a": 100.0, "b": 0.0}
    up, down = _series(800, drift=0.001, wobble=lambda i: 0.004 if i % 2 else -0.004), _series(800, drift=-0.0005)
    good = {"freeCashflow": 2e9, "totalDebt": 1e9, "totalCash": 0.5e9, "bookValue": 10.0, "sharesOutstanding": 1e9,
            "forwardPE": 15.0, "trailingPE": 18.0}
    data = {"GOOD": {"closes": up, "info": good, "surprise": True}}
    for i in range(9):  # weaker cash returns: GOOD, PRICEY and KNIFE are the top 25% (3 of 12 with CROCI data)
        data[f"F{i}"] = {"closes": up, "info": {**good, "freeCashflow": 1e8 * (i + 1)}, "surprise": False}
    data["PRICEY"] = {"closes": up, "info": {**good, "freeCashflow": 3e9, "forwardPE": 31.0}, "surprise": True}
    data["KNIFE"] = {"closes": down, "info": {**good, "freeCashflow": 2.5e9}, "surprise": True}
    data["NOCASH"] = {"closes": up, "info": {"forwardPE": 12.0}, "surprise": True}
    rows = {r["ticker"]: r for r in qvm.score_universe(data)}
    assert rows["GOOD"]["qualified"] and rows["GOOD"]["croci"] == round(2e9 / (1e9 + 10e9 - 0.5e9), 4)
    assert rows["GOOD"]["croci_method"] == "FCF / invested capital" and rows["GOOD"]["growth"] == 100   # surprise + 15 < 18
    assert rows["F0"]["gates_failed"] == ["CROCI below the top 25%"]
    assert rows["PRICEY"]["gates_failed"] == ["forward P/E not in (0, 28]"]                  # no cheapest passenger on the Titanic
    assert rows["KNIFE"]["gates_failed"] == ["not above its 200-day average", "3Y Sortino < 0.50"]   # never a falling knife
    assert rows["NOCASH"]["gates_failed"][0] == "no CROCI data"
    assert qvm.croci({"operatingCashflow": 5e8, "enterpriseValue": 1e10}) == (0.05, "OCF / EV")       # partial balance sheet
    r = rows["GOOD"]
    assert r["qvm_score"] == qvm.qvm_score({k: r[f"{k}_pct"] for k in qvm.WEIGHTS})
    assert qvm.momentum_12_1(up) == round((up[-22][1] / up[-253][1] - 1) * 100, 2) and qvm.momentum_12_1(up[:200]) is None
    assert qvm.sortino(_series(800, drift=0.001)) is None                                    # no down days: no downside risk
    wavy = _series(800, wobble=lambda i: 0.02 if i % 2 else -0.018)
    assert qvm.sortino(wavy) > 0 and qvm.sortino(wavy[:400]) is None                         # needs >= 2 years of returns


def test_qvm_greedy_correlation_filter_prefers_the_uncorrelated_candidate():
    cands = [{"ticker": "AAA", "qvm_score": 90.0}, {"ticker": "BBB", "qvm_score": 85.0}, {"ticker": "CCC", "qvm_score": 70.0}]
    rho = {("AAA", "BBB"): 0.85, ("AAA", "CCC"): 0.30, ("BBB", "CCC"): 0.40}
    corr = lambda a, b: rho[tuple(sorted((a, b)))]
    picked, rejected, used = qvm.build_portfolio(cands, corr, n=2)
    assert [p["ticker"] for p in picked] == ["AAA", "CCC"] and used == 0.55                  # BBB scores higher but is 0.85
    assert rejected == [{"ticker": "BBB", "qvm_score": 85.0, "with": "AAA", "corr": 0.85,
                         "reason": "correlation 0.85 with AAA (limit 0.55)"}]
    assert [p["max_corr"] for p in picked] == [0.30, 0.30]
    rho[("AAA", "CCC")] = 0.60  # nothing under 0.55: the 0.65 pass admits CCC, never the 0.85 BBB
    picked, rejected, used = qvm.build_portfolio(cands, corr, n=3)
    assert [p["ticker"] for p in picked] == ["AAA", "CCC"] and used == 0.65 and rejected[0]["ticker"] == "BBB"
    a = qvm.daily_returns(_series(300, wobble=lambda i: 0.01 * ((i * 7) % 5 - 2)))
    assert qvm.correlation(a, a) == 1.0 and qvm.correlation(a, a[:40]) is None               # < 60 common sessions


def test_qvm_run_builds_25_equal_weights_flags_drift_and_writes_its_own_files(tmp_path):
    import random
    rnd = random.Random(7)
    tickers = [f"T{i:02d}" for i in range(40)]
    closes = {t: _series(800, start=50 + i, drift=0.0006, wobble=lambda k, s=rnd.random(): 0.012 * math.sin(k * (1 + s * 3) + s * 9))
              for i, t in enumerate(tickers)}
    bars = lambda ts, start: {t: [(d, c, c, c, c) for d, c in closes[t]] for t in ts if t in closes}
    info = lambda t: {"freeCashflow": 1e9 * (1 + int(t[1:])), "totalDebt": 1e9, "totalCash": 0.0, "bookValue": 5.0,
                      "sharesOutstanding": 1e9, "forwardPE": 12.0 + int(t[1:]) % 10, "trailingPE": 20.0}
    now = datetime(2026, 12, 20, 18, 5, tzinfo=timezone.utc)
    out = qvm.run(now=now, data_dir=tmp_path, universe=tickers, bars_fn=bars, info_fn=info, surprise_fn=lambda t: True)
    doc = out["doc"]
    assert out["written"] == [qvm.PORTFOLIO, qvm.LEDGER] and doc["rebalanced_this_run"] and doc["qualified"] == 10  # top 25% CROCI
    assert {h["target_weight_pct"] for h in doc["holdings"]} == {4.0} and doc["holdings"][0]["target_gbp"] == 2000.0
    assert all(h["max_corr"] is None or h["max_corr"] < 0.65 for h in doc["holdings"])
    assert doc["cash_pct"] == round(100 - 4.0 * len(doc["holdings"]), 2)
    led = list(csv.DictReader(open(tmp_path / qvm.LEDGER, encoding="utf-8")))
    assert {r["action"] for r in led} == {"ADD"} and len(led) == len(doc["holdings"])
    assert qvm.digest_line(doc, datetime(2026, 12, 21, 22, 45, tzinfo=timezone.utc)).startswith(
        "QVM core portfolio rebalanced 2026-12-20:")                                         # Monday's digest ...
    assert qvm.digest_line(doc, datetime(2026, 12, 22, 22, 45, tzinfo=timezone.utc)) is None  # ... and never again
    first = doc["holdings"][0]["ticker"]
    closes[first] = closes[first] + [(date(2026, 12, 19) + timedelta(days=k), closes[first][-1][1] * 3) for k in range(1, 4)]
    out = qvm.run(now=now + timedelta(days=7), data_dir=tmp_path, universe=tickers, bars_fn=bars, info_fn=info,
                  surprise_fn=lambda t: True)                                                 # weekly, not a rebalance
    assert not out["doc"]["rebalanced_this_run"] and out["written"] == [qvm.PORTFOLIO]       # no ledger rows between rebalances
    h = next(x for x in out["doc"]["holdings"] if x["ticker"] == first)
    assert h["entry_date"] == doc["holdings"][0]["entry_date"] and h["return_pct"] > 150
    assert any(f.startswith("TRIM: weight") for f in h["flags"]) and first in out["doc"]["flags"]["trim"]
    m = qvm.mark(now=now + timedelta(days=8), data_dir=tmp_path, bars_fn=bars)
    assert m["written"] == [qvm.PORTFOLIO] and m["doc"]["marked_utc"].startswith("2026-12-28")
    assert qvm.weights_now([{"ticker": "A", "entry_price": 10, "last_price": 20}, {"ticker": "B", "entry_price": 10, "last_price": 10}]) == \
        {"A": round(100 * 8 / 104, 2), "B": round(100 * 4 / 104, 2)}


def _bt_universe(n=30, start=date(2019, 1, 1), end=date(2024, 6, 28)):
    import random
    rnd = random.Random(11)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() < 5]
    closes, funds = {}, {}
    for k in range(n):
        p, drift, ph = 50.0 + k, 0.0002 + 0.00004 * (k % 7), rnd.random() * 6
        out = []
        for i, d in enumerate(days):
            p *= 1 + drift + 0.012 * math.sin(i * (0.7 + 0.05 * k) + ph)
            out.append((d, round(p, 4)))
        closes[f"S{k:02d}"] = out
        funds[f"S{k:02d}"] = [{"fy_end": date(y, 12, 31), "fcf": 1e8 * (k + 1) * (1 + 0.05 * (y - 2018)), "debt": 5e8,
                               "equity": 2e9, "cash": 1e8, "net_income": 2e8 * (1 + 0.02 * k), "shares": 5e7}
                              for y in range(2018, 2024)]
    return closes, funds


def test_qvm_backtest_is_walk_forward_with_no_look_ahead():
    rows = [{"fy_end": date(2021, 12, 31), "fcf": 1.0}, {"fy_end": date(2020, 12, 31), "fcf": 0.5}]
    assert qvm.funds_at(rows, date(2022, 1, 3))[0]["fy_end"] == date(2020, 12, 31)        # FY2021 not yet published
    assert qvm.funds_at(rows, date(2022, 4, 1))[0]["fy_end"] == date(2021, 12, 31)        # published: FY end + 90 days
    assert qvm.funds_at(rows, date(2021, 3, 30)) == (None, None)
    m = qvm.pit_metrics([{"fy_end": date(2020, 12, 31), "fcf": 100.0, "debt": 300.0, "equity": 800.0, "cash": 100.0,
                          "net_income": 50.0, "shares": 10.0}], date(2021, 6, 1), price=60.0)
    assert m == {"croci": 0.1, "pe": 12.0, "growth": 0}                                     # 100 / (300 + 800 - 100); 60 x 10 / 50
    closes, funds = _bt_universe()
    d = date(2023, 1, 3)
    base = qvm.select_at(d, closes, funds)
    poisoned = {t: [x if x[0] < d else (x[0], x[1] * (50 if int(t[1:]) % 2 else 0.02)) for x in c] for t, c in closes.items()}
    future_books = {t: r + [{"fy_end": date(2022, 12, 31), "fcf": 9e12, "debt": 1.0, "equity": 1.0, "cash": 0.0,
                             "net_income": 1e12, "shares": 1.0}] for t, r in funds.items()}
    assert qvm.select_at(d, poisoned, future_books) == base                                 # nothing dated >= D moves the picks
    assert base["picked"] and len(base["picked"]) <= 25 and base["gates"]["croci_top25"] and base["gates"]["pe_le_28"]
    res = qvm.backtest(closes, funds, date(2024, 6, 28), friction=lambda t: 0.15)
    assert [y["date"] for y in res["years"]] == ["2021-01-04", "2022-01-03", "2023-01-02", "2024-01-02"]
    assert all(y["until"] > y["date"] for y in res["years"]) and res["rebalance"] == "annual"
    for k in ("cagr_pct", "max_drawdown_pct", "sortino", "vs_equal_weight_pct"):
        assert isinstance(res[k], float), k
    assert res["max_drawdown_pct"] <= 0 and res["vs_equal_weight_pct"] == round(res["cagr_pct"] - res["benchmark"]["cagr_pct"], 2)
    assert res["years"][0]["cost_pct"] == round(len(res["years"][0]["holdings"]) * 0.04 * 0.15, 3)   # friction on buys only


def test_revision_breadth_flags_75pct_with_3_up_1_down_above_the_50_day_and_no_chase():
    from scanner.quant import revisions as rv
    up = _series(80, drift=0.001)
    rev = lambda u, dn, period="0y": {period: {"upLast30days": u, "downLast30days": dn, "upLast7days": 1, "downLast7Days": 0}}
    assert rv.breadth(3, 1) == 75.0 and rv.breadth(0, 0) is None
    hit = rv.evaluate(rev(3, 1), up)
    assert hit["status"] == "HIT" and hit["breadth_pct"] == 75.0 and hit["period"] == "0y"
    assert rv.evaluate(rev(2, 0), up)["reason"] == "2 up revisions < 3"                     # 100% breadth, too few analysts
    assert rv.evaluate(rev(5, 2), up)["reason"] == "breadth 71% < 75%; 2 down revisions > 1"
    assert rv.evaluate(rev(4, 0), _series(80, drift=-0.002))["reason"] == "close not above its 50-day average"
    assert "30-day run-up" in rv.evaluate(rev(4, 0), _series(80, drift=0.008))["reason"]   # already ran > +15%
    assert rv.evaluate({"0y": {"upLast30days": 0, "downLast30days": 0}, **rev(3, 0, "+1q")}, up)["period"] == "+1q"
    assert rv.evaluate(None, up)["status"] == "DATA_MISSING" and rv.evaluate(rev(3, 0), up[:20])["status"] == "DATA_MISSING"


def test_revisions_run_logs_once_never_pushes_and_confluence_holds_it_for_the_digest(tmp_path):
    from scanner.quant import revisions as rv
    now = datetime(2026, 12, 18, 21, 40, tzinfo=timezone.utc)
    revs = {"AAA": {"0y": {"upLast30days": 4, "downLast30days": 0}}, "BBB": {"0y": {"upLast30days": 1, "downLast30days": 3}}}
    kw = dict(data_dir=tmp_path, universe=["AAA", "BBB", "CCC"], revisions_fn=revs.get,
              closes_fn=lambda ts: {t: _series(80, drift=0.001, day=now.date()) for t in ts})
    out = rv.run(now=now, **kw)
    assert out["summary"]["new"] == ["AAA"] and out["summary"]["data_missing"] == 1
    assert rv.run(now=now + timedelta(days=1), **kw)["summary"]["new"] == []               # once per ticker per 30 days
    led = list(csv.DictReader(open(tmp_path / rv.LEDGER, encoding="utf-8")))
    assert [(r["ticker"], r["type"], r["breadth_pct"], r["alerted"]) for r in led] == [("AAA", "REVISION_MOMENTUM", "100.0", "False")]
    assert rv.digest_line(tmp_path, now.date()) == "Revision momentum today (1): AAA 100% (4↑/0↓)"
    (tmp_path / "insider_ledger.csv").write_text(csvlog.render(["date", "ticker", "type", "insider_count", "total_usd"],
        [{"date": "2026-12-17", "ticker": "AAA", "type": "INSIDER_CLUSTER", "insider_count": 3, "total_usd": 900000}]), encoding="utf-8")
    sent = []
    res = confluence.run(now=now, data_dir=tmp_path, cfg={}, send=lambda t, b: sent.append(t) or 1, earnings_fn=lambda t, n: None)
    assert res["summary"]["new"] == ["AAA:INSIDER_CLUSTER+REVISIONS"] and sent == []         # PRE_JUMP_PAIR, held: no push
    row = list(csv.DictReader(open(tmp_path / "confluence_ledger.csv", encoding="utf-8")))[0]
    assert row["label"] == "PRE_JUMP_PAIR" and row["alerted"] == "False" and "REVISIONS: 4 up / 0 down" in row["summary"]
    assert confluence._of(["PEAD", "REVISIONS"]) == 8 and confluence.label(["PEAD", "REVISIONS"]) == "2/8"


def test_pair_radar_flags_abs_z_at_least_2_2_with_correlation_0_70_watch_only(tmp_path):
    from scanner.quant import pairs
    day0 = date(2026, 9, 1)
    wob = [0.01 * math.sin(i * 1.3) + 0.006 * math.cos(i * 0.4) for i in range(70)]
    b = [(day0 + timedelta(days=i), 100 * math.prod(1 + w for w in wob[:i + 1])) for i in range(70)]
    a_in = [(d, c * (1 + 0.002 * math.sin(i))) for i, (d, c) in enumerate(b)]
    a_out = a_in[:-1] + [(a_in[-1][0], a_in[-1][1] * 1.06)]                                 # A jumps 6% against B today
    s = pairs.stats(a_out, b)
    assert s["z"] >= 2.2 and s["corr"] >= 0.70 and s["sessions"] == 60
    r = pairs.classify("A", "B", s)
    assert r["status"] == "DIVERGENCE" and (r["long"], r["short"]) == ("B", "A")             # A rich: short A, long B
    assert pairs.classify("A", "B", {**s, "z": -2.3})["long"] == "A"
    assert pairs.classify("A", "B", {**s, "z": 2.19})["status"] == "IN_RANGE"
    assert pairs.classify("A", "B", {**s, "corr": 0.69})["status"] == "LOW_CORRELATION"
    assert pairs.stats(a_out[:40], b) is None and pairs.classify("A", "B", None)["status"] == "DATA_MISSING"
    assert len(pairs.PAIRS) in range(12, 16) and ("KO", "PEP") in pairs.PAIRS and ("SHEL.L", "BP.L") in pairs.PAIRS
    out = pairs.run(now=datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc), data_dir=tmp_path, pairs=[("A", "B")],
                    closes_fn=lambda ts: {"A": a_out, "B": b})
    doc = json.loads((tmp_path / pairs.FILE).read_text(encoding="utf-8"))
    assert out["written"] == [pairs.FILE] and doc["divergences"][0]["first_flagged"] == "2026-12-20"
    assert sorted(p.name for p in tmp_path.iterdir()) == [pairs.FILE]                         # no ledger, no state: watch-only
    pairs.run(now=datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc), data_dir=tmp_path, pairs=[("A", "B")],
              closes_fn=lambda ts: {"A": a_out, "B": b})
    assert json.loads((tmp_path / pairs.FILE).read_text(encoding="utf-8"))["divergences"][0]["first_flagged"] == "2026-12-20"


def test_quarter_kelly_atr_sizing_by_verdict():
    from scanner.quant import position_sizer as ps
    bars = [(date(2026, 11, 1) + timedelta(days=i), 100, 102, 98, 100) for i in range(21)]   # TR = 4 -> ATR 4%
    assert ps.atr_pct(bars) == 0.04 and ps.atr_pct(bars[:20]) is None
    assert ps.vol_size(0.04) == 2500.0 and ps.vol_size(0.10) == 1250.0                      # 250 / (2 x 4%) = 3,125 -> cap
    proven = {"verdict": "PROVEN EDGE", "scored": 10, "wins": 6, "avg_win_pct": 4.0, "avg_loss_pct": -2.0}
    assert ps.kelly(proven) == 0.4                                                           # 0.6 - 0.4 / 2
    # high conviction (Task P+Q): quarter-Kelly clamped to £4,000-£6,000, cut to £500 / (2 x ATR) when volatile
    assert ps.size(proven, 0.02)["gbp"] == 5000.0                                            # 0.25 x 0.4 x 50k = 5,000
    assert ps.size(proven, 0.10)["gbp"] == 2500.0                                            # 10% ATR: 500 / 0.2
    assert ps.size({**proven, "wins": 4}, 0.02)["gbp"] == 4000.0 and ps.kelly({**proven, "wins": 4}) == 0.1  # floor
    assert ps.size({**proven, "scored": 10, "wins": 9, "avg_win_pct": 9.0, "avg_loss_pct": -1.0}, 0.01)["gbp"] == 6000.0  # cap
    assert ps.size({**proven, "wins": 4, "avg_win_pct": 1.0}, 0.10)["gbp"] == 0.0             # negative Kelly: no position
    assert ps.size({"verdict": "TESTING"}, 0.02, engine="CONFLUENCE")["gbp"] == 4000.0        # a confluence: concentrated too
    assert ps.size({"verdict": "TESTING"}, 0.04)["gbp"] == 500.0                              # 2,500 -> test band top
    assert ps.size({"verdict": "TESTING"}, 0.60)["gbp"] == 250.0                              # 208 -> test band floor
    assert ps.size({"verdict": "NO EDGE"}, 0.04)["gbp"] == 0.0 and ps.size(None, 0.05)["gbp"] == 500.0
    assert ps.size({"verdict": "TESTING"}, None)["gbp"] == 250.0                              # never blank: band floor


def test_drawdown_circuit_breaker_halves_at_minus_5_and_resets_above_minus_2_5(tmp_path):
    from scanner.quant import position_sizer as ps
    assert ps.breaker([0, 1000, -1400])["active"] is False                                    # -4.7% from the £51k peak
    b = ps.breaker([0, 1000, -1600])
    assert b["active"] and b["multiplier"] == 0.5 and b["drawdown_pct"] == -5.1 and b["peak_gbp"] == 51000
    assert ps.breaker([0, 1000, -1600, -300])["active"] is True                               # -2.55%: still halved
    assert ps.breaker([0, 1000, -1600, -200])["active"] is False                              # -2.35%: recovered
    assert ps.size({"verdict": "TESTING"}, 0.04, b["multiplier"])["gbp"] == 250.0              # £500 x 0.5
    stake = lambda r: csvlog.render(["date", "ticker", "type", "ret_5d_pct", "ret_20d_pct"], r)
    (tmp_path / "pead_ledger.csv").write_text(stake(
        [{"date": f"2026-11-{d:02d}", "ticker": f"L{d}", "type": "PEAD_BREAKOUT", "ret_5d_pct": -60.0} for d in range(1, 6)]), encoding="utf-8")
    (tmp_path / "open_trades.json").write_text(json.dumps({"totals": {"pnl_gbp": -10.0},
        "trades": [{"engine": "PEAD", "ticker": "NEW", "date": "2026-12-17"}]}), encoding="utf-8")
    curve = ps.equity_curve(tmp_path)
    assert len(curve) == 6 and round(curve[-1], 2) == round(5 * 1000 * -60.15 / 100 - 10, 2)  # -£3,017.50: below -5%
    out = ps.run(now=datetime(2026, 12, 18, 22, 50, tzinfo=timezone.utc), data_dir=tmp_path,
                 regime_doc={}, bars_fn=lambda ts: {t: [(date(2026, 11, 1) + timedelta(days=i), 100, 102, 98, 100) for i in range(21)] for t in ts}, verdicts_fn=lambda d: [{"engine": "PEAD", "verdict": "TESTING"}])
    doc = out["doc"]
    assert doc["breaker"]["active"] and [s["ticker"] for s in doc["signals"]] == ["NEW"]
    assert doc["by_ticker"]["NEW"]["gbp"] == 250.0 and "drawdown breaker" in doc["by_ticker"]["NEW"]["basis"]
    assert json.loads((tmp_path / ps.FILE).read_text(encoding="utf-8"))["breaker"]["multiplier"] == 0.5


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_dashboard_quant_views_and_signal_sizes():
    doc = {"signals": [{"ticker": "AAA", "engine": "OPTIONS_SWEEP", "gbp": 500, "verdict": "TESTING", "basis": "b", "atr_pct": 2.1}],
           "by_ticker": {"AAA": {"gbp": 500}, "BBB": {"gbp": 0, "verdict": "NO EDGE"}}, "breaker": {"active": True, "drawdown_pct": -5.2,
           "equity_gbp": 47400, "multiplier": 0.5}}
    got = _js("""({ a: C.sizeFor(D.s, 'AAA', 'OPTIONS'), b: C.sizeFor(D.s, 'BBB', 'PEAD').gbp, n: C.sizeFor(D.s, 'ZZZ', 'PEAD'),
                    k: C.breakerView(D.s), p: C.pairsView(D.p).divergences, bt: C.backtestView(D.b).cagr, r: C.revisionsView(D.r).hits })""",
              {"s": doc, "p": {"pairs": [{"pair": "KO / PEP", "z": 2.4, "corr": 0.8, "divergence": True, "long": "PEP", "short": "KO"},
                                         {"pair": "V / MA", "z": 0.3, "divergence": False}]},
               "b": {"cagr_pct": 14.2, "benchmark": {"cagr_pct": 9.1}}, "r": {"last_run": {"top": [{"ticker": "AAA", "breadth_pct": 80}]}}})
    assert got["a"] == {"gbp": 500, "verdict": "TESTING", "basis": "b", "atr": 2.1} and got["b"] == 0 and got["n"] is None
    assert got["k"] == {"active": True, "dd": -5.2, "equity": 47400, "mult": 0.5} and got["bt"] == 14.2
    assert [d["pair"] for d in got["p"]] == ["KO / PEP"] and got["r"][0]["breadth"] == 80


# ---------------------------------------------------------------- Task P: multi-sector QVM universe + sector cap
FROZEN = ("paper_ledger.csv", "insider_ledger.csv", "uk_rns_ledger.csv", "options_ledger.csv", "pead_ledger.csv",
          "confluence_ledger.csv")


def test_qvm_universe_is_multi_sector_and_separate_from_the_consumer_universe():
    from scanner.quant import universe as qu
    cs = qu.companies()
    ts = [c["ticker"] for c in cs]
    assert 400 <= len(cs) <= 520 and len(set(ts)) == len(ts)
    counts = {s: sum(c["sector"] == s for c in cs) for s in qu.SECTORS}
    assert all(counts[s] >= 10 for s in qu.SECTORS), counts                   # all eleven GICS sectors, none token
    assert {c["sector"] for c in cs} <= set(qu.SECTORS) and max(counts.values()) < 0.25 * len(cs)
    assert {"AAPL", "JPM", "XOM", "NEE", "BRK-B", "SHEL.L", "AZN.L", "HSBA.L"} <= set(ts)
    assert sum(t.endswith(".L") for t in ts) >= 80 and {c["index"] for c in cs} == {"S&P 500", "FTSE 100"}
    assert qu.yahoo_us("BRK.B") == "BRK-B" and qu.yahoo_uk("RR.") == "RR.L" and qu.yahoo_uk("BT.A") == "BT-A.L"
    from scanner import config
    assert len(config.universe()) >= 250                                         # consumer universe.yaml untouched


def test_qvm_sector_cap_holds_any_sector_to_4_even_when_the_top_10_share_one():
    cands = [{"ticker": f"TECH{i}", "qvm_score": 99.0 - i, "sector": "Information Technology"} for i in range(10)]
    cands += [{"ticker": f"OTH{i}", "qvm_score": 60.0 - i, "sector": s} for i, s in enumerate(
        ["Health Care", "Financials", "Energy", "Utilities", "Materials", "Industrials", "Consumer Staples", "Real Estate"])]
    picked, rejected, used = qvm.build_portfolio(cands, lambda a, b: 0.10, n=25)
    tech = [p["ticker"] for p in picked if p["sector"] == "Information Technology"]
    assert tech == ["TECH0", "TECH1", "TECH2", "TECH3"] and len(picked) == 12          # best four, then the other sectors
    assert max(sum(p["sector"] == s for p in picked) for s in {p["sector"] for p in picked}) <= qvm.MAX_PER_SECTOR == 4
    assert {r["ticker"] for r in rejected} == {f"TECH{i}" for i in range(4, 10)}
    assert rejected[0]["reason"] == "sector cap: 4 Information Technology already held"
    assert len(qvm.build_portfolio([{**c, "sector": None} for c in cands], lambda a, b: 0.10, n=25)[0]) == 18   # no sector: uncapped
    bare = [{"ticker": c["ticker"], "qvm_score": c["qvm_score"]} for c in cands]              # sector from the universe map
    sec = {c["ticker"]: c["sector"] for c in cands}
    assert len([p for p in qvm.build_portfolio(bare, lambda a, b: 0.1, sector_fn=sec.get)[0] if p["ticker"].startswith("TECH")]) == 4
    closes, funds = _bt_universe()
    sel = qvm.select_at(date(2023, 1, 3), closes, funds, sectors={t: "Financials" for t in closes})
    assert len(sel["picked"]) == 4 and sel["sectors"] == {"Financials": 4}                  # the backtest is capped too


def test_frozen_30_day_ledgers_have_zero_diff():
    import shutil
    import subprocess
    git = shutil.which("git")
    if not git or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    paths = [f"data/{f}" for f in FROZEN]
    out = subprocess.run([git, "diff", "--name-only", "HEAD", "--", *paths], cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == "", out.stdout
    for mod in ("qvm_portfolio", "revisions", "pairs", "position_sizer", "universe", "regime"):   # no quant engine writes them
        for line in (ROOT / "scanner" / "quant" / f"{mod}.py").read_text(encoding="utf-8").splitlines():
            if "atomic_write_text" in line or "write_text" in line or ".open(" in line:
                assert not any(f in line for f in FROZEN), (mod, line)
    watchdog = (ROOT / "scanner" / "watchdog.py").read_text(encoding="utf-8")
    assert all(f in watchdog for f in FROZEN)                                          # its never-touch list



# ---------------------------------------------------------------- Task P+Q / R: regime, exits, quarantine, watchdog
def _trend(n, start=100.0, step=0.0, last=None):
    xs = [start + step * i for i in range(n)]
    if last is not None:
        xs[-1] = last
    return xs


def test_regime_spy_ftse_multipliers_and_bear_leader_mode():
    from scanner.quant import regime as rg
    assert rg.benchmark("AAPL") == "SPY" and rg.benchmark("NXT.L") == "^FTSE" and rg.UK_FALLBACK == "ISF.L"
    bull = rg.classify(_trend(250, step=0.5))                                    # rising: above 50d and 200d
    caution = rg.classify(_trend(250, step=0.5, last=200.0))                     # dips under the 50d (~211), over the 200d (~175)
    bear = rg.classify(_trend(250, step=0.5, last=150.0))                        # under the 200d
    assert (bull["regime"], caution["regime"], bear["regime"]) == ("BULL", "CAUTION", "BEAR")
    assert rg.classify(_trend(199)) is None and rg.MULT == {"BULL": 1.0, "CAUTION": 0.5, "BEAR": 0.25}
    assert rg.gate("BULL", "TESTING", "WIDENET") == (1.0, None) and rg.gate(None, "TESTING", "X") == (1.0, None)
    assert rg.gate("CAUTION", "TESTING", "WIDENET")[0] == 0.0                    # single-source TESTING blocked
    assert rg.gate("CAUTION", "PROVEN EDGE", "COMMERCE") == (0.5, None) and rg.gate("CAUTION", "TESTING", "CONFLUENCE") == (0.5, None)
    # Task R: BEAR = 0.25x only for PROVEN EDGE / CONFLUENCE stocks above their own 200d MA
    assert rg.gate("BEAR", "PROVEN EDGE", "COMMERCE", above_own_200d=True) == (0.25, None)
    assert rg.gate("BEAR", "TESTING", "CONFLUENCE", sources=2, above_own_200d=True) == (0.25, None)
    assert rg.gate("BEAR", "PROVEN EDGE", "COMMERCE", above_own_200d=False)[0] == 0.0
    assert rg.gate("BEAR", "PROVEN EDGE", "COMMERCE", above_own_200d=None)[0] == 0.0   # unknown = not a leader
    assert rg.gate("BEAR", "TESTING", "WIDENET", above_own_200d=True)[0] == 0.0
    assert all(rg.gate(r, "TESTING", "PAIRS") == (1.0, None) for r in ("BULL", "CAUTION", "BEAR"))   # market-neutral
    assert rg.stop_max_pct("BEAR") == 5.0 and rg.stop_max_pct("BULL") == 6.5 and rg.stop_max_pct(None) == 6.5
    closes = {"SPY": _trend(250, step=0.5, last=150.0), "^FTSE": [], "ISF.L": _trend(250, step=0.5)}
    doc = rg.current(lambda s: closes[s])
    assert doc["US"]["regime"] == "BEAR" and doc["UK"]["regime"] == "BULL" and doc["UK"]["benchmark"] == "ISF.L"
    assert rg.for_ticker(doc, "TSCO.L") == "BULL" and rg.for_ticker(doc, "AAPL") == "BEAR"


def _bars_path(closes, lows=None, start=date(2026, 11, 2)):
    out = []
    for i, c in enumerate(closes):
        lo = (lows or {}).get(i, c * 0.995)
        out.append((start + timedelta(days=i), c, c * 1.005, lo, c))
    return out


def test_exit_engine_hard_stop_breakeven_and_trailing_profit_lock():
    sc = scorecard
    # hard stop: 2 x ATR(14) but never more than 6.5% below (BEAR: 5.0%)
    e = sc.exit_path(100.0, _bars_path([99, 97], lows={1: 93.0}), atr=5.0, friction_pct=0.15)
    assert e["status"] == "stopped" and e["stop"] == 93.5 and e["exit_price"] == 93.5 and e["stage"] == "HARD"
    assert sc.exit_path(100.0, _bars_path([99]), atr=1.0, friction_pct=0.15)["stop"] == 98.0     # 2 x ATR tighter
    assert sc.exit_path(100.0, _bars_path([99]), atr=5.0, friction_pct=0.15, max_loss_pct=5.0)["stop"] == 95.0
    gap = sc.exit_path(100.0, [(date(2026, 11, 2), 90.0, 91.0, 89.0, 90.5)], atr=5.0, friction_pct=0.15)
    assert gap["exit_price"] == 90.0                                                           # gapped through: the open
    # +5%: breakeven lock at entry + 0.25% + friction; a later dip exits at a profit, not a loss
    be = sc.exit_path(100.0, _bars_path([103, 105.5, 104]) + [(date(2026, 11, 5), 101.0, 101.5, 100.0, 100.5)], atr=2.0, friction_pct=0.15)
    assert be["status"] == "stopped" and be["stage"] == "BREAKEVEN" and be["exit_price"] == 100.4
    # +10%: trail 4% under the highest close, ratchets up only
    tr = sc.exit_path(100.0, _bars_path([106, 111, 115, 113, 112]), atr=2.0, friction_pct=0.15)
    assert tr["status"] == "open" and tr["stage"] == "TRAIL" and tr["high_close"] == 115 and tr["stop"] == 110.4
    hit = sc.exit_path(100.0, _bars_path([106, 111, 115]) + [(date(2026, 11, 5), 112.0, 112.5, 109.5, 110.0)], atr=2.0,
                       friction_pct=0.15)
    assert hit["status"] == "stopped" and hit["exit_price"] == 110.4 and hit["stage"] == "TRAIL"
    # ATR(14) from true ranges
    bars = [(date(2026, 11, 1) + timedelta(days=i), 100, 102, 98, 100) for i in range(20)]
    assert sc.atr_at(bars, 19) == 4.0 and sc.atr_at(bars, 0) is None
    sm = sc.exit_summary([{"held_ret_pct": -12.0, "managed_ret_pct": -6.65, "stopped": True},
                          {"held_ret_pct": 3.0, "managed_ret_pct": 3.0, "stopped": False}])
    assert sm["trades"] == 2 and sm["stopped"] == 1 and sm["saved_gbp"] == 53.5


def test_auto_quarantine_and_concentrated_high_conviction_sizing():
    from scanner.quant import position_sizer as ps
    widenet = {"engine": "WIDENET", "verdict": "TESTING", "scored": 9, "wins": 3, "avg_win_pct": 2.0, "avg_loss_pct": -3.0,
               "expectancy_pct": -1.33}
    options = {**widenet, "engine": "OPTIONS_SWEEP", "scored": 8, "expectancy_pct": -0.01}
    commerce = {"engine": "COMMERCE", "verdict": "PROVEN EDGE", "scored": 12, "wins": 7, "avg_win_pct": 7.0,
                "avg_loss_pct": -3.0, "expectancy_pct": 2.90}
    assert ps.quarantined(widenet) and ps.quarantined(options)
    assert not ps.quarantined({**widenet, "scored": 7}) and not ps.quarantined(commerce)
    q = ps.size(widenet, 0.02, regime="BULL", engine="WIDENET")
    assert q["gbp"] == 0.0 and q["quarantined"] and q["basis"].startswith("QUARANTINED — watch-only")
    hi = ps.size(commerce, 0.02, regime="BULL", engine="COMMERCE")
    assert 4000.0 <= hi["gbp"] <= 6000.0 and "PROVEN EDGE" in hi["basis"]                    # 8-12% of £50k
    assert ps.size(commerce, 0.02, regime="CAUTION", engine="COMMERCE")["gbp"] == round(hi["gbp"] * 0.5, 2)
    assert ps.size(commerce, 0.02, regime="BEAR", engine="COMMERCE", above_own_200d=True)["gbp"] == round(hi["gbp"] * 0.25, 2)
    assert ps.size(commerce, 0.02, regime="BEAR", engine="COMMERCE", above_own_200d=False)["gbp"] == 0.0
    assert ps.size({"verdict": "TESTING"}, 0.04, regime="CAUTION", engine="INSIDER")["gbp"] == 0.0
    assert ps.size({"verdict": "TESTING"}, None, regime="BULL", engine="INSIDER")["gbp"] == 250.0   # never blank
    bars = [(date(2026, 1, 1) + timedelta(days=i), 1, 1, 1, 100 + i * 0.1) for i in range(210)]
    assert ps.above_200d(bars) is True and ps.above_200d(bars[:150]) is None


def test_sizer_writes_a_gbp_size_into_every_open_trade(tmp_path):
    from scanner.quant import position_sizer as ps
    (tmp_path / "open_trades.json").write_text(json.dumps({"trades": [
        {"engine": "COMMERCE", "ticker": "CROX", "date": "2026-12-20"},
        {"engine": "INSIDER", "ticker": "TSCO.L", "date": "2026-12-19"}]}), encoding="utf-8")
    vs = [{"engine": "COMMERCE", "verdict": "PROVEN EDGE", "scored": 12, "wins": 7, "avg_win_pct": 7.0, "avg_loss_pct": -3.0,
           "expectancy_pct": 2.9}, {"engine": "INSIDER", "verdict": "TESTING", "scored": 2}]
    out = ps.run(now=datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc), data_dir=tmp_path, verdicts_fn=lambda d: vs,
                 regime_doc={"US": {"regime": "BULL"}, "UK": {"regime": "BULL"}}, bars_fn=lambda ts: {})
    trades = json.loads((tmp_path / "open_trades.json").read_text(encoding="utf-8"))["trades"]
    assert all(isinstance(t["size_gbp"], float) for t in trades) and "open_trades.json" in out["written"]
    assert trades[0]["size_gbp"] == 5060.0 and trades[1]["size_gbp"] == 250.0              # Kelly 0.405 x 0.25 x 50k; test-band floor
    assert out["doc"]["defaults"]["US"]["COMMERCE"] == 5060.0 and out["doc"]["quarantined"] == []
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "t.size_gbp != null" in html and "engine default" in (ROOT / "assets" / "catalysts.js").read_text(encoding="utf-8")


def test_widenet_stoplist_rejects_next_james_bond_for_nxt_l():
    r = wide_net.Resolver([{"ticker": "NXT.L", "name": "Next", "brands": ["Next"]}], [])
    assert r.find("Who will perform the next James Bond Song?") == set()
    assert r.find("the next big thing in retail") == set()
    assert r.find("Next plc profit warning?") == {"NXT.L"} and r.find("Next (NXT.L) raises guidance") == {"NXT.L"}
    assert r.find("Will $NXT beat?") == {"NXT.L"}
    assert {"next", "all", "now", "gap", "best", "true", "play", "love", "cash", "fast", "real", "open", "post", "big",
            "one", "two", "five"} <= set(wide_net.COMMON_TICKER_WORDS)
    rows = csvlog.read(DATA_DIR / "widenet_ledger.csv")[1]
    assert not [x for x in rows if x.get("ticker") == "NXT.L" and "Bond" in json.dumps(x)]   # the bad row is gone


def test_near_miss_shows_the_exact_trend_gate_and_squeeze_tension_blockers():
    res = [{"ticker": "AAA", "type": "INSIDER_CLUSTER", "status": NO_SIGNAL,
            "reason": "trend gate: close 10.0 < 50d 11.0, 30d -4.0%: buying into a downtrend"},
           {"ticker": "BBB", "type": "INSIDER_SINGLE_LARGE", "status": NO_SIGNAL, "reason": "squeeze-tension tag: blocked"}]
    near = {x["ticker"]: x["detail"] for x in heartbeat.insider_near(res)}
    assert near["AAA"].startswith("Blocked by Trend Gate") and "close 10.0 < 50d 11.0, 30d -4.0%" in near["AAA"]
    assert near["BBB"].startswith("Blocked by Squeeze-Tension tag")


def test_watchdog_repairs_corrupt_json_prunes_rows_and_rotates_runs(tmp_path):
    from scanner import watchdog as wd
    d = tmp_path
    (d / "heartbeat.json").write_text("{not json", encoding="utf-8")
    (d / "insider_state.json").write_text("[1, 2", encoding="utf-8")
    (d / "insider_ledger.csv").write_text("date,ticker,type\n2026-12-20,AAA,INSIDER_CLUSTER\n", encoding="utf-8")
    frozen_before = (d / "insider_ledger.csv").read_bytes()
    (d / "widenet_ledger.csv").write_text("date,ticker,type,entry_price\n2026-12-20,X,W,10\n2026-12-20,X,W,10\n"
                                          "2026-12-21,Y,W,nan\n2026-12-21,Z,W,0\n2026-12-22,Q,W,\n", encoding="utf-8")
    (d / "runs").mkdir()
    for n in ("2026-12-01.json", "2026-12-07T1609.json", "2026-12-08.json", "2026-12-22.json"):
        (d / "runs" / n).write_text("{}", encoding="utf-8")
    sent = []
    now = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)
    out = wd.run(now=now, data_dir=d, recover_fn=lambda c: True, send=lambda *a: sent.append(a))["summary"]
    assert json.loads((d / "heartbeat.json").read_text(encoding="utf-8")) == {"engines": {}}
    st = json.loads((d / "insider_state.json").read_text(encoding="utf-8"))
    assert st["alerted"] == {"INSIDER_CLUSTER:AAA": "2026-12-20"}                           # rebuilt from its ledger
    assert (d / "insider_ledger.csv").read_bytes() == frozen_before                        # frozen: never written
    assert {"heartbeat.json (corrupt)", "insider_state.json (corrupt)", "open_trades.json (missing)"} <= set(out["repaired"])
    kept = csvlog.read(d / "widenet_ledger.csv")[1]
    assert [r["ticker"] for r in kept] == ["X", "Q"] and out["pruned"]["widenet_ledger.csv"] == {"duplicates": 1, "bad_prices": 2}
    assert sorted(p.name for p in (d / "runs").iterdir()) == ["2026-12-08.json", "2026-12-22.json"]   # > 14 days pruned
    assert out["runs_rotated"] == 2 and not sent                                            # first failing day: silent


def test_watchdog_stale_engines_get_one_recovery_and_alert_only_on_day_two(tmp_path):
    from scanner import watchdog as wd
    mon = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)
    fresh = (mon - timedelta(hours=3)).isoformat()
    hb = {"engines": {e: {"run_utc": fresh} for e in wd.WEEKDAY_ENGINES}}
    hb["engines"]["UK_RNS"]["run_utc"] = (mon - timedelta(hours=30)).isoformat()          # Sunday 17:00 -> Mon 23:00 = 23 wk h
    assert wd.stale_engines(hb, mon) == []                                                 # weekend hours do not count
    hb["engines"]["UK_RNS"]["run_utc"] = (mon - timedelta(days=4)).isoformat()
    del hb["engines"]["WIDENET"]
    assert wd.stale_engines(hb, mon) == ["UK_RNS", "WIDENET"]
    assert wd.stale_engines(hb, datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)) == []  # Saturday: nothing stale
    assert wd.weekday_hours(datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc), mon) == 24.0
    (tmp_path / "heartbeat.json").write_text(json.dumps(hb), encoding="utf-8")
    ran, sent = [], []
    r1 = wd.run(now=mon, data_dir=tmp_path, recover_fn=lambda c: ran.append(c) or False, send=lambda *a: sent.append(a))
    assert sorted(ran) == ["watch-rns", "watch-widenet"] and not sent and r1["alert"] is None   # day 1: recover, silent
    r2 = wd.run(now=mon + timedelta(days=1), data_dir=tmp_path, recover_fn=lambda c: ran.append(c) or False,
                send=lambda *a: sent.append(a))
    assert len(sent) == 1 and sent[0][0].startswith("[WATCHDOG ALERT]") and "UK_RNS: failing 2 days" in sent[0][1]
    wd.run(now=mon + timedelta(days=1, hours=-1), data_dir=tmp_path, recover_fn=lambda c: False, send=lambda *a: sent.append(a))
    assert len(sent) == 1                                                                   # once a day at most
    assert "NTFY_TOPIC" not in (ROOT / "scanner" / "watchdog.py").read_text(encoding="utf-8")
    assert wd.runs_to_prune(["2026-12-07.json", "2026-12-08T0101.json", "notes.txt"], date(2026, 12, 22)) == ["2026-12-07.json"]
    assert wd.bad_price("nan") and wd.bad_price("0") and wd.bad_price("-1") and not wd.bad_price("") and not wd.bad_price("3.2")


def test_qvm_backtest_has_no_regime_guard_and_one_out_of_sample_refinement():
    import inspect
    closes, funds = _bt_universe()
    end = date(2024, 6, 28)
    assert "bench" not in inspect.signature(qvm.backtest).parameters and not hasattr(qvm, "guard_mult")
    src = inspect.getsource(qvm)
    bt_src = src.split("def run_backtest")[1].split("def complete")[0]
    assert "rg." not in bt_src and "US_BENCH" not in bt_src and "guard_mult" not in src                  # no timing switch
    plain = qvm.backtest(closes, funds, end, friction=lambda t: 0.15)
    assert plain["regime_guard"] is False and "Adj Close" in plain["prices"]
    assert all("avg_exposure_pct" not in y for y in plain["years"])                            # always fully invested
    q = qvm.backtest(closes, funds, end, friction=lambda t: 0.15, rebalance="quarterly")
    assert [y["date"] for y in q["years"]][:5] == ["2021-01-04", "2021-04-01", "2021-07-01", "2021-10-01", "2022-01-03"]
    t15 = qvm.backtest(closes, funds, end, friction=lambda t: 0.15, n=15)
    assert all(len(y["holdings"]) <= 15 for y in t15["years"]) and t15["holdings_n"] == 15
    assert set(plain["periods"]) == {"train_2021_2023", "test_2024_2026"}
    calls = []
    good = {"cagr_pct": 20.0, "max_drawdown_pct": -10.0}
    assert qvm.refine(good, lambda r, n: calls.append((r, n)))["triggered"] is False and calls == []
    ref = qvm.refine(plain, lambda r, n: calls.append((r, n)) or qvm.backtest(closes, funds, end, friction=lambda t: 0.15,
                                                                               rebalance=r, n=n))
    assert ref["triggered"] and len(calls) == 1 and calls[0] in (("quarterly", 25), ("annual", 15))   # ONE structural change
    assert ref["adopted"] == (ref["candidate"] if all(ref["checks"].values()) else "baseline")
    assert qvm.complete({"universe": 494, "priced": 480, "with_statements": 470})
    assert not qvm.complete({"universe": 494, "priced": 413, "with_statements": 0})       # the throttled CI run
    assert not qvm.complete({})


def test_qvm_hard_stability_gate_sortino_and_1y_drawdown():
    assert qvm.SORTINO_MIN == 0.50 and qvm.MAX_DD_1Y_MIN_PCT == -35.0
    assert qvm.stability_fails(0.9, -20.0) == []
    assert qvm.stability_fails(0.49, -20.0) == ["3Y Sortino < 0.50"]
    assert qvm.stability_fails(1.2, -36.0) == ["1Y max drawdown worse than -35%"]              # a TSLA-style flyer
    assert qvm.stability_fails(None, None) == ["no 3Y Sortino (under 2 years of history)", "no 1Y drawdown history"]
    crash = [(date(2025, 1, 1) + timedelta(days=i), 100.0 + i if i < 150 else 250.0 - (i - 150) * 1.2) for i in range(300)]
    assert qvm.max_drawdown_pct(crash) == round((crash[-1][1] / 250.0 - 1) * 100, 2) < -35     # 250 peak -> 71.2
    assert qvm.max_drawdown_pct(crash[:40]) is None
    # a flyer with the best momentum but a -40% swing in its last year never qualifies, in the live scorer and the backtest
    calm = _series(800, drift=0.001, wobble=lambda i: 0.004 if i % 2 else -0.004)
    flyer = _series(800, drift=0.002, wobble=lambda i: 0.06 if (i // 40) % 2 else -0.05)
    assert qvm.max_drawdown_pct(flyer) < -35
    info = {"freeCashflow": 2e9, "totalDebt": 1e9, "totalCash": 0.5e9, "bookValue": 10.0, "sharesOutstanding": 1e9,
            "forwardPE": 15.0, "trailingPE": 18.0}
    rows = {r["ticker"]: r for r in qvm.score_universe({"CALM": {"closes": calm, "info": info, "surprise": True},
                                                        "FLY": {"closes": flyer, "info": {**info, "freeCashflow": 3e9},
                                                                "surprise": True}})}   # FLY has the better CROCI
    assert not qvm.stability_fails(rows["CALM"]["sortino_3y"], rows["CALM"]["max_dd_1y_pct"])
    assert rows["FLY"]["gates_failed"] == ["1Y max drawdown worse than -35%"] and rows["FLY"]["max_dd_1y_pct"] < -35
    assert rows["FLY"]["sortino_3y"] > 0.5 and not rows["FLY"]["qualified"]                   # top CROCI, great Sortino: still out
    sel = qvm.select_at(date(2026, 12, 19), {"CALM": calm, "FLY": flyer}, {})
    assert sel["picked"] == ["CALM"] and sel["gates"]["sortino_ge_0_5_and_dd_1y_ge_minus_35"]


def test_qvm_returns_are_dividend_adjusted_total_returns(tmp_path):
    import inspect
    assert "adjusted=True" in inspect.getsource(qvm._bars)                                  # Adj Close (auto_adjust=True)
    assert "auto_adjust=adjusted" in inspect.getsource(scorecard.fetch_bars)
    assert inspect.signature(scorecard.fetch_bars).parameters["adjusted"].default is False   # signal scorecard: quoted closes
    # quoted 100 -> 100 with a 5 dividend paid on the way: Adj Close back-adjusts the history to 95.24 -> 100
    adj = [(date(2026, 1, 2), 95.24), (date(2026, 6, 1), 97.0), (date(2026, 12, 18), 100.0)]
    assert qvm.total_return_pct(adj, "2026-01-02") == 5.0 and qvm.total_return_pct(adj, None) is None
    assert qvm.total_return_pct(adj, "2026-03-01") == 5.0                                    # last close on/before the date
    doc = {"holdings": [{"ticker": "VAL", "entry_date": "2026-01-02", "entry_price": 100.0}]}
    (tmp_path / qvm.PORTFOLIO).write_text(json.dumps(doc), encoding="utf-8")
    seen = {}
    def bars_fn(ts, start):
        seen["start"] = start
        return {"VAL": [(d, c, c, c, c) for d, c in adj]}
    out = qvm.mark(now=datetime(2026, 12, 19, 22, 45, tzinfo=timezone.utc), data_dir=tmp_path, bars_fn=bars_fn)
    h = out["doc"]["holdings"][0]
    assert h["return_pct"] == 5.0 and h["return_basis"] == "total return (dividends included)"   # not 0.0 from quoted closes
    assert seen["start"] <= date(2026, 1, 2)                                                 # history back to the entry date
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    assert html.count("Total return (dividends included)") >= 2 and "Since selection" not in html.split("function qvmBlock")[1].split("function ")[0]



# ---------------------------------------------------------------- Task T: megatrend hyper-growth sleeve
def _mt_rows(n=300, drift=0.002, start=100.0, last_vol=1e6, last=None):
    out, p = [], start
    for i in range(n):
        p *= 1 + drift + (0.003 if i % 2 else -0.003)
        out.append((date(2025, 12, 1) + timedelta(days=i), round(p, 4), 1e6))
    if last is not None:
        out[-1] = (out[-1][0], last, last_vol)
    else:
        out[-1] = (out[-1][0], out[-1][1], last_vol)
    return out


def test_megatrend_gates_rank_and_multi_year_hold_rule(tmp_path):
    from scanner.quant import megatrend as mt
    info = lambda **k: {"marketCap": 8e9, "averageVolume": 2e6, "revenueGrowth": 0.40, "grossMargins": 0.72,
                        "sector": "Technology", "shortName": "X", "currency": "USD", **k}
    ps = mt.price_stats(_mt_rows())
    assert ps["close"] > ps["sma200"] and ps["from_high_pct"] >= -15 and ps["ret_6m_pct"] > 0
    ok = mt.evaluate("GRO", info(), ps, bench_ret_6m=5.0)
    assert ok["passed"] and ok["revenue_growth_pct"] == 40.0 and ok["gross_margin_pct"] == 72.0
    assert mt.evaluate("BIG", info(marketCap=9e10), ps, 5.0)["fails"] == ["market cap outside $500M-$50B"]
    assert mt.evaluate("TINY", info(marketCap=3e8), ps, 5.0)["fails"] == ["market cap outside $500M-$50B"]
    assert mt.evaluate("SLOW", info(revenueGrowth=0.18), ps, 5.0)["fails"] == ["revenue growth < +25%"]
    assert mt.evaluate("LOWGM", info(grossMargins=0.35), ps, 5.0)["fails"] == ["gross margin < 50%"]
    assert mt.evaluate("LAG", info(), ps, bench_ret_6m=ps["ret_6m_pct"] + 1)["fails"] == ["no 6-month outperformance vs its benchmark"]
    fallen = mt.price_stats(_mt_rows(last=_mt_rows()[-1][1] * 0.8))
    assert "more than 15% below its 52-week high" in mt.evaluate("DIP", info(), fallen, 5.0)["fails"]
    down = mt.price_stats(_mt_rows(drift=-0.002))
    assert "not above its 200-day MA" in mt.evaluate("DOWN", info(), down, -50.0)["fails"]
    assert mt.cap_usd("ABC.L", {"marketCap": 1e9, "currency": "GBP"}) == 1.27e9                # London cap in USD
    ranked = mt.score([{**ok, "ticker": f"T{i}", "revenue_growth_pct": 30 + i, "rs_6m_pct": i} for i in range(10)])
    assert [r["ticker"] for r in ranked[:2]] == ["T9", "T8"] and ranked[0]["score"] >= ranked[-1]["score"]
    # multi-year hold: no profit target; exits only on revenue deceleration or a heavy-volume 200d break
    assert mt.exit_reason({"revenue_growth_pct": 30, "close": 300, "sma200": 100, "vol_mult": 1.0}) is None   # +200%: hold
    assert "decelerated" in mt.exit_reason({"revenue_growth_pct": 12.0, "close": 120, "sma200": 100})
    assert "under its 200-day MA" in mt.exit_reason({"revenue_growth_pct": 30, "close": 95, "sma200": 100, "vol_mult": 2.0})
    assert mt.exit_reason({"revenue_growth_pct": 30, "close": 95, "sma200": 100, "vol_mult": 1.1}) is None   # quiet dip: hold
    prev = [{"ticker": "OLD", "entry_date": "2026-01-05", "entry_price": 50.0}, {"ticker": "DEC", "entry_date": "2026-02-02", "entry_price": 20.0}]
    evals = {"OLD": {**ok, "ticker": "OLD", "score": 10.0}, "DEC": {**ok, "ticker": "DEC", "revenue_growth_pct": 9.0}}
    hold, exits = mt.assemble(prev, ranked, evals, date(2026, 12, 20))
    assert hold[0]["ticker"] == "OLD" and hold[0]["entry_date"] == "2026-01-05"                # kept although low score
    assert [x["ticker"] for x in exits] == ["DEC"] and len(hold) == 8
    assert [h["role"] for h in hold].count("sleeve") == 5 and sum(h["target_gbp"] for h in hold) == 10_000.0


def test_megatrend_run_writes_watchlist_with_total_returns_and_ledger(tmp_path):
    from scanner.quant import megatrend as mt
    rows = {t: _mt_rows(drift=0.002 + 0.0002 * i) for i, t in enumerate(["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"])}
    rows["SPY"] = rows["^FTSE"] = _mt_rows(drift=0.0)
    rows["LOSE"] = _mt_rows(drift=-0.002)
    infos = {t: {"marketCap": 5e9, "averageVolume": 3e6, "revenueGrowth": 0.3 + i / 100, "grossMargins": 0.6,
                 "sector": "Technology", "currency": "USD"} for i, t in enumerate(rows)}
    asked = []
    def info_fn(t):
        asked.append(t)
        return infos[t]
    now = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
    out = mt.run(now=now, data_dir=tmp_path, tickers=sorted(set(rows) - {"SPY", "^FTSE"}), rows_fn=lambda ts, st: rows,
                 info_fn=info_fn)
    doc = json.loads((tmp_path / mt.FILE).read_text(encoding="utf-8"))
    assert len(doc["holdings"]) == 7 and doc["passed"] == 7 and "LOSE" not in asked             # price gates before fundamentals
    assert all(h["return_pct"] == 0.0 for h in doc["holdings"]) and "Adj Close" in doc["prices"]
    assert {"MEGA:ENTER"} == {"MEGA:" + r["action"] for r in csvlog.read(tmp_path / mt.LEDGER)[1]}
    later = {t: r + [(r[-1][0] + timedelta(days=1), r[-1][1] * 1.1, 1e6)] for t, r in rows.items()}
    out2 = mt.run(now=now + timedelta(days=7), data_dir=tmp_path, tickers=sorted(set(rows) - {"SPY", "^FTSE"}),
                  rows_fn=lambda ts, st: later, info_fn=info_fn)
    assert all(h["return_pct"] == 10.0 for h in out2["doc"]["holdings"])                       # total return since selection
    assert len(csvlog.read(tmp_path / mt.LEDGER)[1]) == 7                                       # no re-entry rows
    view = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "Megatrend Hyper-Growth Watchlist (Top 8 Asymmetric Candidates)" in view and "megatrend.json" in (
        ROOT / "assets" / "catalysts.js").read_text(encoding="utf-8")
    wf = (ROOT / ".github" / "workflows" / "qvm.yml").read_text(encoding="utf-8")
    assert "set -- watch-megatrend" in wf and "\n  schedule:" not in wf   # clock.yml dispatches it (Sunday 18:00 UTC)



if __name__ == "__main__":
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = pytest.main([__file__, "-q", "-rA", "-p", "no:cacheprovider"])
    lines = [ln for ln in buf.getvalue().splitlines() if ln.startswith(("PASSED", "FAILED", "SKIPPED", "ERROR"))]
    print("verify_pipeline report")
    for ln in lines:
        status, _, name = ln.partition(" ")
        print(f"  {status:7} {name.split('::')[-1]}")
    print(buf.getvalue().strip().splitlines()[-1])
    sys.exit(code)
