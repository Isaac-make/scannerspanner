"""Three independent scanners (separate files + prefixes), the PRE_EARNINGS_WINDOW tag, and the
read-only Cross-Compare Confluence Engine. No network: earnings lookups and pushes are injected."""
import csv
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from scanner import config, confluence, timing
from scanner.catalysts import INSIDER_CLUSTER, PEAD_BREAKOUT, store
from scanner.catalysts import run as catalysts
from scanner.commerce import earnings
from scanner.commerce import run as commerce
from tests import test_commerce as tc

NOW = datetime(2026, 12, 7, 21, 45, tzinfo=timezone.utc)
TODAY = NOW.date()
SCANNER_FILES = ["paper_ledger.csv", "state.json", "insider_ledger.csv", "insider_state.json",
                 "pead_ledger.csv", "pead_state.json"]


@pytest.fixture(autouse=True)
def no_yfinance_earnings(monkeypatch):
    monkeypatch.setattr(timing, "next_earnings_days", lambda t, now=None: None)


# ---------- seeding each scanner's own files ----------

def commerce_hit(d, ticker, day, phrase="SEARCH_SURGE: 'elf restock' autocomplete", alerted="yes"):
    p = d / "paper_ledger.csv"
    new = not p.exists()
    with open(p, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["entry_date", "ticker", "phrase", "alerted", "layer"], lineterminator="\n")
        if new:
            w.writeheader()
        w.writerow({"entry_date": day.isoformat(), "ticker": ticker, "phrase": phrase, "alerted": alerted,
                    "layer": phrase.split(":")[0]})


def insider_hit(d, ticker, day, usd=115000.0):
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": ticker, "type": INSIDER_CLUSTER,
                          "insider_count": 2, "total_usd": usd, "alerted": True}], store.ledger_path(store.INSIDER, d))


def pead_hit(d, ticker, day):
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": ticker, "type": PEAD_BREAKOUT,
                          "eps_surprise_pct": 54.5, "reaction_gain_pct": 13.4, "volume_multiple": 3.5, "alerted": True}],
                        store.ledger_path(store.PEAD, d))


def go(d, dry_run=False, now=NOW, days=23, sent=None):
    sent = [] if sent is None else sent
    out = confluence.run(dry_run=dry_run, now=now, data_dir=d, cfg={},
                         send=lambda t, b: sent.append((t, b)) or 1, earnings_fn=lambda t, n: days)
    return out, sent


def snapshot(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir()) if p.is_file()}


# ---------- 1) separate ledgers, states and prefixes ----------

def test_each_scanner_writes_only_its_own_files(tmp_path, monkeypatch):
    # catalysts: the insider and PEAD detectors land in separate files, never in commerce's
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    catalysts.scan(now=NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={},
                   pead_fn=lambda c, n, cfg: {"ticker": "ELF", "type": PEAD_BREAKOUT, "status": "HIT",
                                              "eps_surprise_pct": 20.0, "reaction_gain_pct": 6.0, "volume_multiple": 3.0,
                                              "close": 10.0, "pct_below_high": 1.0, "stop_loss": 9.0,
                                              "exit_date": "2027-02-05"},
                   insider_fn=lambda c, d, cfg: {"ticker": "ELF", "type": INSIDER_CLUSTER, "status": "NO_SIGNAL"},
                   send=lambda t, b: 1, data_dir=tmp_path, earnings_fn=lambda t, n: 30)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["insider_state.json", "pead_ledger.csv", "pead_state.json"]
    assert "PEAD_BREAKOUT:ELF" in store.load(tmp_path / "pead_state.json")["alerted"]
    assert store.load(tmp_path / "insider_state.json")["alerted"] == {}

    # commerce: its own state + paper ledger only, never the catalyst files
    sp, lp = tmp_path / "state.json", (tmp_path / "paper_ledger.csv", tmp_path / "paper_ledger.jsonl")
    commerce.scan([tc.co()], deadline=1e9, deps=tc.fake_deps(), now=tc.NOW, state_path=sp, ledger_paths=lp)
    assert sp.exists() and lp[0].exists()
    assert "PEAD_BREAKOUT:ELF" in store.load(tmp_path / "pead_state.json")["alerted"]   # untouched


