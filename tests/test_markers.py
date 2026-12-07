"""Offline tests for the marker-first scan: marker extraction, false-positive filtering,
confidence gating, DATA_MISSING accounting, alert gating and the append-only paper ledger."""
import csv
import json
import time
from datetime import date, timedelta

import pytest

from scanner import ledger, markers, notify
from scanner.markers import DATA_MISSING, HIGH, LOW, MEDIUM, NOT_CHECKED, NO_PRICE, SIGNAL, WEAK

UNIVERSE = [
    {"ticker": "CROX", "name": "Crocs, Inc.", "brands": ["HEYDUDE", "Crocs"], "products": [{"name": "HEYDUDE Wally"}]},
    {"ticker": "HNST", "name": "The Honest Company", "brands": ["Honest"]},
    {"ticker": "FNKO", "name": "Funko", "brands": ["Funko"], "products": [{"name": "Pop! Mystery"}]},
    {"ticker": "LIC", "name": "Licensor Co", "relationship": "licensor", "brands": ["Zorblax"]},
    {"ticker": "AAA", "name": "Alpha Corp", "brands": ["Twinbrand"]},
    {"ticker": "BBB", "name": "Beta Corp", "brands": ["Twinbrand"]},
]
INDEX = markers.alias_index(UNIVERSE)
AMB = markers.AMBIGUOUS_BASE


def match(phrase):
    return markers.match_phrase(phrase, INDEX, AMB)


# ---------------------------------------------------------------- marker extraction
@pytest.mark.parametrize("text,expected", [
    ("The Halo Glow is SOLD OUT everywhere", ["sold out"]),
    ("selling out in every store near me", ["sold out"]),
    ("Finally restocked at Ulta!", ["restock"]),
    ("it's back in stock, go", ["restock"]),
    ("I switched to HEYDUDE last month", ["switched to"]),
    ("switching over to kefir", ["switched to"]),
    ("Is the Wally worth the hype?", ["worth the hype"]),
    ("I am obsessed with these", ["obsessed"]),
    ("Obsessed. Sold out again. Restock when?", ["sold out", "restock", "obsessed"]),
])
def test_markers_detected(text, expected):
    assert sorted(markers.markers_in(text)) == sorted(expected)


@pytest.mark.parametrize("text", [
    "I sold my old couch",                      # "sold" alone is not a marker
    "In stock now at Target",                   # no marker
    "",
])
def test_no_marker(text):
    assert markers.markers_in(text) == []


# ---------------------------------------------------------------- false-positive filtering
@pytest.mark.parametrize("text", [
    "Taylor Swift tickets sold out in minutes",
    "The stadium tour is sold out",
    "Finally switched to Linux and I'm obsessed",
    "Bitcoin restock? obsessed with crypto",
    "Concert sold out, worth the hype",
])
def test_false_positive_contexts_are_filtered(text):
    assert markers.markers_in(text) == []


def test_extract_phrases_keeps_brands_drops_retailers_and_markers():
    ph = markers.extract_phrases("Halo Glow is SOLD OUT at Ulta again")
    assert "halo glow" in ph
    assert not {"ulta", "sold out", "sold", "out"} & ph


def test_extract_phrases_catches_lowercase_after_intro():
    ph = markers.extract_phrases("I switched to kefir and never looked back")
    assert "kefir" in ph and "kefir and" not in ph


def test_sentence_starters_and_filler_are_not_phrases():
    ph = markers.extract_phrases("Anyone else obsessed? PSA: Finally restocked. Thanks!")
    assert ph == set()


@pytest.mark.parametrize("phrase,ok", [("2024", False), ("the", False), ("a", False),
                                       ("one two three four five", False), ("HEYDUDE Wally", True)])
def test_is_candidate(phrase, ok):
    assert markers.is_candidate(phrase) is ok


def _doc(i, community, phrases, mk=("sold out",)):
    return {"id": f"d{i}", "community": community, "phrases": set(phrases), "markers": list(mk),
            "source": "arctic_shift", "url": f"https://x/{i}"}


