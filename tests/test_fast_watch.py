"""Warm-loop intraday catalyst watcher. No network, no real sleeping: SEC, yfinance, ntfy, the
clock and sleep are all injected."""
import csv
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scanner.catalysts import fast_watch as fw
from scanner.catalysts import insider, run, store

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def no_yfinance_earnings(monkeypatch):
    """Insider hits look up the next earnings date: never over the network in tests."""
    from scanner import timing
    monkeypatch.setattr(timing, "next_earnings_days", lambda t, now=None: None)
NOW = datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc)   # Monday, after-close window
TODAY = NOW.date()
NY = ZoneInfo("America/New_York")
ELF, CROX, OTHER = 1600033, 1334036, 9999999


def never(*a, **k):
    raise AssertionError("no network / push allowed here")


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(round(s, 3))
        self.t += s


class Resp:
    def __init__(self, text="", data=None):
        self.text, self._data = text, data

    def json(self):
        return self._data


def entry(form, name, cik, role, acc, filed="2026-12-07", items=()):
    nodash = acc.replace("-", "")
    its = "".join(f"&lt;br&gt;Item {i}: x\n" for i in items)
    return f"""<entry>
<title>{form} - {name} ({cik:010d}) ({role})</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{acc}-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; {filed} &lt;b&gt;AccNo:&lt;/b&gt; {acc} &lt;b&gt;Size:&lt;/b&gt; 5 KB
{its}</summary>
<updated>2026-12-07T16:05:10-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="{form}"/>
<id>urn:tag:sec.gov,2008:accession-number={acc}</id>
</entry>"""