def test_alert_prefixes_name_the_scanner():
    assert timing.PREFIX == {"COMMERCE": "[PRE-JUMP | COMMERCE]", "INSIDER_CLUSTER": "[PRE-JUMP | INSIDER_CLUSTER]",
                             "PEAD": "[POST-JUMP | PEAD]"}
    pead_title, _ = catalysts.alert_text({"ticker": "AOUT", "type": PEAD_BREAKOUT, "eps_surprise_pct": 54.5,
                                          "reaction_gain_pct": 13.4, "volume_multiple": 3.5, "close": 19.25,
                                          "pct_below_high": 8.7, "stop_loss": 18.78, "exit_date": "2027-02-01"})
    assert pead_title == "[POST-JUMP | PEAD] AOUT"


@pytest.mark.proven_edge
def test_marker_push_carries_the_commerce_prefix(monkeypatch):
    from scanner import markers, notify
    sent = []
    monkeypatch.setattr(markers, "to_alert", lambda hits: hits)
    monkeypatch.setattr(notify, "_send", lambda t, b, urgent=False: sent.append(t) or 1)
    notify.alert_markers([{"ticker": "ELF", "phrase": "elf restock", "confidence": "HIGH", "posts": 4}])
    assert sent == ["[PRE-JUMP | COMMERCE] Buying-intent markers: 1 hit(s)"]


# ---------- 2) PRE_EARNINGS_WINDOW (7-45 days) ----------

@pytest.mark.parametrize("days, tag", [(None, None), (0, None), (6, None), (7, "PRE_EARNINGS_WINDOW (7d to earnings)"),
                                       (30, "PRE_EARNINGS_WINDOW (30d to earnings)"),
                                       (45, "PRE_EARNINGS_WINDOW (45d to earnings)"), (46, None)])
def test_pre_earnings_window_is_7_to_45_days(days, tag):
    assert timing.pre_earnings(days, 7, 45) == {"days_to_earnings": days, "timing": tag}


def test_days_until_only_counts_a_valid_future_date():
    assert timing.days_until({"status": "OK", "earnings_utc": "2027-01-06T21:05:00+00:00"}, TODAY) == 30
    assert timing.days_until({"status": "OK", "earnings_utc": "2026-12-01T21:05:00+00:00"}, TODAY) is None  # past
    assert timing.days_until({"status": "DATA_MISSING", "reason": "missing"}, TODAY) is None
    assert timing.days_until(None, TODAY) is None
    assert timing.window() == (7, 45)                                     # from config/settings.yaml


def test_commerce_watch_alert_is_tagged_inside_the_window(tmp_path):
    def scan(when):
        deps = tc.fake_deps(earnings=lambda t, now: earnings.pick([pd.Timestamp(when, tz="UTC")], [], now))
        return commerce.scan([tc.co()], deadline=1e9, deps=deps, now=tc.NOW, state_path=tmp_path / f"{when[:10]}.json",
                             ledger_paths=(tmp_path / f"{when[:10]}.csv", tmp_path / f"{when[:10]}.jsonl"))["alerts"][0]
    inside = scan("2027-01-05 21:05")                                     # 30 days after tc.NOW (2026-12-06)
    assert inside["pre_earnings"] == {"days_to_earnings": 30, "timing": "PRE_EARNINGS_WINDOW (30d to earnings)"}
    title, body = commerce.alert_text(inside)
    assert title == "[PRE-JUMP | COMMERCE] WATCH ZVIA: SEARCH_SURGE · PRE_EARNINGS_WINDOW (30d to earnings)"
    assert "PRE_EARNINGS_WINDOW (30d to earnings)" in body
    outside = scan("2027-02-23 21:05")                                    # 79 days out: no tag
    assert outside["pre_earnings"] == {"days_to_earnings": 79, "timing": None}
    title, body = commerce.alert_text(outside)
    assert title == "[PRE-JUMP | COMMERCE] WATCH ZVIA: SEARCH_SURGE" and "(79d away)" in body