def test_repeated_phrases_need_posts_and_communities():
    one_place = [_doc(i, "r/a", ["heydude"]) for i in range(5)]
    assert markers.repeated_phrases(one_place, 3, 2) == {}  # 5 posts, one community: not repeated across places
    spread = [_doc(0, "r/a", ["heydude"]), _doc(1, "r/b", ["heydude"]), _doc(2, "r/a", ["heydude"])]
    out = markers.repeated_phrases(spread, 3, 2)
    assert out["heydude"]["posts"] == 3 and out["heydude"]["communities"] == ["r/a", "r/b"]
    two = [_doc(0, "r/a", ["heydude"]), _doc(1, "r/b", ["heydude"])]
    assert markers.repeated_phrases(two, 3, 2) == {}  # too few posts


def test_same_post_is_counted_once():
    d = _doc(0, "r/a", ["heydude"])
    out = markers.repeated_phrases([d, d, d, _doc(1, "r/b", ["heydude"])], 3, 2)
    assert out == {}


# ---------------------------------------------------------------- confidence gating
@pytest.mark.parametrize("phrase,ticker,conf", [
    ("heydude", "CROX", HIGH),            # distinctive brand, exact
    ("heydude wally", "CROX", HIGH),      # product, exact
    ("pop mystery", "FNKO", HIGH),        # multi-word product, exact
    ("heydude clogs", "CROX", MEDIUM),    # contains the brand plus other words
    ("honest", "HNST", MEDIUM),           # brand that is also an ordinary word
    ("pop", "FNKO", LOW),                 # only part of an alias
    ("zorblax", "LIC", MEDIUM),           # licensor: capped at medium
    ("twinbrand", "AAA", LOW),            # two tickers tie
])
def test_match_confidence(phrase, ticker, conf):
    m = match(phrase)
    assert m["ticker"] == ticker and m["confidence"] == conf


def test_tie_lists_the_other_ticker():
    assert match("twinbrand")["ambiguous_with"] == ["BBB"]


def test_unrelated_phrase_has_no_match():
    assert match("stanley cup") is None
    assert match("crocodile") is None  # no substring matching: "croc" words must match whole


def test_keep_drops_low_and_none():
    assert markers.keep({"confidence": HIGH}) and markers.keep({"confidence": MEDIUM})
    assert not markers.keep({"confidence": LOW}) and not markers.keep(None)


def test_alert_gate_high_and_priced_only():
    hits = markers.attach_prices(
        [{"ticker": "CROX", "phrase": "heydude", "confidence": HIGH},
         {"ticker": "HNST", "phrase": "honest", "confidence": MEDIUM},
         {"ticker": "ZZZ", "phrase": "zorb", "confidence": HIGH}],
        {"CROX": {"price": 81.2, "move_30d_pct": 4.0}, "HNST": {"price": 3.1, "move_30d_pct": 1.0}})
    assert hits[2]["flags"] == [NO_PRICE] and hits[0]["flags"] == []
    assert [h["ticker"] for h in markers.to_alert(hits)] == ["CROX"]


@pytest.mark.proven_edge
def test_alert_markers_sends_only_gated_hits(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "_send", lambda title, body, *a, **k: sent.append((title, body)) or 1)
    hits = [{"ticker": "CROX", "phrase": "heydude", "confidence": HIGH, "alias": "HEYDUDE", "posts": 4,
             "communities": ["r/a", "r/b"], "markers": ["sold out"], "entry_price": 81.2, "move_30d_pct": 4.0,
             "flags": []},
            {"ticker": "ZZZ", "phrase": "zorb", "confidence": HIGH, "alias": "Zorb", "posts": 4,
             "communities": ["r/a", "r/b"], "markers": ["restock"], "entry_price": None, "move_30d_pct": None,
             "flags": [NO_PRICE]}]
    notify.alert_markers(hits)
    assert len(sent) == 1 and "CROX" in sent[0][1] and "ZZZ" not in sent[0][1]
    sent.clear()
    assert notify.alert_markers(hits[1:]) == 0 and sent == []  # zero-noise rule


