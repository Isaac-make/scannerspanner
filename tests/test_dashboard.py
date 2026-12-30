"""Dashboard serializer for the commerce ladder: every ticker in config/universe.yaml becomes a
valid card (5 gate bars), the payload is strict JSON, and the daily workflow rebuilds it."""
import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from scanner import __main__ as cli, dashboard, site, state
from scanner.config import ROOT, universe

TODAY = date(2026, 12, 6)
UNI = universe()
TICKERS = [c["ticker"] for c in UNI]
N, N_UK = len(TICKERS), sum(t.endswith(".L") for t in TICKERS)

EARN_OK = {"status": "OK", "earnings_utc": "2027-01-11T21:00:00+00:00", "t48_exit_utc": "2027-01-08T21:00:00+00:00",
           "rolled_from_weekend": True, "source": "get_earnings_dates"}
LAG_PASS = {"status": "PASS", "price_volume": {"status": "OK", "price": 12.5, "move_30d_pct": 4.2, "volume_ratio": 1.1},
            "news": {"status": "PASS", "stories": 0}, "reason": None}


def base(t, **kw):
    co = next(c for c in UNI if c["ticker"] == t)
    return {"ticker": t, "name": co["name"], "channel": co["channel"], "layer_a": None, "layer_b": None,
            "layer_c": None, "discovery": None, "detail": None, "sources_ok": 1, "outcome": None, **kw}


def prescreen(t, status, trends=None, reason=None):
    return {"term": t, "geo": "GB" if t.endswith(".L") else "US",
            "prescreen": {"status": "SIGNAL" if status != "WEAK" or trends else "WEAK", "matched": [f"{t} restock"]},
            "trends": trends, "status": status, "reason": reason}


