"""End-to-end replay smoke test: known mock payloads through every scanner engine, dry run, no network.

    python tests/verify_pipeline.py        # runs these checks with pytest and prints a pass / fail report
    pytest tests/verify_pipeline.py        # same checks inside the normal suite

Every engine runs on its public entry point with injected fakes, in a temp data dir or dry-run mode:
COMMERCE, INSIDER_CLUSTER, UK_RNS (contract win + PDMR pence maths), OPTIONS_SWEEP, PEAD, MATERIAL_8K
(commercial vs routine 8-K), confluence's 45-day overlap, the scorecard's entry session and GBX maths,
merge3.py's three-way merge of concurrent ledger / state edits, and the dashboard script parsing every
ledger header. The live data/ directory is hashed before and after: nothing here may touch it.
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

from scanner import confluence, csvlog, ledger, scorecard, timing  # noqa: E402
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
