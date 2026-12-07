"""Fundamental Catalyst Scanner: PEAD gates, Form 4 insider clusters, UK fallback, 30-day dedupe,
dry-run immutability. No network: every yfinance / SEC / ntfy call is injected."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from scanner import state
from scanner.catalysts import DATA_MISSING, HIT, INSIDER_CLUSTER, NO_SIGNAL, PEAD_BREAKOUT, exit_date
from scanner.catalysts import insider, pead, run, store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 4, 22, 0, tzinfo=timezone.utc)  # Friday, after the US close


def sessions(n=60, last=date(2026, 12, 4)):
    out, d = [], last
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def bars(gain=8.0, vol_mult=3.0, last_close=109.0, react_at=-2):
    """60 flat sessions at 100 / 1M shares; the reaction session `react_at` jumps by `gain`%."""
    ds = sessions()
    b = [{"date": d, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1_000_000.0} for d in ds]
    i = len(b) + react_at
    close = 100.0 * (1 + gain / 100)
    b[i] = {**b[i], "open": 104.0, "high": 110.0, "low": 102.5, "close": close, "volume": 1_000_000.0 * vol_mult}
    for j in range(i + 1, len(b)):
        b[j] = {**b[j], "open": close, "high": max(close, last_close) + 0.5, "low": close - 1, "close": last_close}
    return b


def report(actual=1.25, estimate=1.00, b=None, react_at=-2):
    """Reported after the close (16:05 ET) the session before the reaction session."""
    b = b or bars(react_at=react_at)
    day_before = b[len(b) + react_at - 1]["date"]
    when = datetime(day_before.year, day_before.month, day_before.day, 16, 5, tzinfo=ET).astimezone(timezone.utc)
    return [{"when": when, "estimate": estimate, "actual": actual}]


# ---------- PEAD ----------

def test_pead_all_four_gates_pass_records_stop_and_exit():
    b = bars()
    r = pead.evaluate("ELF", report(b=b), b, NOW)
    assert r["status"] == HIT and r["type"] == PEAD_BREAKOUT
    assert r["eps_surprise_pct"] == 25.0 and r["reaction_gain_pct"] == 8.0 and r["volume_multiple"] == 3.0
    assert r["trading_days_since"] == 2 and r["reaction_date"] == "2026-12-03"
    assert r["stop_loss"] == 102.5                         # reaction-day low
    assert r["exit_date"] == "2027-02-01"                  # 2026-12-03 + 60d = Mon 2027-02-01
    assert all(g["status"] == "PASS" for g in r["gates"].values())


@pytest.mark.parametrize("kw, b_kw, gate", [
    ({"actual": 1.10}, {}, "eps"),                         # +10% beat < 15%
    ({"actual": -0.40, "estimate": -1.00}, {}, "eps"),     # +60% "beat" but a loss: EPS must be > 0
    ({}, {"gain": 3.0}, "reaction"),                       # +3% < +5%
    ({}, {"vol_mult": 2.0}, "volume"),                     # 2.0x < 2.5x
    ({}, {"last_close": 95.0}, "near_high"),               # 95 vs 110 high = 13.6% below > 10%
])
def test_pead_each_gate_fails_on_its_own(kw, b_kw, gate):
    b = bars(**b_kw)
    r = pead.evaluate("ELF", report(b=b, **kw), b, NOW)
    assert r["status"] == NO_SIGNAL
    assert [k for k, g in r["gates"].items() if g["status"] != "PASS"] == [gate]


@pytest.mark.parametrize("estimate", [None, 0, 0.0, float("nan"), "n/a"])
def test_pead_missing_or_zero_estimate_is_data_missing_not_a_divide_by_zero(estimate):
    b = bars()
    r = pead.evaluate("ELF", report(b=b, estimate=estimate), b, NOW)
    assert r["status"] == DATA_MISSING and "estimate" in r["reason"]
    assert pead.eps_surprise(1.0, 0) == (None, "EPS estimate is zero (surprise undefined)")


def test_pead_only_counts_reports_within_1_to_5_trading_days():
    b = bars(react_at=-7)
    r = pead.evaluate("ELF", report(b=b, react_at=-7), b, NOW)
    assert r["status"] == NO_SIGNAL and r["trading_days_since"] == 7 and "window 1-5" in r["reason"]
    b = bars(react_at=-5)
    assert pead.evaluate("ELF", report(b=b, react_at=-5), b, NOW)["status"] == HIT


def test_pead_reaction_session_uses_utc_normalised_timestamp():
    ds = sessions()
    d = ds[-3]
    pre = datetime(d.year, d.month, d.day, 7, 0, tzinfo=ET).astimezone(timezone.utc)    # pre-market: same day
    post = datetime(d.year, d.month, d.day, 16, 30, tzinfo=ET).astimezone(timezone.utc)  # after close: next day
    assert ds[pead.reaction_index(ds, pre)] == d
    assert ds[pead.reaction_index(ds, post)] == ds[-2]
    late = datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc)  # Friday after the close: not traded yet
    assert pead.reaction_index(ds, late) is None


def test_exit_date_rolls_back_from_the_weekend_to_friday():
    for start in (date(2026, 1, 1) + timedelta(days=i) for i in range(30)):
        e = exit_date(start)
        assert e.weekday() < 5 and timedelta(days=58) <= e - start <= timedelta(days=60)
    assert exit_date(date(2026, 10, 7)) == date(2026, 12, 4)    # +60 = Sun 2026-12-06 -> Fri 2026-12-04
    assert exit_date(date(2026, 10, 6)) == date(2026, 12, 4)    # +60 = Sat 2026-12-05 -> Fri 2026-12-04


def test_pead_check_never_raises_on_yfinance_failure():
    def boom(sym):
        raise ConnectionError("yahoo down")
    r = pead.check({"ticker": "ELF"}, NOW, fetch=boom)
    assert r["status"] == DATA_MISSING and "ConnectionError" in r["reason"]


# ---------- Insider (Form 4) ----------

def form4(owner_cik, name, txs, director=True, officer=False, title=None, issuer_cik="1600033", ten_pct=False):
    rows = "".join(f"""
    <nonDerivativeTransaction>
      <transactionDate><value>{d}</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>{code}</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{sh}</value></transactionShares>
        <transactionPricePerShare><value>{px}</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>""" for d, code, sh, px, ad in txs)
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>{issuer_cik}</issuerCik><issuerTradingSymbol>ELF</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>{owner_cik}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>{"true" if director else "false"}</isDirector><isOfficer>{"1" if officer else "0"}</isOfficer>
      <isTenPercentOwner>{"true" if ten_pct else "false"}</isTenPercentOwner>
      {f"<officerTitle>{title}</officerTitle>" if title else ""}
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>{rows}</nonDerivativeTable>
</ownershipDocument>"""


