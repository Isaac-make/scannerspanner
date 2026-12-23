"""30-day paper ledger scorecard, header-preserving ledgers, and the OLPX universe cleanup.
No network: prices come from an injected fetch."""
import csv
import json
from datetime import date, datetime, timedelta, timezone

import pytest
import yaml

from scanner import confluence, csvlog, ledger, scorecard
from scanner.catalysts import store
from scanner.config import DATA_DIR, ROOT


def sessions(start=date(2026, 11, 2), n=30):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bars(start=date(2026, 11, 2), n=30, base=10.0, step=0.1, high_bump=0.5):
    """(date, open, high, low, close): close rises `step` a session; one spike high on session 7."""
    out = []
    for i, d in enumerate(sessions(start, n)):
        c = round(base + step * i, 4)
        out.append((d, c, c + (high_bump if i == 7 else 0.05), c - 0.05, c))
    return out


B = bars()
S = sessions()


# ---------------------------------------------------------------- pure

def test_score_row_fills_horizons_from_the_entry_session_close():
    cells = scorecard.score_row({"date": "2026-11-02", "ticker": "AAA"}, "date", B)
    assert cells["price_0d"] == 10.0
    assert (cells["price_1d"], cells["ret_1d_pct"]) == (10.1, 1.0)
    assert (cells["price_5d"], cells["ret_5d_pct"]) == (10.5, 5.0)
    assert (cells["price_10d"], cells["ret_10d_pct"]) == (11.0, 10.0)
    assert (cells["price_20d"], cells["ret_20d_pct"]) == (12.0, 20.0)
    assert cells["max_gain_20d_pct"] == 20.5       # highest high in sessions 1-20: 12.05 (session 20), above the 11.2 spike
    assert cells["max_gain_20d_pct"] == round((max(b[2] for b in B[1:21]) / 10.0 - 1) * 100, 2)


def test_weekend_alert_enters_on_the_next_session_and_horizons_wait_for_their_sessions():
    sunday = {"date": "2026-11-08", "ticker": "AAA"}                  # entry = Monday 2026-11-09 (index 5)
    cells = scorecard.score_row(sunday, "date", B[:12])               # only 6 sessions after entry exist
    assert cells["price_0d"] == 10.5 and cells["price_5d"] == 11.0
    assert "price_10d" not in cells and "price_20d" not in cells and "max_gain_20d_pct" not in cells
    assert scorecard.score_row({"date": "2026-12-30", "ticker": "AAA"}, "date", B) == {}    # not traded yet


def test_filled_cells_are_never_overwritten():
    row = {"date": "2026-11-02", "ticker": "AAA", "price_0d": "9.0", "ret_1d_pct": "7.77"}
    cells = scorecard.score_row(row, "date", B)
    assert "price_0d" not in cells and "ret_1d_pct" not in cells
    assert cells["ret_5d_pct"] == round((10.5 / 9.0 - 1) * 100, 2)     # later horizons use the stored entry


def test_logged_prices_are_never_the_entry_only_the_next_close_after_the_alert():
    row = {"entry_date": "2026-11-02", "ticker": "AAA", "entry_price": "9.80", "alert_utc": "2026-11-02T11:00+00:00"}
    assert scorecard.score_row(row, "entry_date", B)["price_0d"] == 10.0      # Monday's close (21:00 UTC), not 9.80
    pence = {"entry_date": "2026-11-02", "ticker": "AAA.L", "entry_price": "1000", "alert_utc": "2026-11-02T11:00+00:00"}
    assert scorecard.score_row(pence, "entry_date", B)["price_0d"] == 10.0    # pence entry_price ignored: no 100x


@pytest.mark.parametrize("ticker, at, entry", [
    ("AAA", "2026-11-02T21:30+00:00", 10.1),     # catalyst scan after the US close (16:00 ET = 21:00 UTC) -> next session
    ("AAA", "2026-11-02T20:59+00:00", 10.0),     # one minute before the close -> that close is still tradeable
    ("AAA.L", "2026-11-02T18:00+00:00", 10.1),   # 18:00 UTC scan is after London's 16:30 close -> next session
    ("AAA.L", "2026-11-02T12:30+00:00", 10.0),   # 12:30 RNS run -> same-day London close
    ("AAA", "2026-11-06T22:45+00:00", 10.5)])    # Friday after the close -> Monday (index 5)