def records() -> list[dict]:
    """One record per universe ticker, covering every outcome shape commerce.run produces."""
    special = {
        # US WATCH: SEC revenue, earnings + T-48h, USD sizing
        "ELF": base("ELF", layer_b=prescreen("ELF", "SIGNAL", {"status": "SIGNAL", "ratio": 2.6, "recent": 61}),
                    layer_c={"status": "CONFIRMED", "positive_authors": 7, "negative_authors": 0, "brand": "e.l.f."},
                    discovery="SEARCH_SURGE", detail="'e.l.f.' US 7-day trends x2.6", lag=LAG_PASS,
                    revenue={"value": 1.3e9, "currency": "USD", "source": "SEC_VERIFIED", "basis": "annual",
                             "value_usd": 1.3e9, "band": "LOW"},
                    earnings=EARN_OK, outcome="WATCH", alert=True, alert_skip=None,
                    sizing={"status": "OK", "shares": 101, "price": 12.5, "currency": "USD", "quoted_in": "USD",
                            "budget": 1270.0, "cost": 1262.5, "note": "£1,000 = $1,270 at 1.2700 (GBPUSD=X)",
                            "fx_source": "GBPUSD=X"}),
        # UK WATCH via Shopify stockout: CONFIG_ESTIMATE, pence sizing, earnings missing
        "W7L.L": base("W7L.L", layer_a={"status": "OK", "reason": None, "products": 93, "events": [{"kind": "HERO_VARIANT"}]},
                      layer_c={"status": "UNCONFIRMED", "positive_authors": 2, "negative_authors": 0, "brand": "W7"},
                      discovery="DTC_STOCKOUT", detail="HERO_VARIANT Fresh Face / Light out 3 runs at 4.99",
                      lag={**LAG_PASS, "price_volume": {"status": "OK", "price": 167.6, "move_30d_pct": -6.9, "volume_ratio": 1.03}},
                      revenue={"value": 96.3e6, "currency": "GBP", "source": "CONFIG_ESTIMATE", "basis": "config",
                               "value_usd": 122.3e6, "band": "HIGH"},
                      earnings={"status": "DATA_MISSING", "reason": "missing"}, outcome="WATCH", alert=False,
                      alert_skip="social UNCONFIRMED: watching, not pushed",
                      sizing={"status": "OK", "shares": 596, "price": 1.676, "currency": "GBP", "quoted_in": "GBp",
                              "budget": 1000.0, "cost": 998.9, "note": "£1,000", "fx_source": None}),
        "COCO": base("COCO", layer_a={"status": "INVENTORY_UNAVAILABLE", "reason": "bot_blocked (HTTP 429)", "products": None, "events": []},
                     layer_b=prescreen("COCO", "WEAK"), routed_from_a=True,
                     outcome="INVENTORY_UNAVAILABLE -> SEARCH WEAK"),
        "FNKO": base("FNKO", layer_b=prescreen("FNKO", "SKIPPED", reason="serpapi: run cap of 3 reached"),
                     outcome="SEARCH SKIPPED"),
        "CARD.L": base("CARD.L", layer_b=prescreen("CARD.L", "WEAK", {"status": "WEAK", "ratio": 1.2, "recent": 43.4}),
                       outcome="SEARCH WEAK"),
        "CROX": base("CROX", layer_b=prescreen("CROX", "SIGNAL", {"status": "SIGNAL", "ratio": 3.1, "recent": 80}),
                     discovery="SEARCH_SURGE", detail="x3.1",
                     lag={"status": "FAIL", "price_volume": {"status": "OK", "price": 90.0, "move_30d_pct": 22.0,
                                                             "volume_ratio": 2.4}, "news": None,
                          "reason": "price already moved +22.0% in 30d"},
                     outcome="REJECTED_LAG: price already moved +22.0% in 30d"),
        "LULU": base("LULU", layer_b=prescreen("LULU", "SIGNAL", {"status": "SIGNAL", "ratio": 2.2, "recent": 50}),
                     discovery="SEARCH_SURGE", detail="x2.2", lag=LAG_PASS,
                     layer_c={"status": "CONFIRMED", "positive_authors": 9, "negative_authors": 0},
                     revenue={"value": 10.6e9, "currency": "USD", "source": "SEC_VERIFIED", "value_usd": 10.6e9,
                              "band": "TOO_LARGE"}, outcome="REJECTED_SCALE: trailing revenue $10.6B too large to move"),
        # free multi-source Layer B: news + social agree (no autocomplete) -> SPILLOVER; Trends enrichment skipped
        "NICL.L": base("NICL.L", layer_b={"term": "Vimto", "geo": "GB", "prescreen": {"status": "WEAK", "matched": []},
                                          "news": {"status": "SIGNAL", "outlets": 3, "negative": 0, "headlines": ["Vimto sold out"]},
                                          "sources": {"autocomplete": "WEAK", "news": "SIGNAL", "social": "SIGNAL"},
                                          "hits": ["news", "social"], "status": "SIGNAL", "min_sources": 2,
                                          "reason": "2/3 free sources agree: news, social", "trends": None},
                       layer_c={"status": "CONFIRMED", "positive_authors": 6, "negative_authors": 0, "brand": "Vimto",
                                "sources": {"bluesky": "ok", "youtube": "ok"}},
                       discovery="SPILLOVER", detail="'Vimto' GB 3 news outlets", lag=LAG_PASS,
                       revenue={"value": 179e6, "currency": "GBP", "source": "CONFIG_ESTIMATE", "basis": "config",
                                "value_usd": 232e6, "band": "HIGH"},
                       earnings=EARN_OK, outcome="WATCH", alert=True, alert_skip=None,
                       trends={"status": "SKIPPED", "term": "Vimto", "ratio": None, "reason": "serpapi: run cap of 3 reached",
                               "spent": False},
                       sizing={"status": "OK", "shares": 70, "price": 14.2, "currency": "GBP", "quoted_in": "GBp",
                               "budget": 1000.0, "cost": 994.0, "note": "£1,000", "fx_source": None}),
        "HNST": base("HNST", layer_a={"status": "OK", "reason": None, "products": 204, "events": []}, outcome="NO_STOCKOUT"),
        "YETI": {"ticker": "YETI", "name": "YETI Holdings", "channel": "WHOLESALE_ONLY", "discovery": None,
                 "sources_ok": 0, "outcome": "NOT_CHECKED (time budget)"},
        "BBW": {"ticker": "BBW", "name": "Build-A-Bear", "channel": "WHOLESALE_ONLY", "discovery": None,
                "sources_ok": 0, "outcome": "DATA_MISSING (error: KeyError)"},
        "ODD": base("ODD", layer_b=prescreen("ODD", "SIGNAL", {"status": "SIGNAL", "ratio": 2.4, "recent": 40}),
                    discovery="SEARCH_SURGE", detail="x2.4",
                    lag={"status": "DATA_MISSING", "price_volume": {"status": "DATA_MISSING", "price": float("nan"),
                                                                    "reason": "too few closes"},
                         "news": {"status": "PASS", "stories": 0}, "reason": None},
                    layer_c={"status": "NEGATIVE", "positive_authors": 3, "negative_authors": 4},
                    outcome="REJECTED_SOCIAL: recall / delay / discontinued chatter"),
    }
    out = []
    for t in TICKERS:
        out.append(special.get(t) or base(t, layer_b=prescreen(t, "WEAK"), outcome="SEARCH WEAK"))
    return out


def com_result(recs=None):
    recs = recs or records()
    return {"records": recs, "watch": [r for r in recs if r.get("outcome") == "WATCH"],
            "alerts": [r for r in recs if r.get("alert")], "ledger_rows": [], "pruned": ["OLD"],
            "sources_ok": sum(r.get("sources_ok", 0) for r in recs), "fx": [1.27, "GBPUSD=X"],
            "serpapi_month": {"month": "2026-12", "calls": 3, "recent": []}}


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """site.py reads data/ only: point it (and the state file) at a temp folder."""
    monkeypatch.setattr(site, "DATA_DIR", tmp_path)
    monkeypatch.setattr(site, "SITE", tmp_path / "site.json")
    monkeypatch.setattr(state, "PATH", tmp_path / "state.json")
    monkeypatch.setattr(site, "_ledger", lambda limit=200: {"rows": [], "summary": None, "as_of": None, "total": 0})
    monkeypatch.setattr(site, "_serpapi_usage", lambda: {"month": "2026-12", "calls": 3, "monthly_cap": 100})
    (tmp_path / "runs").mkdir()
    state.save({"watch": {"ELF": {"first_seen": "2026-12-06", "last_seen": "2026-12-06", "layer": "SEARCH_SURGE",
                                  "detail": "x2.6", "alerted_at": "2026-12-06"}}}, tmp_path / "state.json")
    return tmp_path