TODAY = date(2026, 12, 4)


def test_form4_only_open_market_purchases_count():
    xml = form4("0001", "Jane Doe", [
        ("2026-12-01", "P", 1000, 60.0, "A"),   # open-market buy: counts
        ("2026-12-01", "A", 5000, 0.0, "A"),    # grant
        ("2026-12-01", "M", 2000, 20.0, "A"),   # option exercise
        ("2026-12-01", "F", 800, 61.0, "D"),    # tax withholding
        ("2026-12-02", "S", 3000, 62.0, "D"),   # sale
    ], officer=True, director=False, title="CEO")
    buys = insider.purchases(insider.parse_form4(xml))
    assert [(b["shares"], b["price"], b["usd"]) for b in buys] == [(1000.0, 60.0, 60000.0)]
    assert buys[0]["role"] == "CEO" and buys[0]["date"] == date(2026, 12, 1)


def test_form4_ten_percent_owner_who_is_not_officer_or_director_is_ignored():
    xml = form4("0009", "Big Fund LP", [("2026-12-01", "P", 100000, 60.0, "A")], director=False, ten_pct=True)
    assert insider.purchases(insider.parse_form4(xml)) == []


def buy(owner, usd, d=date(2026, 12, 1), price=50.0):
    return {"owner_cik": owner, "owner": owner, "role": "Director", "date": d, "shares": usd / price,
            "price": price, "usd": usd}