def test_alert_after_the_close_enters_on_the_next_session(ticker, at, entry):
    row = {"date": at[:10], "run_utc": at, "ticker": ticker}
    assert scorecard.score_row(row, "date", B)["price_0d"] == entry


def test_session_close_follows_daylight_saving():
    assert scorecard.session_close_utc(date(2026, 7, 1), "AAA").hour == 20        # EDT
    assert scorecard.session_close_utc(date(2026, 12, 1), "AAA").hour == 21       # EST
    assert scorecard.session_close_utc(date(2026, 7, 1), "X.L").strftime("%H:%M") == "15:30"   # BST
    assert scorecard.session_close_utc(date(2026, 12, 1), "X.L").strftime("%H:%M") == "16:30"


def test_uk_pence_quotes_are_converted_to_gbp():
    gbp = scorecard.to_gbp([(S[0], 935.5, 940.0, 930.0, 937.0)], "GBp")
    assert gbp == [(S[0], 9.355, 9.4, 9.3, 9.37)]
    assert scorecard.to_gbp([(S[0], 1.0, 2.0, 0.5, 1.5)], "USD") == [(S[0], 1.0, 2.0, 0.5, 1.5)]


@pytest.mark.parametrize("ticker, hhmm, counted", [("AAA", (20, 0), False), ("AAA", (21, 15), True),
                                                   ("AAA.L", (16, 30), False), ("AAA.L", (16, 45), True)])
def test_todays_bar_counts_only_after_that_markets_close(ticker, hhmm, counted):
    today = S[-1]
    now = datetime(today.year, today.month, today.day, *hhmm, tzinfo=timezone.utc)
    assert (scorecard.completed(B, ticker, now)[-1][0] == today) is counted


def test_summary_win_rate_averages_and_best_worst():
    rows = [{"ticker": "AAA", "ret_5d_pct": "4.0", "ret_10d_pct": "6.0", "ret_20d_pct": "12.0"},
            {"ticker": "BBB", "ret_5d_pct": "-2.0", "ret_10d_pct": "-3.0"},
            {"ticker": "CCC", "ret_1d_pct": "0.5"},
            {"ticker": "DDD"}]
    s = scorecard.summarize("OPTIONS", rows)
    assert (s["alerts"], s["scored_5d"], s["win_rate_pct"]) == (4, 2, 50.0)
    assert (s["avg_5d"], s["avg_10d"], s["avg_20d"]) == (1.0, 1.5, 12.0)
    assert s["best"] == (12.0, 20, "AAA") and s["worst"] == (-3.0, 10, "BBB")
    md = scorecard.markdown([s, scorecard.summarize("PEAD", [])], date(2026, 12, 21))
    assert "| OPTIONS | 4 | 2 | 50.0% | +1.00% | +1.50% | +12.00% | AAA +12.00% (20d) | BBB -3.00% (10d) |" in md
    assert "| PEAD | 0 | 0 | — | — | — | — | — | — |" in md
    assert "test window 2026-12-07 → 2027-01-06 (day 14 of 30)" in md


# ---------------------------------------------------------------- run over all six ledgers

LEDGER_ROWS = {
    "paper_ledger.csv": ["entry_date,ticker,phrase,entry_price,alerted", "2026-11-02,AAA,SEARCH_SURGE: x,10.0,yes"],
    "insider_ledger.csv": ["date,run_utc,ticker,type,total_usd,alerted", "2026-11-02,x,BBB,INSIDER_SINGLE_LARGE,300000,True"],
    "pead_ledger.csv": ["date,run_utc,ticker,type,alerted", "2026-11-03,x,AAA,PEAD_BREAKOUT,True"],
    "uk_rns_ledger.csv": ["date,run_utc,ticker,type,value_gbp,alerted", "2026-11-02,x,CCC.L,UK_PDMR_BUY,222649.0,True"],
    "options_ledger.csv": ["date,run_utc,ticker,type,call_volume,alerted", "2026-11-02,x,BBB,OPTIONS_SWEEP,1200,True"],
    "confluence_ledger.csv": ["date,run_utc,ticker,label,scanners,alerted",
                              "2026-11-04,x,BBB,PRE_JUMP_PAIR,INSIDER_CLUSTER+OPTIONS_SWEEP,True"],
}
NOW = datetime(2026, 12, 4, 22, 45, tzinfo=timezone.utc)