@pytest.mark.parametrize("days, tagged", [(7, True), (45, True), (5, False), (60, False), (None, False)])
def test_insider_hit_is_tagged_inside_the_window(days, tagged):
    s = catalysts.tag_pre_earnings({"ticker": "ELF", "type": INSIDER_CLUSTER, "insider_count": 2, "total_usd": 1e5,
                                    "insiders": [], "exit_date": "2027-02-05"}, NOW, lambda t, n: days)
    title, body = catalysts.alert_text(s)
    assert title.startswith("[PRE-JUMP | INSIDER_CLUSTER] ELF")
    assert ("PRE_EARNINGS_WINDOW" in title) is tagged and ("Next earnings:" in body)


def test_failed_earnings_lookup_is_data_missing_not_a_crash():
    def boom(t, n):
        raise ConnectionError("yahoo")
    s = catalysts.tag_pre_earnings({"ticker": "ELF"}, NOW, boom)
    assert s["days_to_earnings"] is None and timing.line(s) == "Next earnings: DATA_MISSING (no valid future date)"


# ---------- 3) confluence engine ----------

def test_commerce_plus_insider_is_pre_jump_double(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY - timedelta(days=10))
    insider_hit(tmp_path, "ELF", TODAY - timedelta(days=2))
    commerce_hit(tmp_path, "CROX", TODAY - timedelta(days=3))           # one scanner only: no confluence
    out, sent = go(tmp_path)
    assert [f"{o['ticker']} {o['label']}" for o in out["overlaps"]] == ["ELF PRE_JUMP_DOUBLE"]
    title, body = sent[0]
    assert title == "[CONFLUENCE | PRE_JUMP_DOUBLE] ELF"
    assert "Scanners agreeing: COMMERCE + INSIDER_CLUSTER (2/3)" in body
    assert "- [PRE-JUMP | COMMERCE] 2026-11-27: SEARCH_SURGE: 'elf restock' autocomplete" in body
    assert "- [PRE-JUMP | INSIDER_CLUSTER] 2026-12-05: 2 insiders bought $115,000" in body
    assert "Next earnings: in 23d · PRE_EARNINGS_WINDOW (23d to earnings)" in body
    assert "Target size: £2,000 paper position (PRE_JUMP_DOUBLE, confluence.sizing_gbp)" in body
    rows = list(csv.DictReader(open(confluence.ledger_path(tmp_path), encoding="utf-8")))
    assert [(r["ticker"], r["label"], r["scanners"], r["commerce_date"], r["insider_date"], r["pead_date"],
             r["timing"], r["target_gbp"]) for r in rows] == [
        ("ELF", "PRE_JUMP_DOUBLE", "COMMERCE+INSIDER_CLUSTER", "2026-11-27", "2026-12-05", "",
         "PRE_EARNINGS_WINDOW (23d to earnings)", "2000")]
    assert confluence.combo_key(out["overlaps"][0]) in store.load(confluence.state_path(tmp_path))["alerted"]


def test_full_3_of_3_and_other_pairs_are_labelled(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY - timedelta(days=20))
    insider_hit(tmp_path, "ELF", TODAY - timedelta(days=5))
    pead_hit(tmp_path, "ELF", TODAY - timedelta(days=1))
    insider_hit(tmp_path, "AOUT", TODAY - timedelta(days=4))
    pead_hit(tmp_path, "AOUT", TODAY)
    commerce_hit(tmp_path, "WRBY", TODAY - timedelta(days=4))
    pead_hit(tmp_path, "WRBY", TODAY)
    out, sent = go(tmp_path, days=None)
    assert sorted(f"{o['ticker']} {o['label']}" for o in out["overlaps"]) == ["AOUT 2/3", "ELF 3/3", "WRBY 2/3"]
    titles = sorted(t for t, _ in sent)
    assert titles == ["[CONFLUENCE | 2/3] AOUT", "[CONFLUENCE | 2/3] WRBY", "[CONFLUENCE | 3/3] ELF"]
    elf = dict(sent)["[CONFLUENCE | 3/3] ELF"]
    assert "COMMERCE + INSIDER_CLUSTER + PEAD (3/3)" in elf and "[POST-JUMP | PEAD] 2026-12-06: EPS +54.5%" in elf
    assert "Target size: £2,500" in elf and "Next earnings: DATA_MISSING" in elf
    assert "Target size: £1,500" in dict(sent)["[CONFLUENCE | 2/3] AOUT"]