def write_run(d: Path, com: dict, day="2026-12-06", dry=False):
    (d / "runs" / f"{day}.json").write_text(json.dumps({
        "timestamp": f"{day}T11:04:00+00:00", "mode": "markers", "meta": {"dry_run": dry, "runtime_sec": 300},
        "hits": [], "dropped_low": [], "unmatched_top": [], "commerce": com, "positions": [], "exit_events": []},
        default=str), encoding="utf-8")


# ================================================================ serializer: every universe ticker
def test_universe_is_the_100_plus_ticker_commerce_universe():
    assert N >= 100 and N_UK >= 15


def test_payload_has_a_valid_card_for_every_universe_ticker(data_dir):
    write_run(data_dir, com_result())
    data = site.payload()
    assert dashboard.validate(data, set(TICKERS)) == []
    text = json.dumps(data, allow_nan=False)  # strict JSON: no NaN / Infinity
    back = json.loads(text)
    cards = back["commerce"]["cards"]
    assert sorted(c["ticker"] for c in cards) == sorted(TICKERS)
    assert sum(back["commerce"]["counts"].values()) == N
    for c in cards:
        assert [g["name"] for g in c["gates"]] == list(dashboard.GATES)
        assert all(g["status"] in dashboard.GATE_STATUSES and g["summary"] for g in c["gates"])
        assert c["market"] == ("UK" if c["ticker"].endswith(".L") else "US")
    u = back["commerce"]["universe"]
    assert (u["total"], u["us"], u["uk"]) == (N, N - N_UK, N_UK)
    assert set(u["config_revenue"]) >= {"FEVR.L", "DOCS.L", "CARD.L", "W7L.L", "WINE.L"}
    assert back["commerce"]["in_universe_not_in_run"] == [] and back["commerce"]["in_run_not_in_universe"] == []


def test_cards_sort_actionable_first(data_dir):
    write_run(data_dir, com_result())
    v = [c["verdict"] for c in site.payload()["commerce"]["cards"]]
    order = [dashboard.VERDICTS.index(x) for x in v]
    assert order == sorted(order) and v[0] == "WATCH"


# ================================================================ gate bars per layer
def cards_by_ticker():
    return {c["ticker"]: c for c in (dashboard.card(r) for r in records())}


def statuses(c):
    return [g["status"] for g in c["gates"]]


def test_us_watch_passes_every_gate_with_sec_tag_t48_and_usd_size():
    c = cards_by_ticker()["ELF"]
    assert c["verdict"] == "WATCH" and statuses(c) == ["NOT_RUN", "PASS", "PASS", "PASS", "PASS"]
    assert c["revenue"]["source"] == "SEC_VERIFIED" and "SEC_VERIFIED" in c["gates"][3]["summary"]
    assert "T-48h exit 2027-01-08T21:00Z" in c["gates"][4]["summary"] and "rolled back" in c["gates"][4]["summary"]
    assert c["sizing"]["currency"] == "USD" and c["sizing"]["shares"] == 101


def test_uk_watch_uses_config_estimate_and_pence_sizing_and_amber_for_missing_data():
    c = cards_by_ticker()["W7L.L"]
    assert c["verdict"] == "WATCH" and c["market"] == "UK"
    assert statuses(c) == ["PASS", "NOT_RUN", "WATCH", "PASS", "DATA_MISSING"]  # social UNCONFIRMED = amber WATCH
    assert c["revenue"]["source"] == "CONFIG_ESTIMATE"
    assert (c["sizing"]["currency"], c["sizing"]["quoted_in"], c["sizing"]["price"]) == ("GBP", "GBp", 1.676)
    assert c["earnings"]["status"] == "DATA_MISSING"