def seed(d):
    for name, lines in LEDGER_ROWS.items():
        (d / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def fake_fetch(calls):
    def fetch(tickers, start):
        calls.append((tuple(tickers), start))
        return {"AAA": B, "BBB": bars(step=-0.1), "CCC.L": bars(base=9.0)}   # one batched call
    return fetch


def snapshot(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir()) if p.is_file()}


def test_run_scores_all_six_ledgers_keeping_their_columns(tmp_path):
    seed(tmp_path)
    calls = []
    out = scorecard.run(now=NOW, data_dir=tmp_path, fetch=fake_fetch(calls))
    assert calls == [(("AAA", "BBB", "CCC.L", "SPY", "^FTSE"), date(2026, 9, 18))]   # once, all tickers + the two benchmarks, from 45 days before the first alert
    assert sorted(out["written"]) == sorted(list(LEDGER_ROWS) + ["learnings.json", "scorecard_summary.md", "scorecard_marks.json", "open_trades.json"])
    for name, lines in LEDGER_ROWS.items():
        header, rows = csvlog.read(tmp_path / name)
        assert header == lines[0].split(",") + csvlog.SCORE_COLS                 # old columns first, unchanged
        assert [list(r.values())[:len(lines[0].split(","))] for r in rows] == [lines[1].split(",")]
        assert rows[0]["ret_20d_pct"] != ""
    _, opt = csvlog.read(tmp_path / "options_ledger.csv")
    assert (opt[0]["price_0d"], opt[0]["ret_5d_pct"], opt[0]["ret_20d_pct"]) == ("10.0", "-5.0", "-20.0")
    _, pead = csvlog.read(tmp_path / "pead_ledger.csv")
    assert pead[0]["price_0d"] == "10.1"                                           # entry = its own date's close
    md = (tmp_path / "scorecard_summary.md").read_text(encoding="utf-8")
    assert "| COMMERCE | 1 | 1 | 100.0% | +5.00% | +10.00% | +20.00% | AAA +20.00% (20d) | AAA +20.00% (20d) |" in md
    assert "| INSIDER | 1 | 1 | 0.0% | -5.00% |" in md and "| CONFLUENCE | 1 | 1 |" in md
    # a second run on the same prices has nothing left to fill: no file is rewritten
    before = snapshot(tmp_path)
    again = scorecard.run(now=NOW, data_dir=tmp_path, fetch=fake_fetch([]))
    assert again["cells_filled"] == 0 and again["written"] == [] and snapshot(tmp_path) == before


def test_missing_prices_leave_rows_blank_and_never_crash(tmp_path):
    seed(tmp_path)
    out = scorecard.run(now=NOW, data_dir=tmp_path, fetch=lambda t, s: {})
    assert out["cells_filled"] == 0 and out["written"] == ["learnings.json", "scorecard_summary.md", "scorecard_marks.json", "open_trades.json"]
    assert csvlog.read(tmp_path / "pead_ledger.csv")[0] == LEDGER_ROWS["pead_ledger.csv"][0].split(",")


def test_dry_run_is_read_only(tmp_path, capsys):
    seed(tmp_path)
    before = snapshot(tmp_path)
    out = scorecard.run(dry_run=True, now=NOW, data_dir=tmp_path, fetch=fake_fetch([]))
    assert out["cells_filled"] > 0 and out["written"] == [] and snapshot(tmp_path) == before
    from scanner import __main__ as cli
    import scanner.scorecard as sc_mod
    orig = sc_mod.run
    sc_mod.run = lambda dry_run=False: orig(dry_run=dry_run, now=NOW, data_dir=tmp_path, fetch=fake_fetch([]))
    try:
        assert cli.main(["scorecard", "--dry-run"]) == 0
    finally:
        sc_mod.run = orig
    assert "(dry run: nothing written)" in capsys.readouterr().out and snapshot(tmp_path) == before


# ---------------------------------------------------------------- writers keep the scorecard columns