def test_state_stamps_count_but_8k_watcher_stamps_are_not_pead(tmp_path):
    # the intraday Form 4 watcher only stamps insider_state.json; that is still an INSIDER_CLUSTER hit
    store.save({"alerted": {"INSIDER_CLUSTER:ELF": TODAY.isoformat()}}, store.state_path(store.INSIDER, tmp_path))
    store.save({"alerted": {"EARNINGS_8K:ELF:0001600033-26-000042": TODAY.isoformat()}},
               store.state_path(store.PEAD, tmp_path))
    store.save({"watch": {"ELF": {"first_seen": "2026-12-01", "alerted_at": "2026-12-01", "layer": "SPILLOVER",
                                  "detail": "news+social"}}}, tmp_path / "state.json")
    out, sent = go(tmp_path)
    assert [(o["ticker"], o["scanners"], o["label"]) for o in out["overlaps"]] == [
        ("ELF", ["COMMERCE", "INSIDER_CLUSTER"], "PRE_JUMP_DOUBLE")]
    assert "WATCH SPILLOVER: news+social" in sent[0][1]


def test_unpushed_commerce_rows_are_not_hits(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY, alerted="no")                    # logged marker, never pushed
    insider_hit(tmp_path, "ELF", TODAY)
    assert go(tmp_path)[0]["overlaps"] == []


def test_hits_older_than_45_days_expire(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY - timedelta(days=45))            # outside: 45 days old
    insider_hit(tmp_path, "ELF", TODAY)
    out, sent = go(tmp_path)
    assert out["overlaps"] == [] and sent == []
    commerce_hit(tmp_path, "ELF", TODAY - timedelta(days=44))            # inside: 44 days old
    out, sent = go(tmp_path)
    assert [o["label"] for o in out["overlaps"]] == ["PRE_JUMP_DOUBLE"] and len(sent) == 1
    assert confluence.in_window(TODAY - timedelta(days=44), TODAY, 45)
    assert not confluence.in_window(TODAY - timedelta(days=45), TODAY, 45)
    assert not confluence.in_window(TODAY + timedelta(days=1), TODAY, 45)  # future-dated rows never count


def test_same_combination_alerts_once_per_window(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY - timedelta(days=3))
    insider_hit(tmp_path, "ELF", TODAY - timedelta(days=1))
    _, sent = go(tmp_path)
    assert len(sent) == 1
    for i in (1, 20, 40):                                                 # every later run inside the window
        out, again = go(tmp_path, now=NOW + timedelta(days=i))
        if out["overlaps"]:
            assert again == [] and out["summary"]["duplicates_suppressed"] == ["ELF:COMMERCE+INSIDER_CLUSTER"]
    assert len(list(csv.DictReader(open(confluence.ledger_path(tmp_path), encoding="utf-8")))) == 1
    # a third scanner joining is a NEW combination: one more push, then quiet again
    pead_hit(tmp_path, "ELF", TODAY)
    out, sent = go(tmp_path)
    assert [t for t, _ in sent] == ["[CONFLUENCE | 3/3] ELF"]
    assert go(tmp_path)[1] == []
    # 45 days after the stamp, fresh hits on the same combination may alert again
    later = NOW + timedelta(days=45)
    commerce_hit(tmp_path, "ELF", later.date())
    insider_hit(tmp_path, "ELF", later.date())
    _, sent = go(tmp_path, now=later)
    assert [t for t, _ in sent] == ["[CONFLUENCE | PRE_JUMP_DOUBLE] ELF"]


