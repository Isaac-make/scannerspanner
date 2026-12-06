"""UK RNS wire checker, US options sweep checker, short-squeeze multiplier and the 5-source
Confluence Engine. No network: Investegate, yfinance and ntfy are injected or stubbed."""
import csv
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

from scanner import config, confluence, timing
from scanner.catalysts import DATA_MISSING, HIT, INSIDER_CLUSTER, NO_SIGNAL, PEAD_BREAKOUT
from scanner.catalysts import options_flow as opt
from scanner.catalysts import run as catalysts
from scanner.catalysts import squeeze, store
from scanner.catalysts import uk_rns as rns
from scanner.commerce import run as commerce
from tests import test_commerce as tc

NOW = datetime(2026, 12, 7, 7, 5, tzinfo=timezone.utc)      # Monday 07:05 UTC (07:05 London, GMT)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def no_yfinance_earnings(monkeypatch):
    monkeypatch.setattr(timing, "next_earnings_days", lambda t, now=None: None)


def never(*a, **k):
    raise AssertionError("must not be called")


def snapshot(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir()) if p.is_file()}


# ================================================================ 1) UK RNS: upgrades

@pytest.mark.parametrize("text", [
    "Trading Update. Group revenue for the year is now expected to be ahead of market expectations.",
    "The Board now expects adjusted PBT to be ahead of Board expectations for FY27.",
    "Performance has been strong and results will be ahead of expectations.",
    "Following a strong Christmas we have raised guidance for the full year.",
    "Full-year profit will be ahead of current market expectations. Further details are set out below.",
])
def test_upgrade_language_is_a_hit(text):
    u = rns.upgrade(text)
    assert u["status"] == HIT and "expectations" in u["evidence"] + u["phrase"] or "guidance" in u["phrase"]


@pytest.mark.parametrize("text, why", [
    ("Trading Update. Results for the year are in line with market expectations.", "no upgrade"),
    ("Revenue was ahead of expectations last quarter but profit is in line with guidance.", "in line"),
    ("Sales ahead of expectations. Adjusted EBITDA is expected to be in line with market expectations.", "mixed"),
    ("Revenue ahead of expectations; margin below market expectations.", "mixed"),
    ("Profit came in below expectations, though H2 should be ahead of expectations.", "in line"),
])
def test_in_line_or_below_is_never_an_upgrade(text, why):
    assert rns.upgrade(text)["status"] == NO_SIGNAL


# ================================================================ 1) UK RNS: PDMR purchases

def mar(nature, prices, aggregated="As above"):
    return (f"4. Details of the transaction(s) a) Description of the financial instrument Ordinary shares "
            f"b) Nature of the transaction {nature} c) Price(s) and volume(s) {prices} "
            f"d) Aggregated information {aggregated} e) Date of the transaction 20 October 2026 "
            f"f) Place of the transaction London Stock Exchange")


@pytest.mark.parametrize("text, value", [
    (mar("Purchase of ordinary shares", "Price (GBP) Volume 1. 9.355 23,800"), 222649.0),         # Fevertree layout
    (mar("Market purchase of shares", "Price(s) Volume(s) 55.0p 100,000"), 55000.0),               # pence
    (mar("Acquisition of Ordinary Shares", "Price(s) Volume(s) £1.20 25,000 £1.25 20,000"), 55000.0),  # 2 fills
    (mar("Purchase of shares", "Price(s) Volume(s) GBP 2.50 20,000"), 50000.0),                     # exactly £50k
    (mar("Purchase of ordinary shares", "Price(s) Volume(s) £0.80 40,000")
     + " " + mar("Purchase of ordinary shares", "Price(s) Volume(s) £0.80 30,000"), 56000.0),       # two directors
])
def test_pdmr_open_market_buy_of_50k_or_more_is_a_hit(text, value):
    p = rns.pdmr_buy(text)
    assert p["status"] == HIT and p["value_gbp"] == value