def test_pct_move():
    today = date(2026, 12, 5)
    closes = [(today - timedelta(days=40), 10.0), (today - timedelta(days=30), 10.0), (today, 12.5)]
    assert markers.pct_move(closes, today) == 25.0
    assert markers.pct_move([(today, 12.5)], today) is None


# ---------------------------------------------------------------- DATA_MISSING vs weak
def test_status_missing_is_not_weak():
    assert markers.status_for(None, 0, "rate_limited") == {"status": DATA_MISSING, "docs": 0, "marker_docs": 0,
                                                            "reason": "rate_limited"}
    assert markers.status_for([], 0)["status"] == WEAK
    assert markers.status_for([{}] * 5, 0)["status"] == WEAK
    assert markers.status_for([{}] * 5, 2)["status"] == SIGNAL


def test_tally_fills_unchecked_sources():
    t = markers.tally({"arctic_shift": markers.status_for([], 0)})
    assert t["arctic_shift"]["status"] == WEAK
    assert t["google_news"]["status"] == NOT_CHECKED and t["serpapi_reddit"]["status"] == NOT_CHECKED


def test_scan_end_to_end_offline(monkeypatch):
    posts = [("r/a", "HEYDUDE Wally sold out at every store"), ("r/b", "Finally restocked: HEYDUDE Wally"),
             ("r/c", "obsessed with my HEYDUDE Wally"), ("r/a", "Pop sold out again"), ("r/b", "Pop restock today"),
             ("r/c", "obsessed with Pop"), ("r/a", "Taylor Swift tickets sold out"),
             ("r/b", "Stanley Quencher sold out"), ("r/c", "Stanley Quencher restock"), ("r/a", "obsessed, Stanley Quencher")]
    docs = [markers._doc(f"u{i}", t, "arctic_shift", c, f"https://r/{i}", None) for i, (c, t) in enumerate(posts)]
    monkeypatch.setattr(markers, "from_arctic", lambda days, deadline: (docs, None))
    monkeypatch.setattr(markers, "from_news", lambda days, deadline: (None, "request_failed"))
    monkeypatch.setattr(markers, "from_serpapi", lambda n: (None, "not_configured (SERPAPI_KEY)"))
    monkeypatch.setattr(markers, "universe", lambda: UNIVERSE)
    out = markers.scan(time.time() + 600)
    assert [(h["ticker"], h["phrase"], h["confidence"]) for h in out["hits"]] == [("CROX", "heydude wally", HIGH)]
    assert out["hits"][0]["posts"] == 3
    st = out["source_status"]
    assert st["arctic_shift"]["status"] == SIGNAL and st["arctic_shift"]["marker_docs"] == 9  # tickets post filtered
    assert st["google_news"]["status"] == DATA_MISSING and st["serpapi_reddit"]["reason"].startswith("not_configured")
    assert {"phrase": "pop", "ticker": "FNKO"}.items() <= next(d for d in out["dropped_low"] if d["phrase"] == "pop").items()
    assert any(u["phrase"] == "stanley quencher" for u in out["unmatched_top"])


def test_scan_past_deadline_marks_not_checked(monkeypatch):
    monkeypatch.setattr(markers, "universe", lambda: UNIVERSE)
    out = markers.scan(time.time() - 1)
    assert all(v["status"] == NOT_CHECKED for v in out["source_status"].values()) and out["hits"] == []


# ---------------------------------------------------------------- paper ledger
def _hit(t, p, conf=HIGH, price=10.0):
    return {"ticker": t, "phrase": p, "confidence": conf, "alias": p, "posts": 3, "communities": ["r/a", "r/b"],
            "markers": ["sold out"], "sources": ["arctic_shift"], "entry_price": price, "move_30d_pct": 1.0,
            "flags": [] if price else [NO_PRICE], "examples": ["https://r/1"]}