def atom(*entries):
    return ('<?xml version="1.0" encoding="ISO-8859-1" ?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Latest Filings</title>" + "".join(entries) + "</feed>")


def write_reporters(path, tickers, day=TODAY):
    path.write_text(json.dumps({"date": day.isoformat(), "tickers": tickers}), encoding="utf-8")


# ---------- pure helpers ----------

def test_parse_atom_reads_form_cik_role_accession_and_items():
    es = fw.parse_atom(atom(entry("8-K", "e.l.f. Beauty, Inc.", ELF, "Filer", "0001600033-26-000042", items=("2.02", "9.01")),
                            entry("4", "DOE JANE", 1134100, "Reporting", "0001193125-26-488725")))
    assert es[0] == {"form": "8-K", "name": "e.l.f. Beauty, Inc.", "cik": ELF, "role": "Filer",
                     "accession": "0001600033-26-000042", "filed": "2026-12-07", "items": ["2.02", "9.01"],
                     "link": "https://www.sec.gov/Archives/edgar/data/1600033/000160003326000042/0001600033-26-000042-index.htm",
                     "updated": "2026-12-07T16:05:10-05:00"}
    assert es[1]["role"] == "Reporting" and es[1]["items"] == []


def test_move_pct_uses_the_prior_regular_close():
    def bar(d, hh, mm, px):
        return (datetime(2026, 12, d, hh, mm, tzinfo=NY), px)
    regular_fri = [bar(4, 15, 59, 100.0)]
    pre = fw.move_pct(regular_fri + [bar(7, 4, 0, 101.0), bar(7, 8, 15, 106.0)])        # pre-market Monday
    assert pre["pct"] == 6.0 and pre["ref_close"] == 100.0
    post = fw.move_pct(regular_fri + [bar(7, 9, 30, 103.0), bar(7, 15, 59, 110.0), bar(7, 16, 20, 115.5)])
    assert post["pct"] == 5.0 and post["ref_close"] == 110.0                             # after hours: today's close
    live = fw.move_pct(regular_fri + [bar(7, 10, 0, 104.0)])
    assert live["pct"] == 4.0                                                             # session: yesterday's close
    assert fw.move_pct([bar(7, 8, 0, 101.0)]) is None                                     # no reference close


def test_earnings_8k_from_submissions_needs_item_2_02_filed_today():
    subs = {"filings": {"recent": {"form": ["8-K", "8-K", "4"], "accessionNumber": ["a1", "a2", "a3"],
                                   "filingDate": ["2026-12-07", "2026-12-07", "2026-12-07"],
                                   "items": ["5.02", "2.02,9.01", ""], "acceptanceDateTime": ["x", "y", "z"]}}}
    assert fw.earnings_8k_from_submissions(subs, TODAY)["accession"] == "a2"
    assert fw.earnings_8k_from_submissions(subs, TODAY + timedelta(days=1)) is None


def test_run_loop_paces_start_to_start_and_respects_duration():
    c = Clock()

    def step(i):
        c.t += 2  # each pass takes 2 s of work
        return False
    n = fw.run_loop(step, duration_s=60, interval_s=15, clock=c, sleep=c.sleep)
    assert n == 4 and c.sleeps == [13, 13, 13]


# ---------- 1) shortlist ----------

def test_prepare_reporters_keeps_todays_us_reporters_and_writes_atomically(tmp_path):
    p = tmp_path / "todays_reporters.json"
    when = {"ELF": [NOW.replace(hour=11), NOW - timedelta(days=90)],             # today (UTC)
            "CROX": [NOW + timedelta(days=1)],                                    # tomorrow: not today
            "W7L.L": [NOW.replace(hour=7)]}                                       # today but London
    cs = [{"ticker": "ELF", "name": "e.l.f.", "geo": "US"}, {"ticker": "CROX", "geo": "US"},
          {"ticker": "W7L.L", "geo": "GB"}, {"ticker": "BAD", "geo": "US"}]

    def earnings(t):
        if t == "BAD":
            raise ConnectionError("yahoo")
        return when[t]
    doc = fw.prepare_reporters(now=NOW, companies=cs, earnings_fn=earnings,
                               cik_lookup=lambda: {"ELF": ELF, "CROX": CROX}, path=p)
    assert [t["ticker"] for t in doc["tickers"]] == ["ELF"] and doc["tickers"][0]["cik"] == ELF
    assert doc["skipped"] == [{"ticker": "W7L.L", "why": "non-US listing: no 8-K"}]
    assert doc["earnings_lookup_failed"] == ["BAD"]
    assert json.loads(p.read_text())["date"] == "2026-12-07"
    assert [x.name for x in tmp_path.iterdir()] == ["todays_reporters.json"]     # no temp file left behind


# ---------- 2) earnings warm loop ----------

@pytest.mark.parametrize("content", [None, "", "{not json", json.dumps({"date": "2026-12-04", "tickers": [{"ticker": "ELF", "cik": ELF}]}),
                                     json.dumps({"date": "2026-12-07", "tickers": []})])
def test_no_reporters_today_exits_at_once_without_network(tmp_path, content):
    rp = tmp_path / "todays_reporters.json"
    if content is not None:
        rp.write_text(content, encoding="utf-8")
    t0 = time.perf_counter()
    out = fw.watch_earnings(now_fn=lambda: NOW, reporters_file=rp, state_path=tmp_path / "catalyst_state.json",
                            get=never, quote_fn=never, send=never, sleep=never)
    assert time.perf_counter() - t0 < 1.0
    assert out == {"status": "NO_REPORTERS", "iterations": 0, "alerts": [], "changed": False}
    assert not (tmp_path / "catalyst_state.json").exists()


def test_cli_no_reporters_exits_0_fast(tmp_path):
    env = {**os.environ, "SCANNER_DATA_DIR": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "gh_out")}
    t0 = time.perf_counter()
    p = subprocess.run([sys.executable, "-m", "scanner", "watch-earnings"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=30)
    elapsed = time.perf_counter() - t0
    assert p.returncode == 0 and '"status": "NO_REPORTERS"' in p.stdout
    assert (tmp_path / "gh_out").read_text() == "changed=false\n"
    assert sorted(x.name for x in tmp_path.iterdir()) == ["gh_out"]
    assert elapsed < 3.0, elapsed  # whole interpreter start + import + exit (measured ~0.6 s locally)


def earnings_env(tmp_path):
    rp = tmp_path / "todays_reporters.json"
    write_reporters(rp, [{"ticker": "ELF", "name": "e.l.f.", "cik": ELF}, {"ticker": "CROX", "name": "Crocs", "cik": CROX}])
    events, c, it = [], Clock(), {"n": -1}
    feed_elf = atom(entry("8-K", "e.l.f. Beauty", ELF, "Filer", "0001600033-26-000042", items=("2.02", "9.01")),
                    entry("8-K", "Other Co", OTHER, "Filer", "0009999999-26-000001", items=("2.02",)))
    crox_subs = {"filings": {"recent": {"form": ["8-K"], "accessionNumber": ["0001334036-26-000007"],
                                        "filingDate": ["2026-12-07"], "items": ["2.02,9.01"],
                                        "acceptanceDateTime": ["2026-12-07T16:06:00.000Z"]}}}

    def get(url):
        events.append(("get", url))
        if "getcurrent" in url:
            it["n"] += 1
            return Resp(feed_elf)
        if f"CIK{CROX:010d}" in url:   # CROX's 8-K reaches the submissions JSON on the 3rd pass
            return Resp(data=crox_subs if it["n"] >= 2 else {"filings": {"recent": {}}})
        raise AssertionError(url)
    moves = {"ELF": lambda: 6.2, "CROX": lambda: 3.0 if it["n"] < 3 else 7.5}

    def quote(t):
        events.append(("quote", t))
        return {"pct": moves[t](), "last": 100.0, "ref_close": 95.0, "as_of": "2026-12-07T16:06-05:00"}

    def send(title, body):
        events.append(("send", title))
        return 1
    return rp, events, c, get, quote, send


def test_8k_item_202_plus_5pct_pushes_before_saving_and_loop_exits_when_all_alerted(tmp_path, monkeypatch):
    rp, events, c, get, quote, send = earnings_env(tmp_path)
    sp = tmp_path / "catalyst_state.json"
    real_save = store.save
    monkeypatch.setattr(store, "save", lambda st, path=None: (events.append(("save", sorted(st["alerted"]))), real_save(st, path)))
    out = fw.watch_earnings(now_fn=lambda: NOW, reporters_file=rp, state_path=sp, get=get, quote_fn=quote, send=send,
                            clock=c, sleep=c.sleep, duration_minutes=75, interval_seconds=15)
    k_elf, k_crox = "EARNINGS_8K:ELF:0001600033-26-000042", "EARNINGS_8K:CROX:0001334036-26-000007"
    assert out["alerts"] == [k_elf, k_crox] and out["pending"] == [] and out["changed"] is True
    assert out["iterations"] == 4                     # early exit on the 4th pass, not 75 minutes of polling
    assert c.sleeps == [15, 15, 15]                   # warm 15 s cadence
    key = [e for e in events if e[0] in ("send", "save")]
    assert key == [("send", "[POST-JUMP | PEAD] EARNINGS 8-K ELF +6.2%"), ("save", [k_elf]),
                   ("send", "[POST-JUMP | PEAD] EARNINGS 8-K CROX +7.5%"), ("save", [k_crox, k_elf])]  # push, then state
    assert [e for e in events if e == ("quote", "ELF")] == [("quote", "ELF")]          # ELF dropped once alerted
    assert not any(f"CIK{ELF:010d}" in e[1] for e in events if e[0] == "get")          # Atom hit: no extra request
    assert set(store.load(sp)["alerted"]) == {k_elf, k_crox}


def test_each_filing_alerts_once_across_sessions(tmp_path):
    rp, events, c, get, quote, send = earnings_env(tmp_path)
    sp = tmp_path / "catalyst_state.json"
    first = fw.watch_earnings(now_fn=lambda: NOW, reporters_file=rp, state_path=sp, get=get, quote_fn=quote, send=send,
                              clock=c, sleep=c.sleep)
    assert len(first["alerts"]) == 2
    # the 22:15 re-run / a restarted job sees both filings again: stamped in catalyst_state.json,
    # so no quote, no push, and the loop ends on its first pass
    both = atom(entry("8-K", "e.l.f.", ELF, "Filer", "0001600033-26-000042", items=("2.02",)),
                entry("8-K", "Crocs", CROX, "Filer", "0001334036-26-000007", items=("2.02",)))
    out = fw.watch_earnings(now_fn=lambda: NOW, reporters_file=rp, state_path=sp, get=lambda u: Resp(both),
                            quote_fn=never, send=never, clock=Clock(), sleep=never)
    assert out["alerts"] == [] and out["iterations"] == 1 and out["pending"] == [] and out["changed"] is False


# ---------- 3) insider warm loop ----------

def form4_xml(owner_cik, name, d, code, shares, price, director=True):
    return f"""<?xml version="1.0"?><ownershipDocument>
<issuer><issuerCik>{ELF:010d}</issuerCik><issuerTradingSymbol>ELF</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerCik>{owner_cik}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>{'true' if director else 'false'}</isDirector></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction><transactionDate><value>{d}</value></transactionDate>
<transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>{shares}</value></transactionShares>
<transactionPricePerShare><value>{price}</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>{'D' if code in ('S', 'F') else 'A'}</value></transactionAcquiredDisposedCode>
</transactionAmounts></nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""


def insider_env(feeds, docs):
    """feeds: Atom XML per pass; docs: accession -> Form 4 XML."""
    events, it = [], {"n": -1}

    def get(url):
        events.append(("get", url))
        if "getcurrent" in url:
            assert "type=4" in url
            if "start=0" in url:
                it["n"] += 1
            return Resp(feeds[min(it["n"], len(feeds) - 1)] if "start=0" in url else atom())
        acc = next(a for a in docs if a.replace("-", "") in url)
        if url.endswith("index.json"):
            return Resp(data={"directory": {"item": [{"name": f"{acc}-index.html"}, {"name": "form4.xml"}]}})
        return Resp(docs[acc])

    def send(title, body):
        events.append(("send", title, body))
        return 1
    return events, get, send


A1, A2, A3, AX = "0001-26-000001", "0002-26-000002", "0003-26-000003", "0009-26-000009"
CS = [{"ticker": "ELF", "geo": "US"}, {"ticker": "W7L.L", "geo": "GB"}]


def test_form4_atom_loop_matches_universe_ciks_and_fires_on_completed_cluster(tmp_path, monkeypatch):
    sp = tmp_path / "catalyst_state.json"
    docs = {A1: form4_xml("0001", "Jane Doe", "2026-12-05", "P", 1000, 60.0),
            A2: form4_xml("0002", "John Roe", "2026-12-07", "P", 1000, 55.0),
            A3: form4_xml("0003", "Ann Poe", "2026-12-07", "S", 5000, 55.0),       # a sale never counts
            AX: form4_xml("0009", "Not Ours", "2026-12-07", "P", 99999, 50.0)}
    pass0 = atom(entry("4", "DOE JANE", 1, "Reporting", A1), entry("4", "e.l.f.", ELF, "Issuer", A1),
                 entry("4", "Unrelated Inc", OTHER, "Issuer", AX))                  # not a universe CIK
    pass2 = atom(entry("4", "e.l.f.", ELF, "Issuer", A2), entry("4", "e.l.f.", ELF, "Issuer", A3)) + ""
    pass2 = pass2.replace("</feed>", entry("4", "e.l.f.", ELF, "Issuer", A1) + "</feed>")  # overlap: no paging
    events, get, send = insider_env([pass0, pass0, pass2, pass2], docs)
    order = []
    real_save = store.save
    monkeypatch.setattr(store, "save", lambda st, path=None: (order.append("save"), real_save(st, path)))
    c = Clock()
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=CS, cik_lookup=lambda: {"ELF": ELF}, state_path=sp,
                            get=get, send=lambda t, b: (order.append("send"), send(t, b))[1],
                            clock=c, sleep=c.sleep, duration_minutes=2, interval_seconds=30)
    assert out["iterations"] == 4 and c.sleeps == [30, 30, 30]
    sends = [e for e in events if e[0] == "send"]
    assert len(sends) == 1 and sends[0][1] == "[PRE-JUMP | INSIDER_CLUSTER] ELF"
    assert "Next earnings: DATA_MISSING" in sends[0][2]
    rows = (tmp_path / "insider_ledger.csv").read_text().splitlines()      # beside insider state, not data/
    assert len(rows) == 2 and ",ELF,INSIDER_CLUSTER," in rows[1]
    assert "2 insiders bought $115,000" in sends[0][2] and "Exit 2027-02-05" in sends[0][2]
    assert order[:2] == ["send", "save"]                                             # push before state
    fetched = [e[1] for e in events if e[0] == "get" and "Archives" in e[1]]
    assert not any(AX.replace("-", "") in u for u in fetched)                       # unrelated CIK never fetched
    assert sum(A1.replace("-", "") in u for u in fetched) == 2                       # index.json + xml, once only
    st = store.load(sp)
    assert st["alerted"] == {"INSIDER_CLUSTER:ELF": "2026-12-07"} and set(st["form4_seen"]) == {A1, A2, A3}
    assert [b["owner"] for b in st["insider_buys"]["ELF"]] == ["Jane Doe", "John Roe"]


def test_insider_tracker_seeded_by_the_evening_scan_and_deduped(tmp_path):
    sp = tmp_path / "catalyst_state.json"
    seed = insider.cluster("ELF", [{"owner_cik": "0001", "owner": "Jane Doe", "role": "CEO", "date": date(2026, 11, 20),
                                    "shares": 2000.0, "price": 40.0, "usd": 80000.0}], TODAY)
    store.save({"alerted": {}, "insider_buys": {"ELF": seed["buys"]}}, sp)
    docs = {A2: form4_xml("0002", "John Roe", "2026-12-07", "P", 500, 50.0)}
    events, get, send = insider_env([atom(entry("4", "e.l.f.", ELF, "Issuer", A2))], docs)
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=CS, cik_lookup=lambda: {"ELF": ELF}, state_path=sp,
                            get=get, send=send, clock=Clock(), sleep=lambda s: None, max_iterations=3)
    assert out["alerts"] == ["INSIDER_CLUSTER:ELF"] and len([e for e in events if e[0] == "send"]) == 1
    # a new purchase the next day, inside the 30-day dedupe: tracked, no second push
    docs2 = {"0004-26-000004": form4_xml("0004", "Ann Poe", "2026-12-08", "P", 1000, 50.0)}
    events2, get2, send2 = insider_env([atom(entry("4", "e.l.f.", ELF, "Issuer", "0004-26-000004"))], docs2)
    out = fw.watch_insiders(now_fn=lambda: NOW + timedelta(days=1), companies=CS, cik_lookup=lambda: {"ELF": ELF},
                            state_path=sp, get=get2, send=never, clock=Clock(), sleep=lambda s: None, max_iterations=2)
    assert out["alerts"] == [] and out["changed"] is True
    assert len(store.load(sp)["insider_buys"]["ELF"]) == 3


def test_insider_session_without_activity_changes_nothing(tmp_path):
    sp = tmp_path / "catalyst_state.json"
    store.save({"alerted": {}, "form4_seen": {}, "insider_buys": {}}, sp)
    before = sp.read_bytes()
    events, get, send = insider_env([atom(entry("4", "Unrelated Inc", OTHER, "Issuer", AX))], {AX: ""})
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=CS, cik_lookup=lambda: {"ELF": ELF}, state_path=sp,
                            get=get, send=never, clock=Clock(), sleep=lambda s: None, max_iterations=5)
    assert out["changed"] is False and sp.read_bytes() == before   # -> the workflow commits nothing


# ---------- dry run ----------

def test_dry_run_is_one_read_only_pass_with_no_pushes(tmp_path, capsys):
    rp, events, c, get, quote, send = earnings_env(tmp_path)
    sp = tmp_path / "catalyst_state.json"
    store.save({"alerted": {"PEAD_BREAKOUT:AOUT": "2026-12-06"}}, sp)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    out = fw.watch_earnings(now_fn=lambda: NOW, reporters_file=rp, state_path=sp, get=get, quote_fn=quote, send=never,
                            clock=c, sleep=never, dry_run=True, duration_minutes=120, max_iterations=50)
    assert out["iterations"] == 1 and out["alerts"] == ["EARNINGS_8K:ELF:0001600033-26-000042"]
    assert "[dry-run] would push (urgent): [POST-JUMP | PEAD] EARNINGS 8-K ELF +6.2%" in capsys.readouterr().out

    docs = {A1: form4_xml("0001", "Jane Doe", "2026-12-05", "P", 1000, 60.0),
            A2: form4_xml("0002", "John Roe", "2026-12-07", "P", 1000, 55.0)}
    _, iget, _ = insider_env([atom(entry("4", "e.l.f.", ELF, "Issuer", A1), entry("4", "e.l.f.", ELF, "Issuer", A2))], docs)
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=CS, cik_lookup=lambda: {"ELF": ELF}, state_path=sp,
                            get=iget, send=never, clock=Clock(), sleep=never, dry_run=True, max_iterations=99)
    assert out["iterations"] == 1 and out["alerts"] == ["INSIDER_CLUSTER:ELF"]

    doc = fw.prepare_reporters(now=NOW, companies=[{"ticker": "ELF", "geo": "US"}], earnings_fn=lambda t: [NOW],
                               cik_lookup=lambda: {"ELF": ELF}, path=rp, dry_run=True)
    assert [t["ticker"] for t in doc["tickers"]] == ["ELF"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before            # nothing written anywhere


# ---------- state merge + evening seeding ----------

def test_merge_keeps_both_jobs_stamps():
    base = {"alerted": {"PEAD_BREAKOUT:AOUT": "2026-12-04"}, "last_run": {"run_utc": "evening"},
            "insider_buys": {"ELF": [{"owner": "a", "date": "2026-12-01"}]}}
    ours = {"alerted": {"EARNINGS_8K:ELF:x": "2026-12-07", "PEAD_BREAKOUT:AOUT": "2026-12-01"},
            "form4_seen": {"acc": "2026-12-07"}, "last_run": {"run_utc": "stale"},
            "insider_buys": {"ELF": [{"owner": "a", "date": "2026-12-01"}, {"owner": "b", "date": "2026-12-07"}]}}
    m = store.merge(base, ours)
    assert m["alerted"] == {"PEAD_BREAKOUT:AOUT": "2026-12-04", "EARNINGS_8K:ELF:x": "2026-12-07"}
    assert m["form4_seen"] == {"acc": "2026-12-07"} and m["last_run"] == {"run_utc": "evening"}
    assert [b["owner"] for b in m["insider_buys"]["ELF"]] == ["a", "b"]


def test_evening_scan_seeds_the_insider_tracker(tmp_path):
    res = insider.cluster("ELF", [{"owner_cik": "1", "owner": "Jane", "role": "CEO", "date": date(2026, 12, 1),
                                   "shares": 100.0, "price": 50.0, "usd": 5000.0}], TODAY)
    run.scan(now=NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={},
             pead_fn=lambda c, n, cfg: {"ticker": "ELF", "type": "PEAD_BREAKOUT", "status": "NO_SIGNAL"},
             insider_fn=lambda c, d, cfg: res, send=never, data_dir=tmp_path)
    assert store.load(tmp_path / "insider_state.json")["insider_buys"]["ELF"][0]["date"] == "2026-12-01"
    assert "insider_buys" not in store.load(tmp_path / "pead_state.json")


@pytest.mark.proven_edge
def test_insider_watch_fires_single_large_for_one_director_buying_250k(tmp_path):
    sp = tmp_path / "insider_state.json"
    docs = {A1: form4_xml("0001", "Jane Doe", "2026-12-07", "P", 5000, 60.0)}           # one director, $300k
    events, get, send = insider_env([atom(entry("4", "e.l.f.", ELF, "Issuer", A1))], docs)
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=CS, cik_lookup=lambda: {"ELF": ELF}, state_path=sp,
                            get=get, send=send, clock=Clock(), sleep=lambda s: None, max_iterations=1)
    sends = [e for e in events if e[0] == "send"]
    assert out["alerts"] == ["INSIDER_SINGLE_LARGE:ELF"] and sends[0][1] == "[PRE-JUMP | INSIDER_SINGLE_LARGE] ELF"
    assert "Single insider bought $300,000" in sends[0][2]
    assert ",ELF,INSIDER_SINGLE_LARGE," in (tmp_path / "insider_ledger.csv").read_text()


# ---------- [PRE-JUMP | MATERIAL_8K]: 8-K Item 1.01 / 7.01 / 8.01 + >= +5% on >= 2.0x volume ----------

def bars(last_close=10.8, last_vol=2500, prior_close=10.0, n=30, day=TODAY):
    """n prior sessions at prior_close / 1,000 shares, then the latest session."""
    days = [day - timedelta(days=n - i) for i in range(n)]
    return [(d, prior_close, 1000.0) for d in days] + [(day, last_close, float(last_vol))]


@pytest.mark.parametrize("items, want", [
    (["1.01", "9.01"], ["1.01"]), (["7.01"], ["7.01"]), (["8.01", "7.01", "1.01"], ["1.01", "7.01", "8.01"]),
    (["2.02", "7.01", "9.01"], []),            # an earnings release furnished under 7.01 is EARNINGS_8K, not material
    (["5.02"], []), ([], [])])
def test_material_items_are_1_01_7_01_8_01_and_never_earnings(items, want):
    assert fw.material_items(items) == want


def test_day_move_is_latest_session_vs_prior_close_and_30_session_volume():
    m = fw.day_move(bars())
    assert (m["pct"], m["volume_multiple"], m["ref_close"], m["session"]) == (8.0, 2.5, 10.0, TODAY.isoformat())
    assert fw.day_move(bars(n=5)) is None                       # too little history: no average to compare to


@pytest.mark.parametrize("close, vol, status", [
    (10.5, 2000, "HIT"),                   # +5.0% on 2.0x: both boundaries pass
    (10.49, 5000, "NO_SIGNAL"),            # +4.9%
    (12.0, 1990, "NO_SIGNAL"),             # 1.99x volume
    (9.0, 9000, "NO_SIGNAL")])             # down move
def test_material_signal_needs_5pct_on_2x_volume(close, vol, status):
    f = {"items": ["8.01"], "filed": TODAY.isoformat(), "accession": "0001-26-000101", "link": "https://x"}
    assert fw.material_signal("ELF", f, fw.day_move(bars(close, vol)))["status"] == status


def test_material_signal_edge_cases():
    f = {"items": ["1.01"], "filed": TODAY.isoformat(), "accession": "a"}
    assert fw.material_signal("ELF", f, None)["status"] == "DATA_MISSING"
    early = fw.material_signal("ELF", {**f, "filed": (TODAY + timedelta(days=1)).isoformat()}, fw.day_move(bars()))
    assert early["status"] == "NO_SIGNAL" and "before the filing" in early["reason"]


ELF_8K_TEXT = ("<html><body>Item 1.01 Entry into a Material Definitive Agreement. On December 7, 2026, e.l.f. "
               "Beauty, Inc. entered into a multi-year distribution agreement with a national retailer under which "
               "the Company's products will be carried in every store. Item 9.01 Exhibits. " + "x " * 120 + "</body></html>")
ROUTINE_8K_TEXT = ("Item 1.01 Entry into a Material Definitive Agreement. The Company entered into Amendment No. 2 to "
                   "its Credit Agreement, extending the revolving facility maturity. " + "x " * 120)


def material_env(feed8k, text=ELF_8K_TEXT):
    events = []

    def get(url):
        events.append(("get", url))
        if "/Archives/edgar/data/" in url and url.endswith(".txt"):
            return Resp(text)
        assert "getcurrent" in url
        return Resp(feed8k if "type=8-K" in url else atom())

    def send(title, body):
        events.append(("send", title, body))
        return 1
    return events, get, send


M1, M2, M3, M4 = "0001600033-26-000101", "0001600033-26-000102", "0009999999-26-000103", "0001334036-26-000104"


@pytest.mark.proven_edge
def test_insider_loop_polls_8k_feed_and_fires_material_8k_once_confirmed(tmp_path, monkeypatch):
    sp = tmp_path / "insider_state.json"
    feed = atom(entry("8-K", "e.l.f. Beauty", ELF, "Filer", M1, items=("1.01", "9.01")),   # material agreement
                entry("8-K", "e.l.f. Beauty", ELF, "Filer", M2, items=("2.02", "7.01")),   # earnings: not material
                entry("8-K", "Unrelated Inc", OTHER, "Filer", M3, items=("8.01",)),        # not a universe CIK
                entry("8-K", "Crocs", CROX, "Filer", M4, items=("5.02",)))                 # officer change only
    events, get, send = material_env(feed)
    moves = iter([bars(10.3, 3000), bars(10.8, 2500)])           # +3% first (held), then +8% on 2.5x
    asked = []
    order = []
    real_save = store.save
    monkeypatch.setattr(store, "save", lambda st, path=None: (order.append(("save", Path(path).name)),
                                                              real_save(st, path)))
    c = Clock()
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=[{"ticker": "ELF", "geo": "US"}, {"ticker": "CROX", "geo": "US"}],
                            cik_lookup=lambda: {"ELF": ELF, "CROX": CROX}, state_path=sp, get=get,
                            send=lambda t, b: (order.append(("send",)), send(t, b))[1], clock=c, sleep=c.sleep,
                            duration_minutes=12, interval_seconds=60, material=True,
                            bars_fn=lambda t: asked.append(t) or next(moves), earnings_fn=lambda t, n: 20)
    assert asked == ["ELF", "ELF"]                    # rechecked once after 5 min, never for CROX / OTHER / earnings
    sends = [e for e in events if e[0] == "send"]
    assert len(sends) == 1
    assert sends[0][1] == "[PRE-JUMP | MATERIAL_8K] ELF +8.0% · PRE_EARNINGS_WINDOW (20d to earnings)"
    body = sends[0][2]
    assert "8-K Item 1.01 Entry into a Material Definitive Agreement filed 2026-12-07" in body
    assert "Price 10.80 vs prior close 10.00 (+8.0%) on 2.5x 30-session average volume" in body
    assert f"AccNo {M1}" in body
    assert order[:2] == [("send",), ("save", "material_8k_state.json")]        # push before state
    assert store.load(tmp_path / "material_8k_state.json")["alerted"] == {"MATERIAL_8K:ELF": "2026-12-07"}
    rows = list(csv.DictReader(open(tmp_path / "material_8k_ledger.csv", encoding="utf-8")))
    assert [(r["ticker"], r["type"], r["items"], r["accession"], r["move_pct"], r["volume_multiple"], r["source"])
            for r in rows] == [("ELF", "MATERIAL_8K", "1.01", M1, "8.0", "2.5", "atom")]
    assert out["alerts"] == ["MATERIAL_8K:ELF"] and out["changed"] is True and out["material_8k_filings"] == 1
    assert store.load(sp)["alerted"] == {}                                      # insider state untouched


@pytest.mark.proven_edge
def test_material_8k_is_off_unless_asked_and_dedupes_for_30_days(tmp_path):
    feed = atom(entry("8-K", "e.l.f. Beauty", ELF, "Filer", M1, items=("8.01",)))
    events, get, send = material_env(feed)
    kw = dict(now_fn=lambda: NOW, companies=[{"ticker": "ELF", "geo": "US"}], cik_lookup=lambda: {"ELF": ELF},
              state_path=tmp_path / "insider_state.json", clock=Clock(), sleep=lambda s: None, max_iterations=1)

    def form4_only(url):
        assert "type=8-K" not in url, "material=False must not poll the 8-K feed"
        return Resp(atom())
    fw.watch_insiders(get=form4_only, send=never, bars_fn=never, **kw)
    fw.watch_insiders(get=get, send=send, bars_fn=lambda t: bars(), material=True, **kw)
    assert len([e for e in events if e[0] == "send"]) == 1
    out = fw.watch_insiders(get=get, send=never, bars_fn=never, material=True,
                            **{**kw, "now_fn": lambda: NOW + timedelta(days=29)})
    assert out["alerts"] == []


@pytest.mark.proven_edge
def test_material_8k_dry_run_pushes_nothing_and_writes_nothing(tmp_path, capsys):
    events, get, send = material_env(atom(entry("8-K", "e.l.f. Beauty", ELF, "Filer", M1, items=("7.01",))))
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=[{"ticker": "ELF", "geo": "US"}], cik_lookup=lambda: {"ELF": ELF},
                            state_path=tmp_path / "insider_state.json", get=get, send=never, clock=Clock(),
                            sleep=lambda s: None, material=True, bars_fn=lambda t: bars(), dry_run=True)
    assert "[dry-run] would push (urgent): [PRE-JUMP | MATERIAL_8K] ELF +8.0%" in capsys.readouterr().out
    assert out["changed"] is False and list(tmp_path.iterdir()) == []


def subs_8k(rows):
    """data.sec.gov submissions JSON with (form, accession, filed, items, doc) rows."""
    cols = ["form", "accessionNumber", "filingDate", "items", "primaryDocument"]
    return {"filings": {"recent": {c: [r[i] for r in rows] for i, c in enumerate(cols)}}}


def test_material_8ks_from_submissions_last_3_days():
    s = subs_8k([("8-K", "a1", "2026-12-07", "8.01,9.01", "d1.htm"), ("8-K", "a2", "2026-12-04", "1.01", "d2.htm"),
                 ("8-K", "a3", "2026-12-03", "7.01", "d3.htm"),            # 4 days old
                 ("8-K", "a4", "2026-12-07", "2.02,7.01", "d4.htm"),       # earnings
                 ("10-Q", "a5", "2026-12-07", "", "d5.htm")])
    assert [(f["accession"], f["items"]) for f in fw.material_8ks_from_submissions(s, TODAY)] == [
        ("a1", ["8.01"]), ("a2", ["1.01"])]


@pytest.mark.proven_edge
def test_evening_catalyst_scan_sweeps_material_8ks(tmp_path):
    subs = subs_8k([("8-K", "0001600033-26-000101", "2026-12-07", "1.01,9.01", "elf8k.htm")])

    def check(c, d):
        return fw.material_check(c, d, get=lambda u: Resp(ELF_8K_TEXT if u.endswith(".txt") else "", data=subs),
                                 bars_fn=lambda t: bars(10.6, 2200),
                                 cik_lookup=lambda t: ELF)
    sent = []
    out = run.scan(now=NOW, companies=[{"ticker": "ELF", "geo": "US"}, {"ticker": "W7L.L", "geo": "GB"}], cfg={},
                   pead_fn=lambda c, n, cfg: {"ticker": c["ticker"], "type": "PEAD_BREAKOUT", "status": "NO_SIGNAL"},
                   insider_fn=lambda c, d, cfg: {"ticker": c["ticker"], "type": "INSIDER_CLUSTER", "status": "NO_SIGNAL"},
                   material_fn=check, send=lambda t, b: sent.append((t, b)) or 1, data_dir=tmp_path,
                   earnings_fn=lambda t, n: 60)
    assert [t for t, _ in sent] == ["[PRE-JUMP | MATERIAL_8K] ELF +6.0%"]
    assert "https://www.sec.gov/Archives/edgar/data/1600033/000160003326000101/elf8k.htm" in sent[0][1]
    assert out["summary"]["material_8k"] == {"hits": 1, "data_missing": 1}        # W7L.L: no 8-Ks for a UK listing
    assert store.load(tmp_path / "material_8k_state.json")["alerted"] == {"MATERIAL_8K:ELF": "2026-12-07"}
    row, = csv.DictReader(open(tmp_path / "material_8k_ledger.csv", encoding="utf-8"))
    assert (row["items"], row["move_pct"], row["volume_multiple"], row["source"]) == ("1.01", "6.0", "2.2", "submissions")
    assert "material 8-K hits 1" in run.report(out)
    # nothing material -> NO_SIGNAL, and a submissions failure is DATA_MISSING, never a crash
    assert fw.material_check({"ticker": "ELF", "geo": "US"}, TODAY, get=lambda u: Resp(data=subs_8k([])),
                             bars_fn=never, cik_lookup=lambda t: ELF)["status"] == "NO_SIGNAL"
    assert fw.material_check({"ticker": "ELF", "geo": "US"}, TODAY, get=never, bars_fn=never,
                             cik_lookup=lambda t: ELF)["status"] == "DATA_MISSING"


@pytest.mark.parametrize("text, status, why", [
    (ELF_8K_TEXT, "HIT", "distribution agreement"),
    ("Item 7.01. The Company raised its full-year net sales guidance to 12% growth. " + "x " * 120, "HIT", "guidance"),
    ("Item 8.01. The Company will expand distribution to 2,000 additional doors. " + "x " * 120, "HIT", "distribution"),
    ("Item 8.01. The new line will roll out nationwide in January. " + "x " * 120, "HIT", "nationwide"),
    ("Item 1.01. The Company signed a licensing agreement with Disney. " + "x " * 120, "HIT", "licensing agreement"),
    ("Item 8.01. The products will be available at Walmart from March. " + "x " * 120, "HIT", "Walmart"),
    (ROUTINE_8K_TEXT, "NO_SIGNAL", "routine"),
    ("Item 8.01. The Board declared a quarterly cash dividend of $0.25 per share. " + "x " * 120, "NO_SIGNAL", "routine"),
    ("Item 8.01. The Board authorized a new $500 million share repurchase program. " + "x " * 120, "NO_SIGNAL", "routine"),
    ("Item 7.01. Jane Doe was appointed to the Board of Directors effective today. " + "x " * 120, "NO_SIGNAL", "routine"),
    ("Item 7.01. The Company furnishes its investor presentation as Exhibit 99.1. " + "x " * 120, "NO_SIGNAL", "routine"),
    ("Item 8.01. The Company relocated its headquarters within Austin. " + "x " * 120, "NO_SIGNAL", "no commercial"),
    ("", "DATA_MISSING", "unavailable")])
def test_8k_text_keeps_commercial_catalysts_and_drops_routine_noise(text, status, why):
    v = fw.classify_8k_text(text)
    assert v["status"] == status and why.lower() in (v.get("catalyst") or v.get("reason") or "").lower()


def test_material_8k_needs_commercial_text_and_no_30d_run_up():
    f = {"items": ["1.01"], "filed": TODAY.isoformat(), "accession": M1, "link": "https://x"}
    hit = fw.material_signal("ELF", f, fw.day_move(bars()))
    assert hit["status"] == "HIT" and hit["run_30d_pct"] == 0.0
    ok = fw.confirm_material(hit, ELF, lambda u: Resp(ELF_8K_TEXT))
    assert ok["status"] == "HIT" and "distribution agreement" in ok["catalyst"]
    assert "Catalyst: distribution agreement (30d before: +0.0%)" in fw.material_alert(ok)[1]
    routine = fw.confirm_material(hit, ELF, lambda u: Resp(ROUTINE_8K_TEXT))
    assert routine["status"] == "NO_SIGNAL" and routine["final"] is True
    assert fw.confirm_material(hit, ELF, never)["status"] == "DATA_MISSING"       # no text: never fires blind
    # +20% over the 30 sessions before the filing-day move: Wall Street already noticed
    ran = [(d, 10.0 if i < 10 else 12.0, v) for i, (d, _, v) in enumerate(bars()[:-1])] + [bars(12.96, 2500)[-1]]
    m = fw.day_move(ran)
    assert m["run_30d_pct"] > 15
    late = fw.confirm_material(fw.material_signal("ELF", f, m), ELF, lambda u: Resp(ELF_8K_TEXT))
    assert late["status"] == "NO_SIGNAL" and "already ran" in late["reason"]


def test_live_8k_pass_drops_routine_filings_for_good(tmp_path):
    events, get, send = material_env(atom(entry("8-K", "e.l.f. Beauty", ELF, "Filer", M1, items=("1.01",))),
                                     text=ROUTINE_8K_TEXT)
    asked = []
    c = Clock()
    out = fw.watch_insiders(now_fn=lambda: NOW, companies=[{"ticker": "ELF", "geo": "US"}], cik_lookup=lambda: {"ELF": ELF},
                            state_path=tmp_path / "insider_state.json", get=get, send=send, clock=c, sleep=c.sleep,
                            duration_minutes=12, interval_seconds=60, material=True,
                            bars_fn=lambda t: asked.append(t) or bars(), earnings_fn=lambda t, n: 60)
    assert out["alerts"] == [] and asked == ["ELF"]          # checked once, then dropped: the text will not change
    assert not [e for e in events if e[0] == "send"]


def test_merge_dir_and_workflow_carry_the_material_8k_files(tmp_path):
    ours, base = tmp_path / "ours", tmp_path / "data"
    ours.mkdir()
    base.mkdir()
    store.save({"alerted": {"MATERIAL_8K:ELF": "2026-12-07"}}, store.state_path(store.MATERIAL, ours))
    store.save({"alerted": {"MATERIAL_8K:CROX": "2026-12-05"}}, store.state_path(store.MATERIAL, base))
    assert "material_8k_state.json" in store.merge_dir(ours, base)
    assert set(store.load(store.state_path(store.MATERIAL, base))["alerted"]) == {"MATERIAL_8K:ELF", "MATERIAL_8K:CROX"}
    wf = (ROOT / ".github/workflows/fast-catalyst-watch.yml").read_text(encoding="utf-8")
    assert wf.count("data/material_8k_state.json data/material_8k_ledger.csv") == 2


def test_cli_watch_insiders_turns_the_material_8k_poll_on(monkeypatch):
    from scanner import __main__ as cli
    seen = {}
    monkeypatch.setattr(fw, "watch_insiders", lambda **kw: seen.update(kw) or {"changed": False})
    assert cli.main(["watch-insiders", "--dry-run", "--max-iterations", "1"]) == 0
    assert seen["material"] is True and seen["dry_run"] is True
