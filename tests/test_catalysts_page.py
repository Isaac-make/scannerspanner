"""The dashboard's Catalysts tab (assets/catalysts.js) against the Python it mirrors.

The page reads the scanners' ledgers and state files straight from data/ and computes the
scorecard in the browser, so these run the real JS in Node and check it agrees with
scanner/csvlog.parse and scanner/scorecard.summarize on the same rows. Skipped without Node.
"""
import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from scanner import csvlog, scorecard

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "assets" / "catalysts.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


def js(expr: str, data=None):
    """Evaluate `expr` in Node with C = catalysts.js's exports and D = data; returns its JSON."""
    prog = (f"const C = require({json.dumps(str(JS))});"
            "const D = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            f"Promise.resolve(({expr})).then(v => process.stdout.write(JSON.stringify(v)));")
    r = subprocess.run([NODE, "-e", prog], input=json.dumps(data), capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def plain(x):
    return json.loads(json.dumps(x))  # tuples -> lists, as JSON has them


ROWS = [
    {"date": "2026-12-01", "ticker": "AOUT", "reason": 'beat, "big" one', "ret_1d_pct": "1.5", "ret_5d_pct": "4.25",
     "ret_10d_pct": "", "ret_20d_pct": "12.5"},
    {"date": "2026-12-02", "ticker": "ELF", "reason": "line one\nline two", "ret_5d_pct": "-3.1", "ret_10d_pct": "-7.77"},
    {"date": "2026-12-03", "ticker": "LWAY", "reason": "", "ret_5d_pct": "0", "ret_1d_pct": "-0.4"},
    {"date": "2026-12-04", "ticker": "BGS", "reason": "no returns yet"},
    {"date": "2026-12-05", "ticker": "SONO", "reason": "x", "ret_5d_pct": "nan", "ret_1d_pct": "2.333"},
]
FIELDS = ["date", "ticker", "reason"] + csvlog.SCORE_COLS


@needs_node
def test_csv_parser_matches_csvlog_on_quotes_commas_and_newlines():
    text = csvlog.render(FIELDS, ROWS)
    assert js("C.parseCSV(D)", text) == csvlog.parse(text)[1]
    assert js("C.parseCSV(D)", text.replace("\n", "\r\n").replace("line one\r\nline two", "line one\nline two")) == \
        csvlog.parse(text)[1]
    assert js("C.parseCSV(D)", "") == [] and js("C.parseCSV(D)", "date,ticker\n") == []


@needs_node
@pytest.mark.parametrize("rows", [ROWS, [], ROWS[3:4], ROWS[:2] + ROWS[:2]])
def test_scorecard_maths_matches_scorecard_summarize(rows):
    parsed = csvlog.parse(csvlog.render(FIELDS, rows))[1]  # as the page sees them: strings from the CSV
    assert js("C.summarize('PEAD', D)", parsed) == plain(scorecard.summarize("PEAD", parsed))


@needs_node
@pytest.mark.parametrize("today", ["2026-11-01", "2026-12-07", "2026-12-20", "2027-01-06", "2027-03-01"])
def test_window_day_matches_the_scorecard_markdown(today):
    md = scorecard.markdown([], date.fromisoformat(today))
    assert f"(day {js('C.windowDay(D)', today + 'T15:00:00Z')} of 30)" in md


@needs_node
def test_scanners_and_window_match_scorecard_ledgers():
    got = js("C.SCANNERS.map(s => [s.key, s.ledger, s.date])")
    assert got == [list(x) for x in scorecard.LEDGERS]
    assert js("C.WINDOW_END") == scorecard.WINDOW_END.isoformat()


@needs_node
def test_state_files_exist_under_the_names_the_scanners_write():
    states = js("C.SCANNERS.filter(s => s.state).map(s => [s.key, s.state, s.workflow])")
    src = {"INSIDER": "scanner/catalysts/store.py", "PEAD": "scanner/catalysts/store.py",
           "UK_RNS": "scanner/catalysts/uk_rns.py", "OPTIONS": "scanner/catalysts/options_flow.py",
           "MATERIAL_8K": "scanner/catalysts/store.py", "WIDENET": "scanner/wide_net.py",
           "INDEX_INCLUSION": "scanner/catalysts/index_inclusion.py"}
    for key, state, workflow in states:
        text = (ROOT / src[key]).read_text(encoding="utf-8")
        assert state in text or f'state_path("{state[:-len("_state.json")]}"' in text, (key, state)
        assert (ROOT / ".github" / "workflows" / workflow).exists(), workflow


@needs_node
def test_last_run_counts_ints_and_lists_alike():
    options = {"last_run": {"run_utc": "2026-12-06T18:28+00:00", "tickers": 85, "hits": [], "data_missing": 11,
                            "dry_run": False, "pushes_sent": 0}}
    uk = {"last_run": {"run_utc": "2026-12-06T18:27+00:00", "tickers": 16, "hits": [{"t": 1}], "data_missing": ["A", "B"]}}
    pead = {"last_run": {"run_utc": "2026-12-06T18:25+00:00", "tickers": 101, "hits": 1, "data_missing": 0}}
    got = js("D.map(C.lastRun)", [options, uk, pead, {}, None])
    assert [(g["tickers"], g["hits"], g["data_missing"]) for g in got[:3]] == [(85, 0, 11), (16, 1, 2), (101, 1, 0)]
    assert got[3:] == [None, None]


@needs_node
def test_load_reads_ledgers_and_states_and_treats_missing_files_as_empty():
    files = {"pead_ledger.csv": csvlog.render(FIELDS, ROWS), "pead_state.json": {"last_run": {"tickers": 101, "hits": 1}},
             "options_state.json": {"last_run": {"tickers": 85, "hits": []}}}
    expr = """C.load('data/', async url => {
      const name = url.replace(/^data\\//, '').replace(/\\?.*$/, '');
      if (name === 'uk_rns_ledger.csv') throw new Error('network');
      if (!(name in D)) return { ok: false };
      const body = D[name];
      return { ok: true, text: async () => body, json: async () => body };
    }).then(x => ({ s: x.scanners.map(s => [s.key, s.rows.map(r => r.ticker), s.last_run && s.last_run.tickers, s.ledger_found]),
                    alerts: x.summary.map(s => s.alerts) }))"""
    got = js(expr, files)
    assert got["s"] == [["COMMERCE", [], None, False], ["INSIDER", [], None, False],
                        ["PEAD", ["SONO", "BGS", "LWAY", "ELF", "AOUT"], 101, True],  # newest first
                        ["UK_RNS", [], None, False], ["OPTIONS", [], 85, False], ["MATERIAL_8K", [], None, False],
                        ["WIDENET", [], None, False], ["INDEX_INCLUSION", [], None, False], ["CONFLUENCE", [], None, False]]
    assert got["alerts"] == [0, 0, 5, 0, 0, 0, 0, 0, 0]


def test_page_loads_the_script_and_has_the_catalysts_tab():
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert '<script src="assets/catalysts.js"></script>' in page
    assert page.index("assets/catalysts.js") < page.index('"use strict";\nconst VIEWS')
    assert re.search(r'\["catalysts", "Catalysts",', page) and "  catalysts() {" in page
    for key in ("OPTIONS", "INSIDER", "PEAD", "UK_RNS", "CONFLUENCE"):
        assert re.search(rf"^  {key}: ", page, re.M), key  # a description and a column set each