@pytest.mark.parametrize("ticker,verdict,gate_statuses", [
    ("COCO", "INVENTORY_UNAVAILABLE", ["INVENTORY_UNAVAILABLE", "FAIL", "NOT_RUN", "NOT_RUN", "NOT_RUN"]),
    ("FNKO", "RETRY", ["NOT_RUN", "SKIPPED", "NOT_RUN", "NOT_RUN", "NOT_RUN"]),
    ("CARD.L", "NO_SIGNAL", ["NOT_RUN", "FAIL", "NOT_RUN", "NOT_RUN", "NOT_RUN"]),
    ("CROX", "REJECTED", ["NOT_RUN", "PASS", "NOT_RUN", "FAIL", "NOT_RUN"]),
    ("LULU", "REJECTED", ["NOT_RUN", "PASS", "PASS", "FAIL", "NOT_RUN"]),
    ("HNST", "NO_SIGNAL", ["FAIL", "NOT_RUN", "NOT_RUN", "NOT_RUN", "NOT_RUN"]),
    ("YETI", "NOT_CHECKED", ["NOT_RUN"] * 5),
    ("BBW", "DATA_MISSING", ["NOT_RUN"] * 5),
    ("ODD", "REJECTED", ["NOT_RUN", "PASS", "FAIL", "DATA_MISSING", "NOT_RUN"]),
])
def test_every_outcome_maps_to_the_right_bars(ticker, verdict, gate_statuses):
    c = cards_by_ticker()[ticker]
    assert c["verdict"] == verdict and statuses(c) == gate_statuses


def test_gate_summaries_say_why():
    c = cards_by_ticker()
    assert "bot_blocked (HTTP 429)" in c["COCO"]["gates"][0]["summary"]
    assert "run cap of 3 reached" in c["FNKO"]["gates"][1]["summary"]
    assert "×1.2 in GB" in c["CARD.L"]["gates"][1]["summary"]
    assert "TOO_LARGE" in c["LULU"]["gates"][3]["summary"]
    assert "+22.0%" in c["CROX"]["gates"][3]["summary"]


def test_nan_from_yfinance_becomes_null():
    c = cards_by_ticker()["ODD"]
    assert c["price"] is None
    json.dumps(c, allow_nan=False)


# ================================================================ validator catches bad payloads
def test_validator_flags_missing_tickers_bad_status_duplicates_and_thin_watch_cards(data_dir):
    write_run(data_dir, com_result())
    data = site.payload()
    cards = data["commerce"]["cards"]
    cards[1]["gates"][0]["status"] = "GREEN"
    cards.append(dict(cards[2]))
    watch = next(c for c in cards if c["verdict"] == "WATCH")
    watch["revenue"] = None
    data["broken"] = float("nan")
    errs = dashboard.validate(data, set(TICKERS) | {"NEW.L"})
    joined = "\n".join(errs)
    for needle in ("not valid JSON", "unknown status 'GREEN'", "duplicate card", "without a revenue source tag",
                   "missing ['NEW.L']"):
        assert needle in joined


def test_no_commerce_run_yet_is_valid_but_flagged_when_tickers_expected(data_dir):
    data = site.payload()
    assert data["commerce"] is None and dashboard.validate(data) == []
    assert dashboard.validate(data, set(TICKERS)) == ["no commerce block, but tickers were expected"]


# ================================================================ build / check / dry run
def test_build_writes_strict_json_atomically_and_history_counts_commerce(data_dir):
    write_run(data_dir, com_result())
    path = site.build()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["commerce"]["date"] == "2026-12-06" and len(data["commerce"]["cards"]) == N
    h = data["history"][0]
    assert (h["commerce_found"], h["commerce_watch"], h["commerce_retry"], h["commerce_alerts"]) == (6, 3, 1, 2)  # ELF, W7L.L, NICL.L, CROX, LULU, ODD
    assert data["commerce"]["watch_active"][0]["ticker"] == "ELF" and data["commerce"]["watch_active"][0]["expires"] == "2026-12-20"
    assert data["rules"]["commerce"]["sizing"]["target_position_gbp"] == 1000
    assert not list(data_dir.glob("*.tmp")) and not list(data_dir.glob("tmp*"))


def test_site_check_validates_without_writing(data_dir, capsys):
    write_run(data_dir, com_result())
    assert cli.main(["site", "--check"]) == 0
    out = capsys.readouterr().out
    assert f"{N} commerce cards" in out and "0 problem(s)" in out
    assert not (data_dir / "site.json").exists()


def test_site_check_fails_when_a_universe_ticker_has_no_card(data_dir, capsys):
    write_run(data_dir, com_result([r for r in records() if r["ticker"] != "WINE.L"]))
    assert cli.main(["site", "--check"]) == 1
    assert "missing ['WINE.L']" in capsys.readouterr().out


def test_dry_run_payload_uses_the_in_memory_result_and_writes_nothing(data_dir):
    data, problems = site.check(commerce_run=com_result())
    assert problems == [] and data["commerce"]["dry_run"] is True and len(data["commerce"]["cards"]) == N
    assert not (data_dir / "site.json").exists()


def test_newest_run_with_a_commerce_ladder_is_shown(data_dir):
    write_run(data_dir, com_result(), day="2026-12-05")
    (data_dir / "runs" / "2026-12-06.json").write_text(json.dumps({"timestamp": "2026-12-06T11:00:00+00:00",
                                                                   "mode": "markers", "hits": []}), encoding="utf-8")
    assert site.payload()["commerce"]["date"] == "2026-12-05"