@pytest.mark.parametrize("text, status", [
    (mar("Acquisition of Ordinary Shares", "Price(s) Volume(s) £0.68 22,500", "22,500 £15,300"), NO_SIGNAL),  # Naked Wines: £15,300
    (mar("Purchase of shares in accordance with the Directors' Remuneration Policy.",
         "Price(s) Volume(s) £0.947 200,000"), NO_SIGNAL),                                       # PZ Cussons: policy
    (mar("Purchase of Partnership Shares under the SIP Award of Matching Shares under the SIP",
         "Price(s) Volume(s) 1. 63.2p 238 2. Nil 238"), NO_SIGNAL),                              # Dr Martens: SIP
    (mar("Grant of nil-cost options under the LTIP", "Price(s) Volume(s) Nil 500,000"), NO_SIGNAL),
    (mar("Exercise of options and sale of shares", "Price(s) Volume(s) £3.10 90,000"), NO_SIGNAL),
    (mar("Sale of ordinary shares", "Price(s) Volume(s) £3.10 90,000"), NO_SIGNAL),
    (mar("Purchase of ordinary shares", "Price(s) Volume(s) 2.50 30,000"), DATA_MISSING),         # unit unknown
    (mar("Purchase of ordinary shares", "Price(s) Volume(s) $2.50 30,000"), DATA_MISSING),        # not £
    (mar("Purchase of ordinary shares", "See aggregated information"), DATA_MISSING),
    ("Director/PDMR Shareholding. Jane Doe bought some shares today.", DATA_MISSING),           # no MAR block
])
def test_pdmr_exclusions_and_data_missing(text, status):
    p = rns.pdmr_buy(text)
    assert p["status"] == status, p


LIST_PAGE = """<table class="table-investegate"><tbody>
<tr><td>07 Dec 2026</td><td>07:00 AM</td><td><a class="regulatory source-RNS" href="x">RNS</a></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/acme--acme/trading-update/1">Trading Update</a></td></tr>
<tr><td>07 Dec 2026</td><td>07:00 AM</td><td><a class="regulatory source-RNS" href="x">RNS</a></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/acme--acme/director-pdmr-shareholding/2">Director/PDMR Shareholding</a></td></tr>
<tr><td>07 Dec 2026</td><td>04:30 PM</td><td><a class="regulatory source-RNS" href="x">RNS</a></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/acme--acme/later/3">Later Today</a></td></tr>
<tr><td>04 Dec 2026</td><td>07:00 AM</td><td><a class="regulatory source-RNS" href="x">RNS</a></td>
<td><a class="announcement-link" href="https://www.investegate.co.uk/announcement/rns/acme--acme/old/4">Old &amp; News</a></td></tr>
</tbody></table>"""
BODIES = {"/1": "<p>Trading <b>Update</b></p><p>Full-year revenue will be ahead of market expectations.</p>",
          "/2": "<div>" + mar("Purchase of ordinary shares", "Price (GBP) Volume 1. 9.355 23,800") + "</div>",
          "/3": "ahead of expectations", "/4": "ahead of expectations"}


class Resp:
    def __init__(self, text):
        self.text = text


def fake_get(urls, day=TODAY):
    page = LIST_PAGE.replace("07 Dec 2026", day.strftime("%d %b %Y"))   # this morning's rows on `day`

    def get(url):
        urls.append(url)
        if "/company/" in url:
            return Resp(page if "ACME" in url else "<html>no table</html>")
        return Resp(BODIES[url[url.rindex("/"):]])
    return get


def test_parse_list_converts_london_time_to_utc():
    rows = rns.parse_list(LIST_PAGE)
    assert [r["headline"] for r in rows] == ["Trading Update", "Director/PDMR Shareholding", "Later Today", "Old & News"]
    assert rows[0]["released_utc"] == datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc)    # GMT: same clock
    summer = rns.parse_list(LIST_PAGE.replace("07 Dec 2026", "15 Jun 2026"))
    assert summer[0]["released_utc"] == datetime(2026, 6, 15, 6, 0, tzinfo=timezone.utc)  # BST: 07:00 = 06:00Z


def test_rns_check_reads_only_this_mornings_announcements():
    urls = []
    r = rns.check({"ticker": "ACME.L"}, NOW, get=fake_get(urls), sleep=lambda s: None)
    assert urls == ["https://www.investegate.co.uk/company/ACME",
                    "https://www.investegate.co.uk/announcement/rns/acme--acme/trading-update/1",
                    "https://www.investegate.co.uk/announcement/rns/acme--acme/director-pdmr-shareholding/2"]
    assert [(s["type"], s.get("value_gbp")) for s in r["signals"]] == [("UK_RNS_UPGRADE", None), ("UK_PDMR_BUY", 222649.0)]