def test_every_ledger_writer_keeps_scorecard_columns(tmp_path):
    seed(tmp_path)
    scorecard.run(now=NOW, data_dir=tmp_path, fetch=fake_fetch([]))
    # catalyst / RNS / options ledgers: store.append_ledger with their own (shorter) field list
    store.append_ledger([{"date": "2026-12-04", "ticker": "ZZZ", "type": "OPTIONS_SWEEP", "call_volume": 900}],
                        tmp_path / "options_ledger.csv", ["date", "run_utc", "ticker", "type", "call_volume", "alerted"])
    header, rows = csvlog.read(tmp_path / "options_ledger.csv")
    assert header[-len(csvlog.SCORE_COLS):] == csvlog.SCORE_COLS and rows[0]["ret_20d_pct"] == "-20.0"
    assert rows[1]["ticker"] == "ZZZ" and rows[1]["ret_20d_pct"] == ""
    # paper ledger: rewrites every row through its own FIELDS
    ledger.append([{"ticker": "YYY", "phrase": "p", "confidence": "HIGH"}], date(2026, 12, 4), 7, set(),
                  csv_path=tmp_path / "paper_ledger.csv", jsonl_path=tmp_path / "paper_ledger.jsonl")
    header, rows = csvlog.read(tmp_path / "paper_ledger.csv")
    assert set(csvlog.SCORE_COLS) <= set(header) and rows[0]["ret_20d_pct"] == "20.0" and rows[1]["ticker"] == "YYY"
    # a new column from a writer extends the header instead of shifting rows
    text = csvlog.append_text("a,b\n1,2\n", [{"a": 3, "b": 4, "c": 5}], ["a", "b", "c"])
    assert text == "a,b,c\n1,2,\n3,4,5\n"


def test_confluence_append_keeps_scorecard_columns(tmp_path):
    (tmp_path / "confluence_ledger.csv").write_text(
        ",".join(confluence.LEDGER_FIELDS + csvlog.SCORE_COLS) + "\n" +
        ",".join(["2026-11-04", "x", "OLD"] + [""] * (len(confluence.LEDGER_FIELDS) - 3) + ["10.0"] +
                 [""] * (len(csvlog.SCORE_COLS) - 1)) + "\n", encoding="utf-8")
    with open(tmp_path / "paper_ledger.csv", "w", encoding="utf-8", newline="") as f:
        f.write("entry_date,ticker,phrase,alerted,layer\n2026-12-03,ELF,SEARCH_SURGE: x,yes,SEARCH_SURGE\n")
    store.save({"alerted": {"OPTIONS_SWEEP:ELF": "2026-12-04"}}, tmp_path / "options_state.json")
    confluence.run(now=NOW, data_dir=tmp_path, cfg={}, send=lambda t, b: 1, earnings_fn=lambda t, n: None)
    header, rows = csvlog.read(tmp_path / "confluence_ledger.csv")
    assert header[-len(csvlog.SCORE_COLS):] == csvlog.SCORE_COLS
    assert [(r["ticker"], r["price_0d"]) for r in rows] == [("OLD", "10.0"), ("ELF", "")]


def test_fast_watch_merge_csv_does_not_duplicate_a_scored_row():
    committed = "date,ticker\n2026-12-01,AAA\n"
    scored = csvlog.render(["date", "ticker"] + csvlog.SCORE_COLS, [{"date": "2026-12-01", "ticker": "AAA",
                                                                    "price_0d": "10"}])
    job = committed + "2026-12-04,BBB\n"                     # the job's copy predates the scorecard run
    _, rows = csvlog.parse(store.merge_csv(scored, job))
    assert [(r["ticker"], r["price_0d"]) for r in rows] == [("AAA", "10"), ("BBB", "")]


# ---------------------------------------------------------------- OLPX cleanup

def test_olpx_is_out_of_the_universe_and_the_data_files():
    uni = yaml.safe_load((ROOT / "config/universe.yaml").read_text(encoding="utf-8"))
    tickers = [c["ticker"] for c in (uni.get("companies") or uni.get("universe") or uni if isinstance(uni, list)
                                     else next(v for v in uni.values() if isinstance(v, list)))]
    assert "OLPX" not in tickers and len(tickers) >= 100
    assert "OLPX" not in json.loads((DATA_DIR / "state.json").read_text(encoding="utf-8")).get("shopify", {})
    site = json.loads((DATA_DIR / "site.json").read_text(encoding="utf-8"))
    assert all(c.get("ticker") != "OLPX" for c in site["commerce"]["cards"])
    cache = json.loads((DATA_DIR / "cache/universe.json").read_text(encoding="utf-8"))
    assert all(s.get("ticker") != "OLPX" for s in cache["stocks"]) and cache["count"] == len(cache["stocks"])