# ================================================================ workflow regenerates the payload
def test_daily_workflow_rebuilds_and_checks_the_dashboard_at_11_utc():
    wf = yaml.safe_load((ROOT / ".github/workflows/daily-scan.yml").read_text(encoding="utf-8"))
    on = wf.get("on") or wf.get(True)  # PyYAML reads the `on:` key as True
    assert list(on) == ["workflow_dispatch"]                 # started by clock.yml, see below
    assert ("11:00", "daily-scan.yml") in {(at, wf_) for at, _, wf_, _ in _clock()["ROUTES"]}
    assert wf["permissions"]["contents"] == "write"
    steps = wf["jobs"]["scan"]["steps"]
    runs = [s.get("run", "") for s in steps]
    i_scan = next(i for i, r in enumerate(runs) if 'python -m scanner "$@"' in r)
    i_build = next(i for i, r in enumerate(runs) if r.strip() == "python -m scanner site")
    i_check = next(i for i, r in enumerate(runs) if r.strip() == "python -m scanner site --check")
    i_commit = next(i for i, s in enumerate(steps) if s.get("uses") == "./.github/actions/commit-data")
    assert i_scan < i_build < i_check < i_commit
    assert steps[i_build]["if"].startswith("always()") and "dry_run" in steps[i_build]["if"]
    assert steps[i_check]["if"] == "always()" and steps[i_commit]["if"] == "always()"
    assert "[skip ci]" in steps[i_commit]["with"]["message"]


def test_payload_source_status_is_the_commerce_sources_not_marker_sources(data_dir):
    write_run(data_dir, com_result())
    data = site.payload()
    names = [s["source"] for s in data["commerce"]["source_status"]]
    assert names == ["Shopify DTC", "Google Autocomplete", "Google News RSS", "Bluesky / Reddit / YouTube",
                     "SerpApi Google Trends", "yfinance Earnings"]
    assert not {"arctic_shift", "google_news", "serpapi_reddit"} & set(names)
    data["commerce"]["source_status"] = data["commerce"]["source_status"][:2]
    assert "source_status must list the 6 commerce sources in order" in dashboard.validate(data)


def test_page_shows_commerce_source_table_and_only_a_line_for_marker_sources():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "C.source_status" in html and "Live commerce sources on this run" in html
    assert "Marker pass sources:" in html


def test_no_workflow_runs_a_separate_legacy_marker_scan():
    """daily-scan.yml runs the one combined scan command once; the other routed workflows are the
    standalone catalyst scanners and the intraday catalyst watcher (all started by clock.yml)."""
    routed = sorted({wf for _, _, wf, _ in _clock()["ROUTES"]})
    assert routed == ["alpha.yml", "catalyst-scan.yml", "daily-scan.yml", "fast-catalyst-watch.yml", "index-inclusion-watch.yml",
                      "options-watch.yml", "rns-fast-watch.yml", "scorecard.yml", "uk-rns-watch.yml", "widenet.yml"]
    times = lambda name: [at for at, _, wf, _ in _clock()["ROUTES"] if wf == name]
    assert times("uk-rns-watch.yml") == ["16:45"]   # batch safety net after the live window
    assert times("rns-fast-watch.yml") == ["07:00", "11:45"]   # 3-minute warm loop, 07:00-16:35 UTC
    assert times("widenet.yml") == [f"{h:02d}:15" for h in range(0, 24, 2)]   # every 2 h at :15
    assert times("scorecard.yml") == ["22:45"]
    sc = yaml.safe_load((ROOT / ".github/workflows/scorecard.yml").read_text(encoding="utf-8"))
    assert sc["concurrency"] == {"group": "scanner-scorecard", "cancel-in-progress": False}
    steps = sc["jobs"]["scorecard"]["steps"]
    assert [s["run"].split("\n")[0] for s in steps if "python -m scanner" in s.get("run", "")] == \
        ["set -- scorecard", "set -- watch-alpha --mark-only", "set -- size-positions", "set -- watchdog"]   # then alpha marks, sizes, watchdog
    assert steps[-1]["uses"] == "./.github/actions/commit-data" and steps[-1]["if"] == "inputs.dry_run != true"
    for f, cmd in (("options-watch.yml", "watch-options"), ("uk-rns-watch.yml", "watch-rns")):
        w = yaml.safe_load((ROOT / ".github/workflows" / f).read_text(encoding="utf-8"))
        rs = [s.get("run", "") for j in w["jobs"].values() for s in j["steps"] if "python -m scanner" in s.get("run", "")]
        assert [r.split("\n")[0] for r in rs] == [f"set -- {cmd}", "set -- confluence"]   # own command, then confluence
    fast = yaml.safe_load((ROOT / ".github/workflows/fast-catalyst-watch.yml").read_text(encoding="utf-8"))
    fast_runs = [s.get("run", "") for j in fast["jobs"].values() for s in j["steps"]]
    assert not any("set -- scan" in r or "scanner scan" in r for r in fast_runs)
    cat = [s.get("run", "") for s in yaml.safe_load((ROOT / ".github/workflows/catalyst-scan.yml")
                                                    .read_text(encoding="utf-8"))["jobs"]["catalysts"]["steps"]]
    cat_runs = [r for r in cat if "python -m scanner" in r and "set -- confluence" not in r]
    assert len(cat_runs) == 2 and "set -- catalysts" in cat_runs[0] and "set -- scan" not in cat_runs[0]
    assert cat_runs[1].startswith("set -- watch-revisions")   # analyst revision breadth, a digest-only voter
    assert sum("set -- confluence" in r for r in cat) == 1    # read-only cross-compare after the scan
    runs = [s.get("run", "") for s in
            yaml.safe_load((ROOT / ".github/workflows/daily-scan.yml").read_text(encoding="utf-8"))["jobs"]["scan"]["steps"]]
    scans = [r for r in runs if "python -m scanner" in r and "scanner site" not in r and "set -- confluence" not in r]
    assert len(scans) == 1 and "set -- scan" in scans[0]
    assert sum("set -- confluence" in r for r in runs) == 1   # read-only cross-compare after the scan