def test_rns_blocked_or_unreadable_page_is_data_missing():
    def blocked(url):
        resp = requests.Response()
        resp.status_code = 403
        raise requests.HTTPError(response=resp)
    r = rns.check({"ticker": "ACME.L"}, NOW, get=blocked, sleep=never)
    assert r["status"] == DATA_MISSING and r["reason"] == "Investegate HTTP 403" and r["signals"] == []
    r = rns.check({"ticker": "NONE.L"}, NOW, get=fake_get([]), sleep=never)
    assert r["status"] == DATA_MISSING and r["reason"] == "no announcement table"


def rns_scan(tmp_path, now=NOW, dry_run=False, sent=None):
    sent = [] if sent is None else sent
    return rns.scan(dry_run=dry_run, now=now, data_dir=tmp_path, get=fake_get([], now.date()), sleep=lambda s: None,
                    companies=[{"ticker": "ACME.L"}, {"ticker": "NONE.L"}, {"ticker": "ELF"}],
                    send=lambda t, b: sent.append((t, b)) or 1), sent


def test_rns_scan_pushes_records_and_dedupes_for_30_days(tmp_path):
    out, sent = rns_scan(tmp_path)
    assert [t for t, _ in sent] == ["[PRE-JUMP | UK_RNS_UPGRADE] ACME.L", "[PRE-JUMP | UK_PDMR_BUY] ACME.L"]
    assert "Director/PDMR open-market purchase: £222,649" in sent[1][1] and "Short interest: DATA_MISSING" in sent[1][1]
    assert out["summary"]["tickers"] == 2 and out["summary"]["data_missing"] == ["NONE.L"]   # US ticker skipped
    rows = list(csv.DictReader(open(tmp_path / "uk_rns_ledger.csv", encoding="utf-8")))
    assert [(r["type"], r["value_gbp"], r["squeeze"]) for r in rows] == [
        ("UK_RNS_UPGRADE", "", "DATA_MISSING"), ("UK_PDMR_BUY", "222649.0", "DATA_MISSING")]
    out, sent = rns_scan(tmp_path, now=NOW + timedelta(days=29))
    assert sent == [] and len(out["summary"]["duplicates_suppressed"]) == 2
    out, sent = rns_scan(tmp_path, now=NOW + timedelta(days=30))
    assert len(sent) == 2


# ================================================================ 2) US options sweep

def chain(cv=1200, coi=300, pv=200, expiry="2026-12-18", dte=11):
    return {"expiry": expiry, "dte": dte, "call_volume": cv, "call_oi": coi, "put_volume": pv}


def test_options_all_three_gates_pass():
    r = opt.evaluate("ELF", [chain(), chain(cv=300, coi=100, pv=100, expiry="2027-01-15", dte=39)], 4.2)
    assert r["status"] == HIT and r["call_volume"] == 1500 and r["call_oi"] == 400 and r["volume_oi_ratio"] == 3.75
    assert r["call_put_ratio"] == 5.0 and r["expiries"] == "2026-12-18;2027-01-15"


@pytest.mark.parametrize("chains, ret, failed", [
    ([chain(cv=499, coi=100, pv=100)], 0.0, ["call_volume"]),                   # 499 < 500 contracts
    ([chain(cv=900, coi=301, pv=100)], 0.0, ["volume_vs_oi"]),                  # 2.99x < 3.0x OI
    ([chain(cv=900, coi=300, pv=300)], 0.0, ["call_put"]),                      # C/P exactly 3.0 is not > 3.0
    ([chain(cv=900, coi=300, pv=200)], 10.01, ["muted_30d"]),                   # already rallied > +10%
])
def test_options_each_gate_fails_on_its_own(chains, ret, failed):
    r = opt.evaluate("ELF", chains, ret)
    assert r["status"] == NO_SIGNAL and [k for k, ok in r["gates"].items() if not ok] == failed