def test_cluster_needs_two_distinct_insiders_and_100k():
    hit = insider.cluster("ELF", [buy("a", 60_000), buy("b", 45_000)], TODAY)
    assert hit["status"] == HIT and hit["insider_count"] == 2 and hit["total_usd"] == 105_000
    assert hit["stop_loss"] == 45.0 and hit["exit_date"] == "2027-01-29"  # 12-01 + 60 = Sat 01-30 -> Fri 01-29
    one = insider.cluster("ELF", [buy("a", 300_000), buy("a", 200_000, d=date(2026, 11, 20))], TODAY)
    assert one["status"] == NO_SIGNAL and one["insider_count"] == 1
    small = insider.cluster("ELF", [buy("a", 50_000), buy("b", 40_000)], TODAY)
    assert small["status"] == NO_SIGNAL and small["total_usd"] == 90_000
    stale = insider.cluster("ELF", [buy("a", 60_000), buy("b", 60_000, d=TODAY - timedelta(days=31))], TODAY)
    assert stale["status"] == NO_SIGNAL and stale["insider_count"] == 1  # outside the 30-day window
    dup = insider.cluster("ELF", [buy("a", 60_000), buy("a", 60_000), buy("b", 30_000)], TODAY)
    assert dup["total_usd"] == 90_000 and dup["status"] == NO_SIGNAL      # a re-filed Form 4 counts once


def submissions(*docs):
    return {"filings": {"recent": {
        "form": [f for f, *_ in docs], "accessionNumber": [a for _, a, _, _ in docs],
        "filingDate": [d for *_, d, _ in docs], "primaryDocument": [p for *_, p in docs]}}}


def test_insider_check_end_to_end_with_fake_sec():
    pages = {
        "0001-26-000001": form4("0001", "Jane Doe", [("2026-12-01", "P", 1000, 60.0, "A")], officer=True, title="CEO"),
        "0002-26-000002": form4("0002", "John Roe", [("2026-12-02", "P", 1000, 55.0, "A"),
                                                     ("2026-12-02", "S", 9000, 55.0, "D")]),
        "0003-26-000003": form4("0003", "Ann Poe", [("2026-12-02", "A", 99999, 0.0, "A")]),  # grant only
    }
    subs = submissions(("4", "0001-26-000001", "2026-12-02", "xslF345X05/f1.xml"),
                       ("4", "0002-26-000002", "2026-12-03", "xslF345X05/f2.xml"),
                       ("4", "0003-26-000003", "2026-12-03", "xslF345X05/f3.xml"),
                       ("10-Q", "0004-26-000004", "2026-12-03", "q.htm"),
                       ("4", "0005-25-000005", "2026-09-01", "old.xml"))   # filed > 30 days ago: never fetched
    urls = []

    class R:
        def __init__(self, url):
            self.url = url
            self.text = next((v for k, v in pages.items() if k.replace("-", "") in url), "")

        def json(self):
            return subs

    def get(url):
        urls.append(url)
        return R(url)

    r = insider.check({"ticker": "ELF", "geo": "US"}, TODAY, get=get, cik_lookup=lambda t: 1600033)
    assert urls[0] == "https://data.sec.gov/submissions/CIK0001600033.json"
    assert "https://www.sec.gov/Archives/edgar/data/1600033/000126000001/f1.xml" in urls
    assert len(urls) == 4 and not any("old.xml" in u for u in urls)
    assert r["status"] == HIT and r["insider_count"] == 2 and r["total_usd"] == 115_000


def test_uk_ticker_is_data_missing_without_touching_sec():
    def never(*a, **k):
        raise AssertionError("SEC must not be called for a London listing")
    r = insider.check({"ticker": "W7L.L", "geo": "GB"}, TODAY, get=never, cik_lookup=never)
    assert r["status"] == DATA_MISSING and r["type"] == INSIDER_CLUSTER and "non-US" in r["reason"]


def test_insider_check_unknown_ticker_and_sec_failure_are_data_missing():
    assert insider.check({"ticker": "ZZZZ"}, TODAY, cik_lookup=lambda t: None)["status"] == DATA_MISSING

    def down(url):
        raise ConnectionError("sec down")
    r = insider.check({"ticker": "ELF"}, TODAY, get=down, cik_lookup=lambda t: 1600033)
    assert r["status"] == DATA_MISSING and "ConnectionError" in r["reason"]