def test_free_source_watch_card_shows_sources_and_trends_as_enrichment(data_dir):
    write_run(data_dir, com_result())
    c = next(c for c in site.payload()["commerce"]["cards"] if c["ticker"] == "NICL.L")
    assert c["verdict"] == "WATCH" and c["free_sources"] == ["news", "social"]
    gb = c["gates"][1]
    assert gb["status"] == "PASS" and "2/3 free sources agree" in gb["summary"]
    assert "Trends enrichment SKIPPED" in gb["summary"]
    assert c["trends"]["status"] == "SKIPPED"


def test_twice_daily_run_files_sort_newest_first_and_history_keeps_the_date(data_dir):
    """Run files are YYYY-MM-DDTHHMM.json (11:00 and 18:00 UTC); legacy YYYY-MM-DD.json still read."""
    write_run(data_dir, com_result(), day="2026-12-05")
    write_run(data_dir, com_result(), day="2026-12-06T1100")
    write_run(data_dir, com_result(), day="2026-12-06T1800")
    data = site.payload()
    assert [h["run"] for h in data["history"]] == ["2026-12-06T1800", "2026-12-06T1100", "2026-12-05"]
    assert [h["date"] for h in data["history"]] == ["2026-12-06", "2026-12-06", "2026-12-05"]
    assert data["commerce"]["date"] == "2026-12-06"


def test_write_markers_names_run_files_by_time_so_two_runs_a_day_both_survive(monkeypatch, data_dir):
    tmp_path = data_dir  # write_markers also rebuilds site.json: data_dir keeps that out of the repo
    from datetime import datetime, timezone
    from scanner import report
    monkeypatch.setattr(report, "DATA_DIR", tmp_path)
    for hh in (11, 18):
        monkeypatch.setattr(report, "_now", lambda hh=hh: datetime(2026, 12, 6, hh, 0, tzinfo=timezone.utc))
        report.write_markers({"hits": [], "docs_with_markers": 0, "source_status": {}, "dropped_low": [],
                              "unmatched_top": [], "repeated_phrases": []}, [], [], [], {"runtime_sec": 1}, commerce=None)
    assert sorted(p.name for p in (tmp_path / "runs").glob("*.json")) == ["2026-12-06T1100.json", "2026-12-06T1800.json"]


def test_workflow_runs_twice_daily():
    daily = [(at, days) for at, days, wf, _ in _clock()["ROUTES"] if wf == "daily-scan.yml"]
    assert daily == [("11:00", tuple(range(7))), ("18:00", tuple(range(7)))]


# ---------------------------------------------------------------- clock.yml master router

CLOCK = ROOT / ".github" / "workflows" / "clock.yml"
WF_DIR = ROOT / ".github" / "workflows"


def _clock_wf() -> dict:
    return yaml.safe_load(CLOCK.read_text(encoding="utf-8"))


def _clock_script() -> str:
    step = _clock_wf()["jobs"]["route"]["steps"][0]
    lines = step["run"].splitlines()
    assert lines[0] == "python3 - <<'EOF'" and lines[-1] == "EOF"
    return "\n".join(lines[1:-1])


def _clock() -> dict:
    ns = {"__name__": "clock_under_test"}  # the script's main() only runs as __main__
    exec(compile(_clock_script(), str(CLOCK), "exec"), ns)
    return ns