def test_options_boundaries_that_pass():
    assert opt.evaluate("ELF", [chain(cv=500, coi=166, pv=166)], 10.0)["status"] == HIT     # 500, 3.01x, C/P 3.01, +10%
    assert opt.evaluate("ELF", [chain(cv=900, coi=300, pv=0)], -5.0)["call_put_ratio"] == "inf"   # no puts traded


@pytest.mark.parametrize("chains, ret, why", [([], 1.0, "no option expiries"), ([chain(coi=0)], 1.0, "open interest"),
                                              ([chain()], None, "price history")])
def test_options_missing_data_is_data_missing(chains, ret, why):
    r = opt.evaluate("ELF", chains, ret)
    assert r["status"] == DATA_MISSING and why in r["reason"]


def test_near_term_is_7_to_45_dte_in_utc_and_30d_return():
    exps = ["2026-12-13", "2026-12-14", "2027-01-21", "2027-01-22", "bad"]
    assert opt.near_term(exps, TODAY) == [("2026-12-14", 7), ("2027-01-21", 45)]
    assert opt.expiry_utc("2026-12-18") == datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)
    closes = [(TODAY - timedelta(days=d), 100.0 + (40 - d)) for d in range(40, -1, -1)]
    assert opt.return_30d(closes, TODAY) == round((140 / 110 - 1) * 100, 2)
    assert opt.return_30d(closes[-5:], TODAY) is None


def test_options_check_never_raises():
    def boom(sym, today, lo, hi):
        raise ConnectionError("yahoo")
    r = opt.check({"ticker": "ELF"}, TODAY, fetch=boom)
    assert r["status"] == DATA_MISSING and "ConnectionError" in r["reason"]


def opt_scan(tmp_path, now=NOW, dry_run=False, sent=None):
    sent = [] if sent is None else sent
    closes = [(now.date() - timedelta(days=d), 50.0) for d in range(40, -1, -1)]
    return opt.scan(dry_run=dry_run, now=now, data_dir=tmp_path, cfg={},
                    companies=[{"ticker": "ELF", "geo": "US"}, {"ticker": "CROX", "geo": "US"}, {"ticker": "W7L.L", "geo": "GB"}],
                    fetch=lambda s, t, lo, hi: ([chain()] if s == "ELF" else [chain(cv=50)], closes),
                    send=lambda t, b: sent.append((t, b)) or 1), sent


def test_options_scan_pushes_records_and_dedupes_for_14_days(tmp_path):
    out, sent = opt_scan(tmp_path)
    assert [t for t, _ in sent] == ["[PRE-JUMP | OPTIONS_SWEEP] ELF"] and out["summary"]["tickers"] == 2
    assert "Calls 1,200 today = 4.0x open interest (300)" in sent[0][1] and "Call/put volume 6.0" in sent[0][1]
    rows = list(csv.DictReader(open(tmp_path / "options_ledger.csv", encoding="utf-8")))
    assert [(r["ticker"], r["call_volume"], r["volume_oi_ratio"], r["return_30d_pct"]) for r in rows] == [("ELF", "1200", "4.0", "0.0")]
    assert opt_scan(tmp_path, now=NOW + timedelta(days=13))[1] == []
    assert len(opt_scan(tmp_path, now=NOW + timedelta(days=14))[1]) == 1


# ================================================================ 3) short-squeeze multiplier

@pytest.mark.parametrize("pct, ratio, status, tag", [
    (0.15, 5.0, "SQUEEZE_TENSION", "[SQUEEZE_TENSION: 15% short | 5.0d cover]"),
    (0.234, 6.12, "SQUEEZE_TENSION", "[SQUEEZE_TENSION: 23% short | 6.1d cover]"),
    (0.149, 9.0, "NO_TENSION", None), (0.40, 4.9, "NO_TENSION", None),
    (None, 6.0, "DATA_MISSING", None), (0.2, float("nan"), "DATA_MISSING", None)])
def test_squeeze_needs_15pct_short_and_5_days_to_cover(pct, ratio, status, tag):
    s = squeeze.evaluate(pct, ratio)
    assert s["status"] == status and s["tag"] == tag