def test_confluence_never_changes_the_scanners_files(tmp_path):
    commerce_hit(tmp_path, "ELF", TODAY)
    store.save({"watch": {}}, tmp_path / "state.json")
    insider_hit(tmp_path, "ELF", TODAY)
    store.save({"alerted": {"INSIDER_CLUSTER:ELF": TODAY.isoformat()}}, store.state_path(store.INSIDER, tmp_path))
    pead_hit(tmp_path, "ELF", TODAY)
    store.save({"alerted": {"PEAD_BREAKOUT:ELF": TODAY.isoformat()}}, store.state_path(store.PEAD, tmp_path))
    before = snapshot(tmp_path)
    assert sorted(before) == sorted(SCANNER_FILES)
    _, sent = go(tmp_path)
    after = snapshot(tmp_path)
    assert len(sent) == 1
    assert {k: after[k] for k in SCANNER_FILES} == before                # read-only over all three scanners
    assert sorted(set(after) - set(before)) == ["confluence_ledger.csv", "confluence_state.json"]
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]     # atomic writes left no temp files


def test_push_happens_before_the_record_is_written(tmp_path, monkeypatch):
    commerce_hit(tmp_path, "ELF", TODAY)
    insider_hit(tmp_path, "ELF", TODAY)
    order = []
    real = confluence.atomic_write_text
    monkeypatch.setattr(confluence, "atomic_write_text", lambda p, t: (order.append(p.name), real(p, t)))
    confluence.run(now=NOW, data_dir=tmp_path, cfg={}, send=lambda t, b: order.append("push") or 1,
                   earnings_fn=lambda t, n: None)
    assert order == ["push", "confluence_ledger.csv", "confluence_state.json"]


def test_no_new_overlap_writes_nothing(tmp_path):
    insider_hit(tmp_path, "ELF", TODAY)
    before = snapshot(tmp_path)
    out, sent = go(tmp_path)
    assert out["overlaps"] == [] and sent == [] and snapshot(tmp_path) == before   # -> no empty commit


# ---------- dry run ----------

def test_dry_run_is_read_only_and_sends_nothing(tmp_path, capsys):
    commerce_hit(tmp_path, "ELF", TODAY)
    insider_hit(tmp_path, "ELF", TODAY)
    pead_hit(tmp_path, "AOUT", TODAY)
    insider_hit(tmp_path, "AOUT", TODAY)
    before = snapshot(tmp_path)
    out, sent = go(tmp_path, dry_run=True)
    assert sent == [] and out["summary"]["pushes_sent"] == 0
    assert out["summary"]["new"] == ["AOUT:INSIDER_CLUSTER+PEAD", "ELF:COMMERCE+INSIDER_CLUSTER"]
    assert snapshot(tmp_path) == before
    assert "[dry-run] would push (high): [CONFLUENCE | PRE_JUMP_DOUBLE] ELF" in capsys.readouterr().out
    out, sent = go(tmp_path, dry_run=True)                               # still new: nothing was stamped
    assert len(out["summary"]["new"]) == 2