# The spec, written out independently of the script: (slot, days, workflow, inputs)
WD, ALL = set(range(5)), set(range(7))
LIVE = {"dry_run": "false"}
CLOCK_SPEC = [
    ("06:00", WD, "fast-catalyst-watch.yml", {"mode": "prepare-reporters", **LIVE}),
    ("07:00", WD, "rns-fast-watch.yml", {"duration_minutes": "285", "until_utc": "11:45", "max_iterations": "0", **LIVE}),
    ("11:45", WD, "rns-fast-watch.yml", {"duration_minutes": "290", "until_utc": "16:35", "max_iterations": "0", **LIVE}),
    ("16:45", WD, "uk-rns-watch.yml", LIVE),
    ("11:00", ALL, "daily-scan.yml", LIVE),
    ("18:00", ALL, "daily-scan.yml", LIVE),
    ("11:30", WD, "fast-catalyst-watch.yml",
     {"mode": "watch-earnings", "duration_minutes": "120", "until_utc": "13:30", "max_iterations": "0", **LIVE}),
    ("21:00", WD, "fast-catalyst-watch.yml",
     {"mode": "watch-earnings", "duration_minutes": "75", "until_utc": "22:15", "max_iterations": "0", **LIVE}),
    ("14:00", WD, "fast-catalyst-watch.yml",
     {"mode": "watch-insiders", "duration_minutes": "255", "until_utc": "18:15", "max_iterations": "0", **LIVE}),
    ("18:15", WD, "fast-catalyst-watch.yml",
     {"mode": "watch-insiders", "duration_minutes": "255", "until_utc": "22:30", "max_iterations": "0", **LIVE}),
    ("19:45", WD, "options-watch.yml", LIVE),
    ("21:30", WD, "catalyst-scan.yml", LIVE),
    ("22:45", WD, "scorecard.yml", LIVE),
    ("18:00", {6}, "alpha.yml", LIVE),                                     # alpha engine + dual momentum, Sunday only
] + [(f"{h:02d}:15", ALL, "widenet.yml", LIVE) for h in range(0, 24, 2)] + [  # Wide-Net, every 2 h, every day
    (f"{h}:00", WD, "index-inclusion-watch.yml", {"duration_minutes": "58", "until_utc": f"{h + 1}:00", "max_iterations": "0", **LIVE})
    for h in (16, 17, 18, 19, 20, 21, 22)]                                # index additions, 16:00-23:00 UTC in hourly runs