def test_squeeze_lookup_failure_is_data_missing():
    def boom(t):
        raise ConnectionError("yahoo")
    assert squeeze.check("ELF", fetch_fn=boom)["status"] == DATA_MISSING
    assert squeeze.check("W7L.L")["status"] == DATA_MISSING          # no short data (conftest: no network)


@pytest.fixture
def squeezed(monkeypatch):
    monkeypatch.setattr(squeeze, "fetch", lambda t: {"short_pct": 0.31, "short_ratio": 7.4})


TAG = "[SQUEEZE_TENSION: 31% short | 7.4d cover]"


def test_squeeze_tag_rides_on_every_scanners_alert_and_ledger(tmp_path, squeezed):
    # OPTIONS_SWEEP + UK_RNS
    _, sent = opt_scan(tmp_path)
    assert sent[0][0] == f"[PRE-JUMP | OPTIONS_SWEEP] ELF {TAG}"
    _, sent = rns_scan(tmp_path)
    assert all(t.endswith(TAG) for t, _ in sent)
    for f in ("options_ledger.csv", "uk_rns_ledger.csv"):
        assert all(r["squeeze"] == TAG for r in csv.DictReader(open(tmp_path / f, encoding="utf-8")))
    # INSIDER_CLUSTER + PEAD (evening catalyst scan)
    sent = []
    catalysts.scan(now=NOW, companies=[{"ticker": "AOUT", "geo": "US"}], cfg={}, data_dir=tmp_path,
                   pead_fn=lambda c, n, cfg: {"ticker": "AOUT", "type": PEAD_BREAKOUT, "status": HIT, "eps_surprise_pct": 54.5,
                                              "reaction_gain_pct": 13.4, "volume_multiple": 3.5, "close": 19.25,
                                              "pct_below_high": 8.7, "stop_loss": 18.78, "exit_date": "2027-02-01"},
                   insider_fn=lambda c, d, cfg: {"ticker": "AOUT", "type": INSIDER_CLUSTER, "status": "NO_SIGNAL"},
                   send=lambda t, b: sent.append(t) or 1)
    assert sent == [f"[POST-JUMP | PEAD] AOUT {TAG}"]
    assert TAG in (tmp_path / "pead_ledger.csv").read_text(encoding="utf-8")
    # COMMERCE
    r = commerce.scan([tc.co()], deadline=1e9, deps=tc.fake_deps(), now=tc.NOW, state_path=tmp_path / "state.json",
                      ledger_paths=(tmp_path / "paper_ledger.csv", tmp_path / "paper_ledger.jsonl"))
    title, body = commerce.alert_text(r["alerts"][0])
    assert title.endswith(TAG) and f"Short interest: {TAG}" in body
    assert list(csv.DictReader(open(tmp_path / "paper_ledger.csv", encoding="utf-8")))[0]["squeeze"] == TAG


def test_missing_short_data_never_blocks_the_alert(tmp_path):
    _, sent = opt_scan(tmp_path)                                       # conftest: short data missing
    assert [t for t, _ in sent] == ["[PRE-JUMP | OPTIONS_SWEEP] ELF"] and "Short interest: DATA_MISSING" in sent[0][1]


# ================================================================ 4) confluence across all 5 sources