# ---------- runner: dedupe, ledger, dry run ----------

PEAD_HIT = {"ticker": "ELF", "type": PEAD_BREAKOUT, "status": HIT, "reason": "all four PEAD gates pass",
            "eps_surprise_pct": 25.0, "reaction_gain_pct": 8.0, "volume_multiple": 3.0, "close": 109.0,
            "pct_below_high": 0.91, "stop_loss": 102.5, "exit_date": "2027-02-01"}
INS_HIT = {"ticker": "ELF", "type": INSIDER_CLUSTER, "status": HIT, "reason": "2 insiders bought",
           "insider_count": 2, "total_usd": 115000.0, "insiders": ["Jane Doe (CEO)", "John Roe (Director)"],
           "avg_price": 57.5, "stop_loss": 51.75, "exit_date": "2027-01-29"}


def fake_run(tmp_path, now, dry_run=False, sent=None, send=None, days_to_earnings=20):
    sent = [] if sent is None else sent
    return run.scan(dry_run=dry_run, now=now, companies=[{"ticker": "ELF", "geo": "US"}, {"ticker": "W7L.L", "geo": "GB"}],
                    cfg={}, pead_fn=lambda c, n, cfg: dict(PEAD_HIT) if c["ticker"] == "ELF" else
                    {"ticker": c["ticker"], "type": PEAD_BREAKOUT, "status": NO_SIGNAL},
                    insider_fn=lambda c, d, cfg: dict(INS_HIT) if c["ticker"] == "ELF" else insider.check(c, d),
                    send=send or (lambda t, b: sent.append((t, b)) or 1), data_dir=tmp_path,
                    earnings_fn=lambda t, n: days_to_earnings)


def lines(p):
    return p.read_text().splitlines() if p.exists() else []


def test_alerts_once_then_dedupes_for_30_days(tmp_path):
    sent = []
    out = fake_run(tmp_path, NOW, sent=sent)
    assert out["summary"]["new_signals"] == ["PEAD_BREAKOUT:ELF", "INSIDER_CLUSTER:ELF"]
    assert [t for t, _ in sent] == ["[POST-JUMP | PEAD] ELF",
                                    "[PRE-JUMP | INSIDER_CLUSTER] ELF · PRE_EARNINGS_WINDOW (20d to earnings)"]
    assert "Next earnings: in 20d · PRE_EARNINGS_WINDOW (20d to earnings)" in sent[1][1]
    pead_body = sent[0][1]
    assert "EPS surprise +25.0%" in pead_body and "reaction +8.0%" in pead_body and "volume 3.0x" in pead_body
    assert "Stop 102.50" in pead_body and "Exit 2027-02-01" in pead_body
    assert "2 insiders bought $115,000" in sent[1][1] and "Stop 51.75" in sent[1][1] and "Exit 2027-01-29" in sent[1][1]
    assert len(lines(tmp_path / "pead_ledger.csv")) == 2 and len(lines(tmp_path / "insider_ledger.csv")) == 2
    assert out["summary"]["insider"]["data_missing"] == 1                           # W7L.L, cleanly
    assert set(store.load(tmp_path / "pead_state.json")["alerted"]) == {"PEAD_BREAKOUT:ELF"}
    assert set(store.load(tmp_path / "insider_state.json")["alerted"]) == {"INSIDER_CLUSTER:ELF"}
    assert "PRE_EARNINGS_WINDOW (20d to earnings)" in lines(tmp_path / "insider_ledger.csv")[1]

    sent.clear()
    out = fake_run(tmp_path, NOW + timedelta(days=29), sent=sent)
    assert sent == [] and out["summary"]["duplicates_suppressed"] == ["PEAD_BREAKOUT:ELF", "INSIDER_CLUSTER:ELF"]
    assert len(lines(tmp_path / "pead_ledger.csv")) == 2 and len(lines(tmp_path / "insider_ledger.csv")) == 2

    out = fake_run(tmp_path, NOW + timedelta(days=30), sent=sent)
    assert len(sent) == 2 and out["summary"]["duplicates_suppressed"] == []
    assert len(lines(tmp_path / "pead_ledger.csv")) == 3 and len(lines(tmp_path / "insider_ledger.csv")) == 3