def test_cli_confluence_dry_run(tmp_path, monkeypatch, capsys):
    from scanner import __main__ as cli
    commerce_hit(tmp_path, "ELF", date.today())
    insider_hit(tmp_path, "ELF", date.today())
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    before = snapshot(tmp_path)

    def never(*a, **k):
        raise AssertionError("no push in a dry run")
    monkeypatch.setattr(confluence, "_default_send", never)
    assert cli.main(["confluence", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "[CONFLUENCE | PRE_JUMP_DOUBLE] ELF" in out and "dry run: nothing written or sent" in out
    assert snapshot(tmp_path) == before


# ---------- job merge of the split catalyst files ----------

def test_merge_dir_folds_a_jobs_files_into_data(tmp_path):
    base, ours = tmp_path / "data", tmp_path / "ours"
    base.mkdir(), ours.mkdir()
    insider_hit(base, "ELF", TODAY - timedelta(days=1))
    store.save({"alerted": {"PEAD_BREAKOUT:AOUT": "2026-12-04"}}, store.state_path(store.PEAD, base))
    insider_hit(ours, "ELF", TODAY - timedelta(days=1))
    insider_hit(ours, "CROX", TODAY)
    store.save({"alerted": {"INSIDER_CLUSTER:CROX": TODAY.isoformat()}}, store.state_path(store.INSIDER, ours))
    store.save({"alerted": {"EARNINGS_8K:ELF:x": TODAY.isoformat()}}, store.state_path(store.PEAD, ours))
    store.merge_dir(ours, base)
    rows = store.read_ledger(store.ledger_path(store.INSIDER, base))
    assert [r["ticker"] for r in rows] == ["ELF", "CROX"]                 # union, no duplicate line
    assert set(store.load(store.state_path(store.PEAD, base))["alerted"]) == {"PEAD_BREAKOUT:AOUT", "EARNINGS_8K:ELF:x"}
    assert set(store.load(store.state_path(store.INSIDER, base))["alerted"]) == {"INSIDER_CLUSTER:CROX"}


# ---------- INSIDER_SINGLE_LARGE votes as the insider source ----------

def single_large_hit(d, ticker, day, usd=300000.0):
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": ticker, "type": "INSIDER_SINGLE_LARGE",
                          "insider_count": 1, "total_usd": usd, "alerted": True}], store.ledger_path(store.INSIDER, d))


def test_single_large_insider_plus_commerce_is_pre_jump_double(tmp_path):
    commerce_hit(tmp_path, "ELF", NOW.date() - timedelta(days=3))
    single_large_hit(tmp_path, "ELF", NOW.date())
    out, sent = go(tmp_path)
    assert [o["label"] for o in out["overlaps"]] == ["PRE_JUMP_DOUBLE"]
    assert sent[0][0] == "[CONFLUENCE | PRE_JUMP_DOUBLE] ELF"
    assert "INSIDER_SINGLE_LARGE: one insider bought $300,000" in sent[0][1]


def test_single_large_insider_plus_options_is_pre_jump_pair_and_reads_state_stamps(tmp_path):
    store.save({"alerted": {"INSIDER_SINGLE_LARGE:CROX": NOW.date().isoformat()}},
               store.state_path(store.INSIDER, tmp_path))
    store.save({"alerted": {"OPTIONS_SWEEP:CROX": NOW.date().isoformat()}}, tmp_path / "options_state.json")
    out, sent = go(tmp_path)
    assert [(o["ticker"], o["label"]) for o in out["overlaps"]] == [("CROX", "PRE_JUMP_PAIR")]


# ---------- [PRE-JUMP | MATERIAL_8K] votes as a sixth, pre-jump source ----------

def material_hit(d, ticker, day, items="1.01", move=8.0, vol=2.5):
    store.append_ledger([{"date": day.isoformat(), "run_utc": "x", "ticker": ticker, "type": "MATERIAL_8K",
                          "items": items, "filed": day.isoformat(), "accession": "0001-26-000101",
                          "move_pct": move, "volume_multiple": vol, "alerted": True}],
                        store.ledger_path(store.MATERIAL, d), store.MATERIAL_FIELDS)