def put_rows(d, name, fields, rows):
    p = d / name
    new = not p.exists()
    with open(p, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        if new:
            w.writeheader()
        w.writerows(rows)


def seed(d, ticker, sources, day=TODAY):
    iso = day.isoformat()
    if "COMMERCE" in sources:
        put_rows(d, "paper_ledger.csv", ["entry_date", "ticker", "phrase", "alerted", "layer"],
                 [{"entry_date": iso, "ticker": ticker, "phrase": "SEARCH_SURGE: restock", "alerted": "yes", "layer": "SEARCH_SURGE"}])
    if "INSIDER_CLUSTER" in sources:
        store.append_ledger([{"date": iso, "ticker": ticker, "type": INSIDER_CLUSTER, "insider_count": 2, "total_usd": 150000}],
                            store.ledger_path(store.INSIDER, d))
    if "PEAD" in sources:
        store.append_ledger([{"date": iso, "ticker": ticker, "type": PEAD_BREAKOUT, "eps_surprise_pct": 30,
                              "reaction_gain_pct": 9, "volume_multiple": 4}], store.ledger_path(store.PEAD, d))
    if "UK_RNS" in sources:
        store.append_ledger([{"date": iso, "ticker": ticker, "type": "UK_PDMR_BUY", "value_gbp": 222649.0,
                              "headline": "Director/PDMR Shareholding"}], d / "uk_rns_ledger.csv", rns.LEDGER_FIELDS)
    if "OPTIONS_SWEEP" in sources:
        store.append_ledger([{"date": iso, "ticker": ticker, "type": "OPTIONS_SWEEP", "call_volume": 1200,
                              "volume_oi_ratio": 4.0, "call_put_ratio": 6.0, "return_30d_pct": 2.5}],
                            d / "options_ledger.csv", opt.LEDGER_FIELDS)


def conf(d, dry_run=False, sent=None):
    sent = [] if sent is None else sent
    out = confluence.run(dry_run=dry_run, now=NOW, data_dir=d, cfg={}, send=lambda t, b: sent.append((t, b)) or 1,
                         earnings_fn=lambda t, n: 20)
    return out, sent


def test_confluence_labels_across_all_five_sources(tmp_path):
    seed(tmp_path, "AAA", {"COMMERCE", "OPTIONS_SWEEP"})
    seed(tmp_path, "BBB.L", {"COMMERCE", "UK_RNS"})
    seed(tmp_path, "CCC", {"COMMERCE", "INSIDER_CLUSTER"})
    seed(tmp_path, "DDD", {"OPTIONS_SWEEP", "PEAD"})
    seed(tmp_path, "EEE", {"COMMERCE", "INSIDER_CLUSTER", "OPTIONS_SWEEP"})
    seed(tmp_path, "FFF", {"COMMERCE", "INSIDER_CLUSTER", "PEAD"})
    seed(tmp_path, "GGG", {"COMMERCE", "INSIDER_CLUSTER", "PEAD", "UK_RNS", "OPTIONS_SWEEP"})
    seed(tmp_path, "HHH", {"OPTIONS_SWEEP"})                          # one source: no confluence
    out, sent = conf(tmp_path)
    assert {o["ticker"]: o["label"] for o in out["overlaps"]} == {
        "AAA": "PRE_JUMP_PAIR", "BBB.L": "PRE_JUMP_PAIR", "CCC": "PRE_JUMP_DOUBLE", "DDD": "2/5",
        "EEE": "3/5", "FFF": "3/3", "GGG": "5/5"}
    titles = dict(sent)
    assert set(titles) == {"[CONFLUENCE | PRE_JUMP_PAIR] AAA", "[CONFLUENCE | PRE_JUMP_PAIR] BBB.L",
                           "[CONFLUENCE | PRE_JUMP_DOUBLE] CCC", "[CONFLUENCE | 2/5] DDD", "[CONFLUENCE | 3/5] EEE",
                           "[CONFLUENCE | 3/3] FFF", "[CONFLUENCE | 5/5] GGG"}
    g = titles["[CONFLUENCE | 5/5] GGG"]
    assert "Scanners agreeing: COMMERCE + INSIDER_CLUSTER + PEAD + UK_RNS + OPTIONS_SWEEP (5/5)" in g
    assert f"- [PRE-JUMP | UK_RNS] {TODAY}: UK_PDMR_BUY (£222,649): Director/PDMR Shareholding" in g
    assert f"- [PRE-JUMP | OPTIONS_SWEEP] {TODAY}: 1,200 calls = 4.0x OI, C/P 6.0, 30d 2.5%" in g
    assert "Target size: £3,500" in g and "PRE_EARNINGS_WINDOW (20d to earnings)" in g
    assert "COMMERCE + OPTIONS_SWEEP (2/5)" in titles["[CONFLUENCE | PRE_JUMP_PAIR] AAA"]
    rows = {r["ticker"]: r for r in csv.DictReader(open(confluence.ledger_path(tmp_path), encoding="utf-8"))}
    assert rows["GGG"]["uk_rns_date"] == rows["GGG"]["options_date"] == TODAY.isoformat()
    assert rows["AAA"]["scanners"] == "COMMERCE+OPTIONS_SWEEP" and rows["AAA"]["target_gbp"] == "2000"
    assert rows["AAA"]["squeeze"] == "DATA_MISSING"


def test_confluence_reads_new_sources_state_stamps_and_attaches_squeeze(tmp_path, squeezed):
    store.save({"alerted": {"OPTIONS_SWEEP:ELF": TODAY.isoformat()}}, tmp_path / "options_state.json")
    store.save({"alerted": {"INSIDER_CLUSTER:ELF": TODAY.isoformat()}}, store.state_path(store.INSIDER, tmp_path))
    out, sent = conf(tmp_path)
    assert sent[0][0] == f"[CONFLUENCE | PRE_JUMP_PAIR] ELF {TAG}" and f"Short interest: {TAG}" in sent[0][1]
    row = next(csv.DictReader(open(confluence.ledger_path(tmp_path), encoding="utf-8")))
    assert row["squeeze"] == TAG and row["insider_date"] == row["options_date"] == TODAY.isoformat()


def test_confluence_new_source_combo_dedupes_and_expires(tmp_path):
    seed(tmp_path, "AAA", {"COMMERCE", "OPTIONS_SWEEP"}, TODAY - timedelta(days=45))   # expired: no vote
    assert conf(tmp_path)[0]["overlaps"] == []
    seed(tmp_path, "AAA", {"COMMERCE", "OPTIONS_SWEEP"})
    assert len(conf(tmp_path)[1]) == 1 and conf(tmp_path)[1] == []                      # once per window


def test_confluence_stays_read_only_over_all_source_files(tmp_path):
    seed(tmp_path, "GGG", {"COMMERCE", "INSIDER_CLUSTER", "PEAD", "UK_RNS", "OPTIONS_SWEEP"})
    before = snapshot(tmp_path)
    conf(tmp_path)
    after = snapshot(tmp_path)
    assert {k: after[k] for k in before} == before
    assert sorted(set(after) - set(before)) == ["confluence_ledger.csv", "confluence_state.json"]


# ================================================================ --dry-run

def test_dry_runs_write_nothing_and_send_nothing(tmp_path, capsys):
    seed(tmp_path, "GGG", {"COMMERCE", "OPTIONS_SWEEP"})
    before = snapshot(tmp_path)
    out, sent = rns_scan(tmp_path, dry_run=True)
    assert sent == [] and out["summary"]["new"] == ["UK_RNS_UPGRADE:ACME.L", "UK_PDMR_BUY:ACME.L"]
    out, sent = opt_scan(tmp_path, dry_run=True)
    assert sent == [] and out["summary"]["new"] == ["OPTIONS_SWEEP:ELF"]
    out, sent = conf(tmp_path, dry_run=True)
    assert sent == [] and out["summary"]["new"] == ["GGG:COMMERCE+OPTIONS_SWEEP"]
    assert snapshot(tmp_path) == before
    printed = capsys.readouterr().out
    for t in ("[PRE-JUMP | UK_PDMR_BUY] ACME.L", "[PRE-JUMP | OPTIONS_SWEEP] ELF", "[CONFLUENCE | PRE_JUMP_PAIR] GGG"):
        assert t in printed


def test_cli_watch_rns_and_watch_options_dry_run(monkeypatch, capsys):
    from scanner import __main__ as cli
    seen = []
    monkeypatch.setattr(rns, "scan", lambda dry_run=False: seen.append(("rns", dry_run)) or {
        "summary": {"run_utc": "x", "dry_run": dry_run, "tickers": 16, "announcements_today": 0, "data_missing": [],
                    "hits": [], "new": [], "duplicates_suppressed": [], "pushes_sent": 0}, "results": []})
    monkeypatch.setattr(opt, "scan", lambda dry_run=False: seen.append(("options", dry_run)) or {
        "summary": {"run_utc": "x", "dry_run": dry_run, "tickers": 85, "data_missing": 0, "hits": [], "new": [],
                    "duplicates_suppressed": [], "pushes_sent": 0}, "results": []})
    assert cli.main(["watch-rns", "--dry-run"]) == 0 and cli.main(["watch-options", "--dry-run"]) == 0
    assert seen == [("rns", True), ("options", True)]
    assert capsys.readouterr().out.count("dry run: nothing written or sent") == 2