def test_clock_is_dispatch_only_with_actions_write_and_one_lane():
    wf = _clock_wf()
    on = wf.get("on", wf.get(True))  # PyYAML reads a bare `on:` key as True
    assert list(on) == ["workflow_dispatch"]
    assert wf["permissions"] == {"actions": "write"}
    assert wf["concurrency"] == {"group": "clock", "cancel-in-progress": False}
    step = wf["jobs"]["route"]["steps"]
    assert len(step) == 1 and "uses" not in step[0]  # no checkout, no setup-python, no pip
    assert step[0]["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_clock_routes_every_slot_of_the_week_exactly_as_specified():
    from datetime import datetime, timedelta, timezone
    due = _clock()["due"]
    monday = datetime(2026, 12, 7, tzinfo=timezone.utc)
    routed = 0
    for i in range(7 * 96):  # every 15-minute slot of a week
        start = monday + timedelta(minutes=15 * i)
        want = sorted((wf, sorted(inp.items())) for at, days, wf, inp in CLOCK_SPEC
                      if at == start.strftime("%H:%M") and start.weekday() in days)
        for offset in (0, 7, 14 * 60 + 59):  # anywhere inside the slot maps to the same slot
            s, got = due(start + timedelta(seconds=offset))
            assert s == start
            assert sorted((wf, sorted(inp.items())) for wf, inp in got) == want, start
        assert len({wf for wf, _ in want}) == len(want), start  # one dispatch per workflow per slot
        routed += len(want)
    assert routed == 11 * 5 + 7 * 5 + 2 * 7 + 12 * 7 + 1  # seven index-inclusion hours, eleven other weekday routes, two daily ones, twelve Wide-Net slots a day, QVM


def test_clock_inputs_are_ones_each_target_workflow_accepts():
    _, routes = None, _clock()["ROUTES"]
    for at, days, wf, inputs in routes:
        target = yaml.safe_load((WF_DIR / wf).read_text(encoding="utf-8"))
        declared = (target.get("on", target.get(True)) or {})["workflow_dispatch"]["inputs"]
        for k, v in inputs.items():
            assert k in declared, (wf, k)
            spec = declared[k]
            if spec.get("type") == "choice":
                assert v in spec["options"], (wf, k, v)
            if spec.get("type") == "boolean":
                assert v in ("true", "false"), (wf, k, v)
        assert inputs["dry_run"] == "false", wf  # every routed run is live


def _run_clock(monkeypatch, at, dispatched_already=(), dry=False, fail=()):
    ns = _clock()
    calls = []

    def fake_gh(*args):
        calls.append(args)
        if args[0] == "api":
            wf = args[3].split("/")[-2]
            assert "event=workflow_dispatch" in args and any(a.startswith("created=>=") for a in args)
            return 0, "1" if wf in dispatched_already else "0", ""
        return (1, "", "boom") if args[2] in fail else (0, "", "")

    ns["gh"] = fake_gh
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("AT", at)
    monkeypatch.setenv("DRY", "true" if dry else "false")
    code = ns["main"]()
    return code, [c for c in calls if c[0] == "workflow"], [c for c in calls if c[0] == "api"]


def test_clock_dispatches_what_is_due_and_skips_a_slot_already_dispatched(monkeypatch, capsys):
    code, runs, checks = _run_clock(monkeypatch, "2026-12-07T18:09")  # Monday 18:00 slot
    assert code == 0 and [r[2] for r in runs] == ["daily-scan.yml", "index-inclusion-watch.yml"]
    assert runs[0] == ("workflow", "run", "daily-scan.yml", "-R", "owner/repo", "--ref", "main", "-f", "dry_run=false")
    assert "created=>=2026-12-07T18:00:00Z" in checks[0]
    code, runs, _ = _run_clock(monkeypatch, "2026-12-07T18:14", dispatched_already={"daily-scan.yml", "index-inclusion-watch.yml"})
    assert code == 0 and runs == []  # a second ping in the same slot starts nothing
    assert "already dispatched in this slot" in capsys.readouterr().out


def test_clock_passes_watch_windows_and_does_nothing_off_slot_or_dry(monkeypatch):
    _, runs, _ = _run_clock(monkeypatch, "2026-12-08T14:00")  # Tuesday insider loop, part 1
    assert runs == [("workflow", "run", "fast-catalyst-watch.yml", "-R", "owner/repo", "--ref", "main",
                     "-f", "mode=watch-insiders", "-f", "max_iterations=0", "-f", "dry_run=false",
                     "-f", "duration_minutes=255", "-f", "until_utc=18:15")]
    assert [r[2] for r in _run_clock(monkeypatch, "2026-12-08T14:15")[1]] == ["widenet.yml"]  # only Wide-Net
    assert _run_clock(monkeypatch, "2026-12-08T14:30")[1] == []        # nothing due at 14:30
    assert _run_clock(monkeypatch, "2026-12-12T21:30")[1] == []        # Saturday: weekday-only route
    assert _run_clock(monkeypatch, "2026-12-12T11:00")[1] != []        # but the daily scan runs
    code, runs, checks = _run_clock(monkeypatch, "2026-12-07T06:00", dry=True)
    assert code == 0 and runs == [] and len(checks) == 1


def test_clock_exits_nonzero_when_a_dispatch_fails(monkeypatch):
    code, runs, _ = _run_clock(monkeypatch, "2026-12-07T22:45", fail={"scorecard.yml"})
    assert code == 1 and len(runs) == 1


def test_clock_is_the_sole_dispatcher():
    """No workflow has a `schedule:` trigger, so a delayed GitHub cron can never double-fire a slot:
    every scanner is started by clock.yml, and nothing else in the repo starts a workflow."""
    names = sorted(f.name for f in WF_DIR.glob("*.yml"))
    routed = {wf for _, _, wf, _ in _clock()["ROUTES"]}
    for name in names:
        text = (WF_DIR / name).read_text(encoding="utf-8")
        wf = yaml.safe_load(text)
        on = wf.get("on", wf.get(True))
        triggers = set(on) if isinstance(on, dict) else {on} if isinstance(on, str) else set(on)
        assert "schedule" not in triggers, name
        assert "cron:" not in text, name
        if name in routed:
            assert triggers == {"workflow_dispatch"}, name    # dispatch only: clock.yml or a person
        if name != "clock.yml":
            assert "gh workflow run" not in text and "/dispatches" not in text, name
    assert routed == {"daily-scan.yml", "uk-rns-watch.yml", "options-watch.yml", "catalyst-scan.yml",
                      "fast-catalyst-watch.yml", "scorecard.yml", "widenet.yml", "rns-fast-watch.yml", "alpha.yml",
                      "index-inclusion-watch.yml"}


def test_fast_watch_jobs_follow_the_mode_and_window_the_clock_passes():
    fast = yaml.safe_load((WF_DIR / "fast-catalyst-watch.yml").read_text(encoding="utf-8"))
    text = (WF_DIR / "fast-catalyst-watch.yml").read_text(encoding="utf-8")
    assert "github.event.schedule" not in text and "event_name" not in text
    assert {j: v["if"] for j, v in fast["jobs"].items()} == {
        "prepare-reporters": "inputs.mode == 'prepare-reporters'", "watch-earnings": "inputs.mode == 'watch-earnings'",
        "watch-insiders": "inputs.mode == 'watch-insiders'"}
    for job in ("watch-earnings", "watch-insiders"):
        env = fast["jobs"][job]["env"]
        assert env == {"DURATION": "${{ inputs.duration_minutes }}", "UNTIL": "${{ inputs.until_utc || '23:59' }}"}
        loop = next(s["run"] for s in fast["jobs"][job]["steps"] if s.get("name", "").startswith("Warm loop"))
        assert '--duration-minutes "$DURATION"' in loop and '--until-utc "$UNTIL"' in loop
        assert '[ "$ITER" != "0" ]' in loop                   # 0 = stay warm, no --max-iterations
    assert fast["env"]["ITER"] == "${{ inputs.max_iterations }}"
    assert fast[True]["workflow_dispatch"]["inputs"]["until_utc"]["default"] == "23:59"