def test_dry_run_writes_nothing_and_sends_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state, "PATH", tmp_path / "state.json")
    fake_run(tmp_path, NOW)                       # real run seeds the files
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    sent = []
    later = NOW + timedelta(days=31)              # dedupe expired: a real run would push again
    out = fake_run(tmp_path, later, dry_run=True, sent=sent)
    assert sent == [] and out["summary"]["pushes_sent"] == 0
    assert out["summary"]["new_signals"] == ["PEAD_BREAKOUT:ELF", "INSIDER_CLUSTER:ELF"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert not (tmp_path / "state.json").exists()  # never touches the commerce state file
    assert "[dry-run] would push: [POST-JUMP | PEAD] ELF" in capsys.readouterr().out

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    fake_run(fresh, NOW, dry_run=True)
    assert list(fresh.iterdir()) == []


def test_push_failure_still_records_the_signal(tmp_path):
    def boom(t, b):
        raise ConnectionError("ntfy down")
    out = fake_run(tmp_path, NOW, send=boom)
    assert out["summary"]["pushes_sent"] == 0
    for kind in ("pead", "insider"):
        rows = lines(tmp_path / f"{kind}_ledger.csv")
        assert len(rows) == 2 and rows[1].endswith(",False")
    assert set(store.load(tmp_path / "pead_state.json")["alerted"]) == {"PEAD_BREAKOUT:ELF"}
    assert set(store.load(tmp_path / "insider_state.json")["alerted"]) == {"INSIDER_CLUSTER:ELF"}


def test_state_and_ledger_are_written_atomically(tmp_path, monkeypatch):
    written = []
    real = store.atomic_write_text
    monkeypatch.setattr(store, "atomic_write_text", lambda p, t: (written.append(p.name), real(p, t)))
    fake_run(tmp_path, NOW)
    # each instant alert saves its state file at once (mid-scan), then the end of run writes every file
    mid, end = written[:-4], written[-4:]
    assert end == ["insider_ledger.csv", "insider_state.json", "pead_ledger.csv", "pead_state.json"]
    assert sorted(mid) == ["insider_state.json", "pead_state.json"]
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]


def test_cli_catalysts_dry_run(monkeypatch, capsys):
    from scanner import __main__ as cli
    seen = {}

    def fake_scan(dry_run=False, material_fn=None):
        seen["dry_run"], seen["material_fn"] = dry_run, material_fn
        return {"summary": {"run_utc": "2026-12-04T21:30+00:00", "tickers": 101, "dry_run": dry_run,
                            "pead": {"hits": 0, "data_missing": 0}, "insider": {"hits": 0, "data_missing": 16},
                            "new_signals": [], "duplicates_suppressed": [], "pushes_sent": 0}, "results": []}
    monkeypatch.setattr(run, "scan", fake_scan)
    assert cli.main(["catalysts", "--dry-run"]) == 0
    from scanner.catalysts import fast_watch
    assert seen == {"dry_run": True, "material_fn": fast_watch.material_check}   # MATERIAL_8K sweep wired in
    assert "dry run: nothing written or sent" in capsys.readouterr().out


# ---------------------------------------------------------------- INSIDER_SINGLE_LARGE

def sbuy(owner, usd, role="Director", director=None, d=date(2026, 12, 1), price=50.0):
    b = {**buy(owner, usd, d, price), "role": role}
    if director is not None:
        b["director"] = director
    return b


@pytest.mark.parametrize("role, director, ok", [
    ("CEO", False, True), ("Chief Financial Officer", False, True), ("President and COO", False, True),
    ("Director", None, True),                       # evening-scan buys stored before the flag existed
    ("General Counsel", True, True),                # a board director with an officer title
    ("Vice President, Finance", False, False), ("SVP Sales", False, False), ("General Counsel", False, False),
])
def test_single_large_counts_only_ceo_cfo_president_or_director(role, director, ok):
    r = insider.single_large("ELF", [sbuy("a", 300_000, role, director)], TODAY)
    assert (r["status"] == HIT) is ok and r["type"] == "INSIDER_SINGLE_LARGE"