def test_material_8k_is_a_pre_jump_source():
    assert confluence.MATERIAL_8K in confluence.PRE_JUMP and confluence.MATERIAL_8K in confluence.SCANNERS
    assert confluence.PRE_JUMP == {"COMMERCE", "INSIDER_CLUSTER", "UK_RNS", "OPTIONS_SWEEP", "MATERIAL_8K", "WIDENET", "REVISIONS",
                                    "INDEX_INCLUSION"}
    assert timing.prefix("MATERIAL_8K") == "[PRE-JUMP | MATERIAL_8K]"
    assert confluence.label({"COMMERCE", "MATERIAL_8K"}) == "PRE_JUMP_PAIR"
    assert confluence.label({"INSIDER_CLUSTER", "MATERIAL_8K"}) == "PRE_JUMP_PAIR"
    assert confluence.label({"PEAD", "MATERIAL_8K"}) == "2/6"
    assert confluence.label({"COMMERCE", "INSIDER_CLUSTER", "MATERIAL_8K"}) == "3/6"
    assert confluence.label(set(confluence.SCANNERS) - {"WIDENET", "REVISIONS", "INDEX_INCLUSION"}) == "6/6"
    assert confluence.label(set(confluence.SCANNERS) - {"REVISIONS", "INDEX_INCLUSION"}) == "7/7"
    assert confluence.label(set(confluence.SCANNERS) - {"INDEX_INCLUSION"}) == "8/8"   # with the REVISIONS voter
    assert confluence.label(confluence.SCANNERS) == "9/9"   # with INDEX_INCLUSION
    assert confluence.label({"COMMERCE", "INSIDER_CLUSTER", "PEAD"}) == "3/3"      # older labels unchanged
    assert confluence.label({"OPTIONS_SWEEP", "PEAD"}) == "2/5"


def test_material_8k_plus_insider_is_a_pre_jump_pair_and_lands_in_its_own_column(tmp_path):
    material_hit(tmp_path, "ELF", NOW.date() - timedelta(days=2))
    insider_hit(tmp_path, "ELF", NOW.date())
    material_hit(tmp_path, "CROX", NOW.date(), items="8.01", move=6.1, vol=3.2)
    pead_hit(tmp_path, "CROX", NOW.date() - timedelta(days=5))
    material_hit(tmp_path, "AOUT", NOW.date())                                     # one source: no confluence
    out, sent = go(tmp_path)
    assert {o["ticker"]: o["label"] for o in out["overlaps"]} == {"ELF": "PRE_JUMP_PAIR", "CROX": "2/6"}
    titles = dict(sent)
    elf = titles["[CONFLUENCE | PRE_JUMP_PAIR] ELF"]
    assert "Scanners agreeing: INSIDER_CLUSTER + MATERIAL_8K (2/6)" in elf
    assert (f"- [PRE-JUMP | MATERIAL_8K] {(NOW.date() - timedelta(days=2)).isoformat()}: "
            f"8-K Item 1.01 filed {(NOW.date() - timedelta(days=2)).isoformat()}, +8.0% on 2.5x volume") in elf
    assert "Target size: £2,000" in elf
    crox = titles["[CONFLUENCE | 2/6] CROX"]
    assert "PEAD + MATERIAL_8K (2/6)" in crox and "Target size: £1,500" in crox
    rows = {r["ticker"]: r for r in csv.DictReader(open(confluence.ledger_path(tmp_path), encoding="utf-8"))}
    assert rows["ELF"]["material_8k_date"] == (NOW.date() - timedelta(days=2)).isoformat()
    assert rows["ELF"]["scanners"] == "INSIDER_CLUSTER+MATERIAL_8K" and rows["CROX"]["target_gbp"] == "1500"


def test_material_8k_state_stamps_count_and_three_way_is_3_of_6(tmp_path):
    store.save({"alerted": {"MATERIAL_8K:ELF": NOW.date().isoformat()}}, store.state_path(store.MATERIAL, tmp_path))
    commerce_hit(tmp_path, "ELF", NOW.date() - timedelta(days=10))
    insider_hit(tmp_path, "ELF", NOW.date() - timedelta(days=1))
    before = snapshot(tmp_path)
    out, sent = go(tmp_path)
    assert [(o["ticker"], o["label"], o["scanners"]) for o in out["overlaps"]] == [
        ("ELF", "3/6", ["COMMERCE", "INSIDER_CLUSTER", "MATERIAL_8K"])]
    assert sent[0][0] == "[CONFLUENCE | 3/6] ELF" and "Target size: £2,500" in sent[0][1]
    after = snapshot(tmp_path)
    assert {k: v for k, v in after.items() if k in before} == before          # read-only over the scanners' files