def test_ledger_appends_rows_with_required_fields(tmp_path):
    c, j = tmp_path / "l.csv", tmp_path / "l.jsonl"
    d = date(2026, 12, 5)
    rows = ledger.append([_hit("CROX", "heydude"), _hit("HNST", "honest", MEDIUM)], d, 30, {"CROX"}, c, j)
    assert len(rows) == 2
    got = list(csv.DictReader(open(c, encoding="utf-8")))
    assert [(r["entry_date"], r["ticker"], r["phrase"], r["confidence"], r["alerted"]) for r in got] == [
        ("2026-12-05", "CROX", "heydude", "high", "yes"), ("2026-12-05", "HNST", "honest", "medium", "no")]
    lines = [json.loads(x) for x in open(j, encoding="utf-8")]
    assert len(lines) == 2 and lines[0]["examples"] == ["https://r/1"]


def test_ledger_is_append_only_with_cooldown(tmp_path):
    c, j = tmp_path / "l.csv", tmp_path / "l.jsonl"
    d = date(2026, 12, 5)
    ledger.append([_hit("CROX", "heydude")], d, 30, set(), c, j)
    before = c.read_text(encoding="utf-8")
    assert ledger.append([_hit("CROX", "heydude")], d + timedelta(days=1), 30, set(), c, j) == []  # in cooldown
    assert c.read_text(encoding="utf-8") == before
    new = ledger.append([_hit("CROX", "heydude"), _hit("CROX", "heydude wally")], d + timedelta(days=2), 30, set(), c, j)
    assert [r["phrase"] for r in new] == ["heydude wally"]  # different phrase is a new row
    after = c.read_text(encoding="utf-8")
    assert after.startswith(before) and after.count("\n") == before.count("\n") + 1  # one header, rows only appended
    again = ledger.append([_hit("CROX", "heydude")], d + timedelta(days=30), 30, set(), c, j)
    assert len(again) == 1 and c.read_text(encoding="utf-8").startswith(after)
    assert len(ledger.read(c)) == 3 and len(open(j, encoding="utf-8").readlines()) == 3


def test_ledger_dedupes_within_one_run(tmp_path):
    c, j = tmp_path / "l.csv", tmp_path / "l.jsonl"
    rows = ledger.append([_hit("CROX", "heydude"), _hit("CROX", "heydude")], date(2026, 12, 5), 30, set(), c, j)
    assert len(rows) == 1


def test_ledger_logs_no_price_hits_with_flag(tmp_path):
    c, j = tmp_path / "l.csv", tmp_path / "l.jsonl"
    ledger.append([_hit("ZZZ", "zorb", price=None)], date(2026, 12, 5), 30, set(), c, j)
    r = ledger.read(c)[0]
    assert r["flags"] == NO_PRICE and r["entry_price"] == ""


def test_forward_returns_pending_until_due():
    e = date(2026, 9, 1)
    closes = [(e, 10.0), (e + timedelta(days=29), 11.0), (e + timedelta(days=30), 12.0), (e + timedelta(days=58), 9.0)]
    assert ledger.forward(10.0, closes, e, e + timedelta(days=10)) == {"30d": "pending", "60d": "pending", "90d": "pending"}
    assert ledger.forward(10.0, closes, e, e + timedelta(days=61)) == {"30d": 20.0, "60d": -10.0, "90d": "pending"}
    assert ledger.forward(None, closes, e, e + timedelta(days=95)) == {"30d": None, "60d": None, "90d": None}


# ---------------------------------------------------------------- noise seen in the live dry run (2026-12-06)
def test_html_and_headline_outlet_are_stripped():
    raw = '<a href="https://n/1">Crocs sold out</a>&nbsp;<font color="#6f6f6f">The Times</font>'
    assert markers.clean_text(raw) == "Crocs sold out The Times"
    assert "6f6f6f" not in markers.extract_phrases(markers.clean_text(raw))
    assert markers.strip_headline_source("HEYDUDE Wally sold out at Target - The Daily Times") == \
        "HEYDUDE Wally sold out at Target"


def test_apostrophes_and_outlet_words_are_not_phrases():
    ph = markers.extract_phrases("I've restocked. News: Times Daily Magazine obsessed")
    assert ph == set()


def test_intro_phrase_stops_at_sentence_end():
    ph = markers.extract_phrases("I switched to HEYDUDE Wally. PS5 restocks today")
    assert "heydude wally" in ph and not any("ps5" in p and "wally" in p for p in ph)