def test_single_large_is_250k_by_one_insider_summed_over_30_days():
    two = [sbuy("a", 150_000, "CEO", False), sbuy("a", 100_000, "CEO", False, d=date(2026, 11, 20))]
    r = insider.single_large("ELF", two, TODAY)
    assert r["status"] == HIT and r["total_usd"] == 250_000 and r["insider_count"] == 1
    assert "a (CEO) bought $250,000" in r["reason"] and r["stop_loss"] == 45.0
    assert insider.single_large("ELF", [sbuy("a", 249_999, "CEO", False)], TODAY)["status"] == NO_SIGNAL
    old = [sbuy("a", 400_000, "CEO", False, d=TODAY - timedelta(days=31))]
    assert insider.single_large("ELF", old, TODAY)["status"] == NO_SIGNAL          # outside 30 days
    split = [sbuy("a", 200_000, "CEO", False), sbuy("b", 200_000, "Director")]   # two people: not single
    assert insider.single_large("ELF", split, TODAY)["status"] == NO_SIGNAL


def test_form4_purchase_records_the_director_flag():
    xml = form4("0001", "Jane Doe", [("2026-12-01", "P", 6000, 50.0, "A")], director=True, officer=True, title="CFO")
    b = insider.purchases(insider.parse_form4(xml))[0]
    assert b["director"] is True and b["role"] == "CFO" and insider.senior(b)


def test_insider_check_reports_single_large_only_without_a_cluster():
    def check_with(buys):
        xmls = [form4(cik, name, [("2026-12-01", "P", shares, 50.0, "A")], director=False, officer=True, title=title)
                for cik, name, shares, title in buys]
        docs = {f"000{i}-26-00000{i}": x for i, x in enumerate(xmls, 1)}
        subs = submissions(*[("4", acc, "2026-12-02", "form4.xml") for acc in docs])
        return insider.check({"ticker": "ELF", "geo": "US"}, TODAY, get=lambda u: Resp2(subs) if "submissions" in u
                             else Resp2(text=next(v for k, v in docs.items() if k.replace("-", "") in u)),
                             cik_lookup=lambda t: 1600033)
    solo = check_with([("0001", "Jane Doe", 6000, "CEO")])
    assert solo["status"] == NO_SIGNAL and solo["single_large"]["status"] == HIT
    pair = check_with([("0001", "Jane Doe", 6000, "CEO"), ("0002", "John Roe", 1000, "CFO")])
    assert pair["status"] == HIT and "single_large" not in pair                   # the cluster covers it


class Resp2:
    def __init__(self, data=None, text=""):
        self._d, self.text = data, text

    def json(self):
        return self._d


@pytest.mark.proven_edge
def test_evening_scan_alerts_single_large_with_its_own_prefix(tmp_path):
    sl = {**INS_HIT, "type": "INSIDER_SINGLE_LARGE", "insider_count": 1, "total_usd": 300000.0,
          "insiders": ["Jane Doe (CEO)"]}
    sent = []
    out = run.scan(now=NOW, companies=[{"ticker": "ELF", "geo": "US"}], cfg={}, data_dir=tmp_path,
                   pead_fn=lambda c, n, cfg: {"ticker": "ELF", "type": PEAD_BREAKOUT, "status": NO_SIGNAL},
                   insider_fn=lambda c, d, cfg: {"ticker": "ELF", "type": INSIDER_CLUSTER, "status": NO_SIGNAL,
                                                 "single_large": dict(sl)},
                   send=lambda t, b: sent.append((t, b)) or 1, earnings_fn=lambda t, n: 20)
    assert out["summary"]["new_signals"] == ["INSIDER_SINGLE_LARGE:ELF"]
    assert sent[0][0] == "[PRE-JUMP | INSIDER_SINGLE_LARGE] ELF · PRE_EARNINGS_WINDOW (20d to earnings)"
    assert sent[0][1].startswith("Single insider bought $300,000 (open market, 30d)")
    assert store.load(store.state_path(store.INSIDER, tmp_path))["alerted"] == {"INSIDER_SINGLE_LARGE:ELF": "2026-12-04"}
    assert ",ELF,INSIDER_SINGLE_LARGE," in (tmp_path / "insider_ledger.csv").read_text()
