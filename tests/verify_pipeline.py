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
£1,000-per-alert virtual P&L, PROVEN EDGE / TESTING / NO EDGE, the digest's standings). The live data/ directory is hashed before and after: nothing here may touch it.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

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
    closes = [(tnc.TODAY - timedelta(days=40 - i), 50.0) for i in range(40)]
    out = opt.scan(dry_run=True, now=tnc.NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={},
                   fetch=lambda sym, today, lo, hi: (chains, closes), send=tfw.never, data_dir=tmp_path)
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
    # 13G/A: +25% relative raise over the filing it amends (the accession's leading zeros restored)
    g = fp.parse_ownership(_13g("SCHEDULE 13G/A", "7.5", "1376474-24-000692"))
    assert g["previous_accession"] == "0001376474-24-000692" and g["percent"] == 7.5
    prev = fp.parse_ownership(_13g("SCHEDULE 13G", "6.0"))
    hit = fp.classify_13g(g, prev)
    assert hit["status"] == HIT and hit["raise_pct"] == 25.0 and "6% -> 7.5%" in hit["evidence"]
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
    r = fp.evaluate("13D", E13D, "ACME", get, lambda t: LIQUID)
    assert r["status"] == HIT and r["type"] == timing.WIDENET_13D and "Lever Capital LP" in r["reason"]
    assert [c.rsplit("/", 1)[-1] for c in calls] == ["index.json", "primary_doc.xml"]
    for liq, why in (({**LIQUID, "close": 1.5}, "price $1.50 < $2.00"),
                     ({**LIQUID, "adv": 900_000.0}, "< $2,000,000"),
                     ({**LIQUID, "ret30": 22.0}, "already ran +22.0% in 30d")):
        calls.clear()
        r = fp.evaluate("13D", E13D, "ACME", get, lambda t, l=liq: l)
        assert r["status"] == NO_SIGNAL and why in r["reason"] and calls == []       # no SEC request spent


def _rows(n_prior: int = 40, prior_vol: float = 1_000_000, today_vol: float = 3_200_000, last: float = 10.5,
          prev: float = 10.0):
    start = date(2026, 10, 1)
    rows = [(start + timedelta(days=i), prev, prior_vol) for i in range(n_prior)]
    return rows + [(start + timedelta(days=n_prior), last, today_vol)]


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
    assert "price $1.60 < $2.00" in rvol.rvol_signal("PENNY", cheap, 0)["reason"]
    uk = rvol.rvol_stats(_rows(last=46.0, prev=44.0, prior_vol=9_000_000, today_vol=30_000_000), "UK")
    assert "price 46.00p < 50p" in rvol.rvol_signal("TINY.L", uk, 0, "UK")["reason"]
    # the module: screener -> volume prefilter -> exact 20-day RVOL -> news only for full passes
    asked = []
    out, errs = rvol.module({}, datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc), {"rvol_regions": ["US"]},
                            screen_fn=lambda r: [{"ticker": "ACME", "volume": 3.2e6, "avg3m": 1e6, "region": "US"},
                                                 {"ticker": "SLOW", "volume": 1.1e6, "avg3m": 1e6, "region": "US"}],
                            daily_fn=lambda t: _rows(), news_fn=lambda t, now: asked.append(t) or 0)
    assert errs == [] and [(r["ticker"], r["status"]) for r in out] == [("ACME", HIT)] and asked == ["ACME"]
    assert rvol.open_regions(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)) == ["US", "UK"]
    assert rvol.open_regions(datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)) == []      # Sunday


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
                        get=_sec_fake(docs, calls), liq_fn=lambda t: LIQUID, parse_feed=feed,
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
    {"ticker": "AAA", "ret_5d_pct": "0.10"},                          # US: net +5d -0.20 -> loss
    {"ticker": "BBB", "ret_5d_pct": "0.35", "ret_20d_pct": "4.30"},   # US: +5d net +0.05; trade = net +20d +4.00
    {"ticker": "CCC.L", "ret_5d_pct": "0.70", "ret_20d_pct": "-1.20"},  # UK: +5d net -0.10; trade -2.00
    {"ticker": "DDD.L", "ret_5d_pct": "1.00"},                        # UK: net +0.20 -> win
    {"ticker": "EEE", "ret_5d_pct": ""},                              # open: no +5d close yet
]


def test_scoreboard_friction_adjusted_hit_rates_and_expectancy():
    assert scorecard.friction("BBB") == 0.30 and scorecard.friction("CCC.L") == 0.80
    assert scorecard.net_ret({"ticker": "X", "ret_5d_pct": "0.30"}, 5) == pytest.approx(0.0)   # a 0.30% US gain is flat
    assert scorecard.net_ret({"ticker": "X.L", "ret_5d_pct": "0.79"}, 5) < 0                   # under 0.80% is a UK loss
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
    assert one["pnl_gbp"] == pytest.approx(-50.0)                     # £1,000 x (-4.20 - 0.80)% = -£50.00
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
    lose = [{"ticker": f"L{i}.L", "ret_5d_pct": "0.50"} for i in range(5)]       # net -0.30 each (UK friction)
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
    assert v["pnl_gbp"] == pytest.approx(1000 * ((1.01 ** 20 - 1) * 100 - 0.30) / 100, abs=0.06)
    md = (tmp_path / scorecard.SUMMARY).read_text(encoding="utf-8")
    assert md.startswith("# 30-day paper ledger scorecard") and "## Scoreboard Verdict" in md and "| PEAD | 1 | 1 / 0 |" in md


def test_daily_digest_carries_the_scoreboard_standings(tmp_path):
    store.append_ledger([{"date": "2026-11-20", "run_utc": "2026-11-20T21:35+00:00", "ticker": "DECK",
                          "type": INSIDER_CLUSTER, "alerted": True, "ret_5d_pct": 3.3, "ret_20d_pct": 6.3}],
                        store.ledger_path(store.INSIDER, tmp_path), store.LEDGER_FIELDS + ["ret_5d_pct", "ret_20d_pct"])
    store.append_ledger([{"date": "2026-11-21", "run_utc": "2026-11-21T07:10+00:00", "ticker": "ACME.L",
                          "type": "UK_RNS_COMMERCIAL", "alerted": True, "ret_5d_pct": -1.2}],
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
    assert "Scoreboard Verdict: right or wrong?" in html and "CAT.verdicts" in html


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
