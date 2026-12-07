"""Offline tests for the commerce-first ladder: config validation, Shopify Layer A -> B fallback,
stockout vs clearance, WATCH pruning, SerpApi geo + YYYY-MM budget, SEC revenue, earnings
normalisation, currency-aware sizing, atomic persistence + dedupe, fatal vs partial failure."""
import argparse
import csv
import json
import os
import time
from pathlib import Path
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from scanner import __main__ as cli, http, ledger, state
from scanner.config import settings
from scanner.commerce import config_check, earnings, lag, run, search, sec_revenue, shopify, sizing, social
from scanner.sources import serpapi

TODAY = date(2026, 12, 6)
NOW = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)


def co(ticker="ZVIA", channel="SHOPIFY", **kw):
    base = {"ticker": ticker, "name": f"{ticker} Inc", "relationship": "owner", "currency": "USD",
            "geo": "GB" if ticker.endswith(".L") else "US",
            "channel": channel, "brands": [f"{ticker.split('.')[0].title()}brand"]}
    if ticker.endswith(".L"):
        base.update(trailing_revenue=2e8, trailing_revenue_currency="GBP", trailing_revenue_as_of="2026-06-30")
    if channel == "SHOPIFY":
        base["shop_domain"] = "shop.example.com"
    return {**base, **kw}


# ================================================================ 1. startup config validation
def test_valid_config_has_no_errors():
    assert config_check.validate([co(), co("GRG.L", "WHOLESALE_ONLY", currency="GBp")]) == []


@pytest.mark.parametrize("bad,needle", [
    ({"currency": None}, "missing required field `currency`"),
    ({"channel": None}, "missing required field `channel`"),
    ({"channel": "AMAZON"}, "invalid channel mode 'AMAZON'"),
    ({"currency": "US$"}, "invalid currency code 'US$'"),
    ({"shop_domain": None}, "channel SHOPIFY needs `shop_domain`"),
    ({"shop_domain": "https://x.com/"}, "bare host name"),
    ({"hero_handles": ["Bad Handle!"]}, "not a Shopify product handle"),
    ({"trailing_revenue": 5e7}, "needs `trailing_revenue_currency`"),
    ({"geo": None}, "missing required field `geo`"),
])
def test_config_errors_are_specific(bad, needle):
    errs = config_check.validate([{**co(), **bad}])
    assert any(needle in e for e in errs), errs


def test_london_listing_must_quote_in_sterling_and_duplicates_rejected():
    errs = config_check.validate([co("GRG.L", "WHOLESALE_ONLY", currency="USD"), co(), co()])
    assert any("London listing must quote in GBP, GBp or GBX" in e for e in errs)
    assert any("duplicate ticker ZVIA" in e for e in errs)


@pytest.mark.parametrize("drop", ["trailing_revenue", "trailing_revenue_as_of"])
def test_london_listing_needs_gbp_trailing_revenue(drop):
    bad = co("GRG.L", "WHOLESALE_ONLY", currency="GBp")
    bad.pop(drop)
    errs = config_check.validate([bad])
    assert any("London listing needs trailing_revenue in GBP" in e for e in errs), errs
    usd = co("GRG.L", "WHOLESALE_ONLY", currency="GBp", trailing_revenue_currency="USD")
    assert any("London listing needs trailing_revenue in GBP" in e for e in config_check.validate([usd]))


def test_check_raises_with_every_problem_listed():
    with pytest.raises(config_check.ConfigError) as ei:
        config_check.check([{"ticker": "x"}])
    assert len(ei.value.errors) >= 4 and "config/universe.yaml is invalid" in str(ei.value)


def test_repo_universe_is_valid():
    from scanner.config import universe
    assert config_check.validate(universe()) == []


def test_scan_fails_fast_before_any_network_call(monkeypatch):
    calls = []
    monkeypatch.setattr("scanner.config.universe", lambda: [{"ticker": "BAD"}])
    monkeypatch.setattr("scanner.http.get", lambda *a, **k: calls.append(a) or pytest.fail("network used"))
    monkeypatch.setattr("scanner.monitor.run_monitor", lambda **k: calls.append("monitor") or ([], []))
    sent = []
    rc = cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a))
    # no scan network call, no monitor; exactly one failure ping (its own send, mocked here)
    assert rc == 2 and calls == [] and len(sent) == 1


# ================================================================ 2. Layer A -> B fallback
class FakeResp:
    def __init__(self, status=200, body="", ctype="application/json"):
        self.status_code, self.text, self.headers = status, body, {"Content-Type": ctype}

    def json(self):
        return json.loads(self.text)


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, **kw):
        self.calls.append((url, params))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


@pytest.mark.parametrize("status,body,ctype,reason", [
    (403, "Forbidden", "text/html", "bot_blocked"),
    (429, '{"errors":"Too Many Requests"}', "application/json", "bot_blocked"),
    (200, "<html>Attention Required! | Cloudflare</html>", "text/html", "bot_blocked"),
    (200, "<!doctype html><html>shop</html>", "text/html", "non_json"),
    (404, "not found", "text/html", "http_404"),
])
def test_classify_unusable_answers(status, body, ctype, reason):
    data, why = shopify.classify(status, ctype, body)
    assert data is None and why.startswith(reason)


def test_classify_accepts_json():
    assert shopify.classify(200, "application/json", '{"products": []}') == ({"products": []}, None)


@pytest.mark.parametrize("resp,reason", [
    (FakeResp(403, "Access denied", "text/html"), "bot_blocked"),
    (FakeResp(200, "<html>store</html>", "text/html"), "non_json"),
    (FakeResp(200, '{"shop": "not shopify"}'), "not_shopify"),
    (FakeResp(500, "oops", "text/html"), "http_500"),
])
def test_blocked_or_non_shopify_domain_routes_ticker_to_layer_b(monkeypatch, resp, reason):
    monkeypatch.setattr(shopify.http, "session", lambda: FakeSession([resp]))
    a = shopify.layer_a(co(), {}, TODAY, {"max_pages": 10}, sleep=lambda s: None)
    assert a["status"] == shopify.INVENTORY_UNAVAILABLE and a["reason"].startswith(reason)

    b_calls = []
    deps = run.Deps(layer_a=lambda c, p, t, cfg: shopify.layer_a(c, p, t, cfg, sleep=lambda s: None),
                    prescreen=lambda c, cfg: b_calls.append(c["ticker"]) or {"status": "WEAK", "prescreen": {"status": "WEAK"},
                                                                          "term": "Zviabrand", "geo": "US",
                                                                          "reason": "autocomplete weak"},
                    news_demand=lambda c, term, geo, cfg: dict(NEWS_WEAK), layer_c=UNC)
    rec = run.discover(co(), {}, TODAY, run._cfg(), deps)
    assert b_calls == ["ZVIA"]  # never dropped: Layer B ran
    assert rec["layer_a"]["status"] == shopify.INVENTORY_UNAVAILABLE
    assert rec["outcome"].startswith("INVENTORY_UNAVAILABLE -> SEARCH WEAK")


def test_catalog_paging_is_hard_capped_at_10_pages(monkeypatch):
    page = {"products": [{"handle": f"p{i}", "variants": [{"id": i, "available": True, "price": "1.00"}]}
                         for i in range(250)]}
    sess = FakeSession([FakeResp(200, json.dumps(page))])
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    got = shopify.fetch("shop.example.com", max_pages=50, sleep=lambda s: None)
    assert len(sess.calls) == 10 and len(got) == 2500
    assert sess.calls[0][1] == {"limit": 250, "page": 1} and sess.calls[0][0].endswith("/products.json")


def test_hero_handles_use_product_js_with_cent_prices(monkeypatch):
    js = {"handle": "hero", "title": "Hero", "variants": [{"id": 9, "title": "Red", "available": False,
                                                          "price": 2499, "compare_at_price": None}]}
    sess = FakeSession([FakeResp(200, json.dumps(js), "application/javascript")])
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    got = shopify.fetch("shop.example.com", hero_handles=["hero"], sleep=lambda s: None)
    assert sess.calls[0][0] == "https://shop.example.com/products/hero.js"
    assert got[0]["variants"][0]["price"] == 24.99


def test_transient_429_is_retried_with_backoff(monkeypatch):
    ok = FakeResp(200, '{"products": []}')
    sess = FakeSession([FakeResp(429, "slow down", "text/plain"), ok])
    slept = []
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    assert shopify._get("https://s/products.json", sleep=slept.append) == {"products": []}
    assert slept == [2] and len(sess.calls) == 2


# ================================================================ hero-variant stockout vs clearance
def prod(handle, variants, updated="2026-12-04T10:00:00Z"):
    return {"handle": handle, "title": handle.title(), "updated_at": updated,
            "variants": [{"id": str(i), "title": t, "available": a, "price": p, "compare_at": c, "updated_at": updated}
                         for i, (t, a, p, c) in enumerate(variants)]}


def two_runs(products_run1, products_run2, hero=None):
    e1, s1 = shopify.detect(products_run1, {}, TODAY - timedelta(days=1), hero)
    e2, s2 = shopify.detect(products_run2, s1, TODAY, hero)
    return e1, e2, s2


def test_hero_variant_stockout_fires_after_two_runs_at_firm_price():
    p = prod("hero", [("Red", False, 20.0, None), ("Blue", True, 20.0, None)])
    e1, e2, _ = two_runs([p], [p], hero=["hero"])
    assert e1 == [] and [(e["kind"], e["variant"], e["runs"]) for e in e2] == [(shopify.HERO, "Red", 2)]


def test_clearance_markdown_is_not_a_stockout():
    p = prod("hero", [("Red", False, 15.0, 20.0), ("Blue", True, 15.0, 20.0)])  # compare_at > price
    _, e2, st = two_runs([p], [p], hero=["hero"])
    assert e2 == [] and st["variants"] == {}


def test_price_cut_during_stockout_resets_the_signal():
    a = prod("hero", [("Red", False, 20.0, None), ("Blue", True, 20.0, None)])
    b = prod("hero", [("Red", False, 16.0, None), ("Blue", True, 16.0, None)])
    _, e2, _ = two_runs([a], [b], hero=["hero"])
    assert e2 == []


def test_full_product_stockout_needs_recent_change_and_two_runs():
    fresh = prod("drink", [("12pk", False, 30.0, None), ("24pk", False, 55.0, None)])
    dead = prod("old", [("1", False, 30.0, None)], updated="2024-01-01T00:00:00Z")
    _, e2, st = two_runs([fresh, dead], [fresh, dead])
    assert [(e["kind"], e["handle"]) for e in e2] == [(shopify.FULL, "drink")]
    assert "old" not in st["products"]  # long-dead listing never tracked: state stays bounded


def test_non_hero_single_variant_out_is_ignored_and_restock_clears_state():
    p = prod("tee", [("S", False, 20.0, None), ("M", True, 20.0, None)])
    _, e2, st = two_runs([p], [p])
    assert e2 == [] and st == {"products": {}, "variants": {}}
    out = prod("drink", [("12pk", False, 30.0, None)])
    back = prod("drink", [("12pk", True, 30.0, None)])
    _, e2, st = two_runs([out], [back])
    assert e2 == [] and st["products"] == {}


# ================================================================ stale WATCH pruning
def test_stale_watch_entries_are_pruned_after_14_days():
    st = {"watch": {"OLD": {"first_seen": "2026-11-20", "alerted_at": "2026-11-20"},
                    "EDGE": {"first_seen": "2026-11-22", "alerted_at": "2026-11-22"},
                    "NEW": {"first_seen": "2026-12-05", "alerted_at": "2026-12-05"},
                    "BROKEN": {"first_seen": None}}}
    assert sorted(state.prune_watch(st, TODAY, 14)) == ["BROKEN", "OLD"]
    assert sorted(st["watch"]) == ["EDGE", "NEW"]


def test_pruned_signal_can_alert_again():
    st = {"watch": {"ZVIA": {"first_seen": "2026-11-01", "alerted_at": "2026-11-01"}}}
    assert state.is_active_watch(st, "ZVIA")
    state.prune_watch(st, TODAY, 14)
    assert not state.is_active_watch(st, "ZVIA")


# ================================================================ SerpApi geo + YYYY-MM budget
@pytest.mark.parametrize("ticker,geo", [("GRG.L", "GB"), ("bowl.l", "GB"), ("ZVIA", "US"), ("ELF", "US")])
def test_trends_geo_by_listing(ticker, geo):
    p = search.trends_params("Brand", ticker)
    assert p == {"engine": "google_trends", "q": "Brand", "date": "now 7-d", "geo": geo, "data_type": "TIMESERIES"}


def _timeline(base, recent, n=168):
    return [{"values": [{"extracted_value": recent if i >= n - 24 else base}]} for i in range(n)]


class TrendsHTTP:
    """Fake http.get: autocomplete suggests a restock for every brand; trends show a surge."""
    def __init__(self):
        self.serp = []

    def __call__(self, url, params=None, **kw):
        if "complete/search" in url:
            q = params["q"].strip()
            return FakeResp(200, json.dumps([q, [f"{q.lower()} restock", f"{q.lower()} near me"]]))
        self.serp.append(dict(params))
        return FakeResp(200, json.dumps({"interest_over_time": {"timeline_data": _timeline(20, 80)}}))


@pytest.fixture
def budget(monkeypatch, tmp_path):
    path = tmp_path / "state.json"
    monkeypatch.setattr(serpapi, "STATE_PATH", path)
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    fake = TrendsHTTP()
    monkeypatch.setattr(serpapi.http, "get", fake)
    monkeypatch.setattr(serpapi, "cap_for", lambda now=None, cfg=None: (3, "test run"))  # clock-independent
    # the persisted per-day / per-slot caps have their own tests below; here only the run cap binds
    monkeypatch.setattr(serpapi, "slot_of", lambda now=None, cfg=None: ("2026-12-07", "*", 99))
    monkeypatch.setattr(serpapi, "day_cap", lambda cfg=None: 99)
    serpapi.reset_run()
    yield path, fake
    serpapi.reset_run()


@pytest.mark.parametrize("hour, slot, cap", [(6, "11", 1), (11, "11", 1), (17, "11", 1), (18, "18", 2), (23, "18", 2)])
def test_serpapi_slot_follows_the_run_caps_table(hour, slot, cap):
    cfg = {"run_caps_utc": {11: 1, 18: 2}}
    assert serpapi.slot_of(datetime(2026, 12, 7, hour, 5, tzinfo=timezone.utc), cfg) == ("2026-12-07", slot, cap)
    assert serpapi.day_cap(cfg) == 3 and serpapi.day_cap({**cfg, "max_calls_per_day": 2}) == 2


def test_serpapi_daily_and_slot_caps_hold_across_processes(monkeypatch, tmp_path):
    """3 credits a UTC day whatever runs: a second process in a spent slot (manual lookup, backtest,
    re-dispatched scan) gets nothing, and the 18:00 slot cannot exceed its own 2."""
    path = tmp_path / "state.json"
    monkeypatch.setattr(serpapi, "STATE_PATH", path)
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    monkeypatch.setattr(serpapi, "_cfg", lambda: {"run_caps_utc": {11: 1, 18: 2}, "max_calls_per_month": 100})
    calls = []
    monkeypatch.setattr(serpapi.http, "get", lambda url, params=None, timeout=None: calls.append(1) or
                        type("R", (), {"json": lambda self: {"ok": True}})())

    def process(hour, tries):
        serpapi.reset_run(datetime(2026, 12, 7, hour, 2, tzinfo=timezone.utc))
        serpapi.set_priority(True)
        return sum(serpapi.search({"q": "x"}, "t") is not None for _ in range(tries))
    try:
        assert process(11, 5) == 1                 # 11:00 scan: 1
        assert process(11, 5) == 0                 # manual lookup in the same slot: nothing left
        assert process(18, 5) == 2                 # 18:00 scan: 2
        assert process(20, 5) == 0                 # backtest at 20:00 (18:00 slot): nothing left
        assert "slot's cap of 2" in serpapi.why_not()
        assert process(1, 5) == 0                  # before 11:00 on the same day: the 11 slot is spent too
        assert len(calls) == 3
        u = json.loads(path.read_text())["serpapi"]
        assert u["calls"] == 3 and u["days"] == {"2026-12-07": {"11": 1, "18": 2}}
        serpapi.reset_run(datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc))
        serpapi.set_priority(True)
        assert serpapi.search({"q": "x"}, "t") is not None     # a new UTC day has its own 3
    finally:
        serpapi.reset_run()


def test_serpapi_error_body_is_a_failure_not_zero_results(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(serpapi, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    monkeypatch.setattr(serpapi, "_cfg", lambda: {"run_caps_utc": {11: 1, 18: 2}, "max_calls_per_month": 100})
    monkeypatch.setattr(serpapi.http, "get", lambda url, params=None, timeout=None:
                        type("R", (), {"json": lambda self: {"error": "Your account has run out of searches."}})())
    serpapi.reset_run(datetime(2026, 12, 7, 18, 1, tzinfo=timezone.utc))
    serpapi.set_priority(True)
    try:
        assert serpapi.search({"q": "x"}, "t") is None and "[WARN] SerpApi t returned an error body" in caplog.text
    finally:
        serpapi.reset_run()


def test_layer_b_spends_at_most_3_calls_per_run_with_correct_geo(budget):
    path, fake = budget
    tickers = ["GRG.L", "ZVIA", "ELF", "CROX", "FNKO"]
    out = [search.layer_b(co(t, "WHOLESALE_ONLY", currency="GBp" if t.endswith(".L") else "USD"), {}, get=fake)
           for t in tickers]
    assert [o["status"] for o in out] == ["SIGNAL"] * 3 + ["SKIPPED"] * 2
    assert "run cap of 3" in out[3]["reason"]
    assert [p["geo"] for p in fake.serp] == ["GB", "US", "US"] and all(p["date"] == "now 7-d" for p in fake.serp)
    saved = json.loads(path.read_text())["serpapi"]
    assert saved["month"] == "2026-12" or len(saved["month"]) == 7
    assert saved["month"] == datetime.now(timezone.utc).strftime("%Y-%m") and saved["calls"] == 3


def test_monthly_cap_of_100_is_enforced_from_state_file(budget):
    path, fake = budget
    path.write_text(json.dumps({"serpapi": {"month": state.month_key(), "calls": 100, "recent": []}}))
    out = search.layer_b(co("ZVIA", "WHOLESALE_ONLY"), {}, get=fake)
    assert out["status"] == "SKIPPED" and "monthly cap of 100" in out["reason"] and fake.serp == []


def test_new_month_resets_the_counter():
    st = {"serpapi": {"month": "2026-11", "calls": 100}}
    assert state.serpapi_usage(st, NOW) == {"month": "2026-12", "calls": 0, "recent": []}


def test_autocomplete_is_only_a_prescreen(budget):
    _, fake = budget

    def weak(url, params=None, **kw):
        if "complete/search" in url:
            return FakeResp(200, json.dumps([params["q"], [params["q"] + "recipes"]]))
        return fake(url, params, **kw)
    out = search.layer_b(co("ZVIA", "WHOLESALE_ONLY"), {}, get=weak)
    assert out["status"] == "WEAK" and fake.serp == []  # no credit spent without a pre-screen hit
    flat = search.surge(_timeline(50, 50))
    assert flat["status"] == "WEAK"  # prescreen hit + flat trend is still not a buy trigger


def test_dry_run_never_spends_a_credit(budget):
    path, fake = budget
    serpapi.set_dry_run(True)
    out = search.layer_b(co("ZVIA", "WHOLESALE_ONLY"), {}, get=fake)
    assert out["status"] == "SKIPPED" and "dry run" in out["reason"] and fake.serp == [] and not path.exists()


# ================================================================ SEC revenue baseline
def f(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form}


def test_cik_is_zero_padded_to_10_digits():
    assert sec_revenue.facts_url(320193) == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
    assert sec_revenue.facts_url("1234") .endswith("/CIK0000001234.json")


def test_four_non_overlapping_quarters_newer_than_annual_are_summed():
    rows = [f("2024-10-01", "2025-09-30", 400, "2025-11-20", "10-K"),
            f("2025-10-01", "2025-12-31", 110, "2026-02-10"), f("2026-01-01", "2026-03-31", 120, "2026-05-10"),
            f("2026-04-01", "2026-06-30", 130, "2026-08-10"), f("2026-07-01", "2026-09-30", 140, "2026-11-10"),
            f("2026-01-01", "2026-06-30", 250, "2026-08-10")]  # 6-month YTD: neither quarter nor annual
    q, a = sec_revenue.periods(rows, TODAY)
    t = sec_revenue.ttm(q, a)
    assert t["basis"] == "4Q" and t["value"] == 500 and t["start"] == "2025-10-01"


def test_incomplete_quarters_fall_back_to_latest_annual():
    rows = [f("2025-01-01", "2025-12-31", 900, "2026-02-20", "10-K"),
            f("2026-01-01", "2026-03-31", 250, "2026-05-10"), f("2026-04-01", "2026-06-30", 260, "2026-08-10"),
            f("2026-07-01", "2026-09-30", 270, "2026-11-10")]
    t = sec_revenue.ttm(*sec_revenue.periods(rows, TODAY))
    assert t == {"value": 900, "basis": "FY", "start": "2025-01-01", "end": "2025-12-31", "filed": "2026-02-20"}


def test_quarters_subsumed_by_newer_annual_are_not_double_counted():
    rows = [f("2025-10-01", "2026-09-30", 1000, "2026-11-25", "10-K"),
            f("2025-10-01", "2025-12-31", 240, "2026-02-10"), f("2026-01-01", "2026-03-31", 250, "2026-05-10"),
            f("2026-04-01", "2026-06-30", 250, "2026-08-10"), f("2026-07-01", "2026-09-30", 260, "2026-11-25")]
    t = sec_revenue.ttm(*sec_revenue.periods(rows, TODAY))
    assert t["basis"] == "FY" and t["value"] == 1000


def test_dedupe_keeps_latest_filed_restatement():
    rows = [f("2025-01-01", "2025-12-31", 900, "2026-02-20", "10-K"),
            f("2025-01-01", "2025-12-31", 880, "2026-06-01", "10-K/A")]
    q, a = sec_revenue.periods(rows, TODAY)
    assert len(a) == 1 and a[0]["val"] == 880


def test_overlapping_quarters_are_never_both_counted():
    rows = [f("2026-07-01", "2026-09-30", 100, "2026-11-10"), f("2026-06-15", "2026-09-14", 999, "2026-11-01"),
            f("2026-04-01", "2026-06-30", 100, "2026-08-10"), f("2026-01-01", "2026-03-31", 100, "2026-05-10"),
            f("2025-10-01", "2025-12-31", 100, "2026-02-10")]
    t = sec_revenue.ttm(*sec_revenue.periods(rows, TODAY))
    assert t["basis"] == "4Q" and t["value"] == 400


def facts(tag_rows: dict, unit="USD"):
    return {"facts": {"us-gaap": {tag: {"units": {unit: rows}} for tag, rows in tag_rows.items()}}}


def test_tag_fallback_and_stale_filings_rejected():
    stale = [f("2023-01-01", "2023-12-31", 777, "2024-02-20", "10-K")]  # filed > 18 months ago
    fresh = [f("2025-01-01", "2025-12-31", 900, "2026-02-20", "10-K")]
    got = sec_revenue.from_facts(facts({"Revenues": stale,
                                        "RevenueFromContractWithCustomerExcludingAssessedTax": fresh}), TODAY)
    assert got["tag"] == "RevenueFromContractWithCustomerExcludingAssessedTax" and got["value"] == 900
    assert got["source"] == sec_revenue.SEC_VERIFIED
    got = sec_revenue.from_facts(facts({"SalesRevenueNet": fresh}), TODAY)
    assert got["tag"] == "SalesRevenueNet"
    assert sec_revenue.from_facts(facts({"Revenues": stale}), TODAY) is None


def test_only_usd_units_are_read_and_foreign_filers_fall_back_to_config():
    eur = facts({"Revenues": [f("2025-01-01", "2025-12-31", 900, "2026-02-20", "20-F")]}, unit="EUR")
    assert sec_revenue.from_facts(eur, TODAY) is None
    c = co("FRGN", "WHOLESALE_ONLY", trailing_revenue=2e8, trailing_revenue_currency="USD")
    got = sec_revenue.trailing_revenue(c, TODAY, facts_fn=lambda cik: eur, cik_fn=lambda: {"FRGN": 42})
    assert got["source"] == sec_revenue.CONFIG_ESTIMATE and got["value"] == 2e8


def test_london_listing_skips_sec_and_missing_config_is_data_missing():
    called = []
    uk = co("GRG.L", "WHOLESALE_ONLY", currency="GBp", trailing_revenue=1.8e9, trailing_revenue_currency="GBP")
    got = sec_revenue.trailing_revenue(uk, TODAY, facts_fn=lambda c: called.append(c), cik_fn=lambda: called.append(1) or {})
    assert called == [] and got["source"] == "CONFIG_ESTIMATE" and got["currency"] == "GBP"
    bare = co("NONE", "WHOLESALE_ONLY")
    assert sec_revenue.trailing_revenue(bare, TODAY, facts_fn=lambda c: None, cik_fn=lambda: {})["source"] == "DATA_MISSING"


def test_sec_rate_limiter_keeps_under_8_per_second():
    t = [0.0]
    slept = []
    lim = sec_revenue.RateLimiter(0.15, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    for _ in range(9):
        lim.wait()
    assert t[0] >= 8 * 0.15 - 1e-9 and 9 / (t[0] + 1e-9) < 8


def test_revenue_bands():
    bands = run._cfg()["revenue"]["bands"]
    assert [sec_revenue.band(v, bands) for v in (1e8, 5e8, 3e9, 9e9, None)] == \
        ["HIGH", "MEDIUM", "LOW", "TOO_LARGE", "DATA_MISSING"]


# ================================================================ earnings normalisation + T-48h
def test_to_utc_handles_every_yfinance_type():
    ny = pd.Timestamp("2026-12-10 16:30", tz="America/New_York")
    assert earnings.to_utc(ny) == datetime(2026, 12, 10, 21, 30, tzinfo=timezone.utc)
    assert earnings.to_utc(date(2026, 12, 10)) == datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert earnings.to_utc(datetime(2026, 12, 10, 9)) == datetime(2026, 12, 10, 9, tzinfo=timezone.utc)
    assert earnings.to_utc("2026-12-10") == datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert earnings.to_utc(pd.NaT) is None and earnings.to_utc("garbage") is None


def test_mixed_types_never_raise_typeerror():
    stamped = [pd.Timestamp("2026-08-01 12:00", tz="UTC"), pd.Timestamp("2027-02-11 21:05", tz="UTC")]
    got = earnings.pick(stamped, [date(2027, 2, 11), datetime(2027, 2, 12)], NOW)
    assert got["status"] == "OK" and got["earnings_utc"].startswith("2027-02-11T21:05")


@pytest.mark.parametrize("when,exit_", [
    (datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc), datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc)),  # Mon -> Sat -> Fri
    (datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc), datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc)),  # Tue -> Sun -> Fri
    (datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc), datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc)),  # Thu -> Tue
])
def test_t48_exit_rolls_weekends_back_to_friday(when, exit_):
    assert earnings.t48_exit(when) == exit_ and earnings.t48_exit(when).weekday() < 5


def test_date_only_earnings_reads_as_midnight_utc():
    got = earnings.pick([], [date(2026, 12, 15)], NOW)
    assert got["date_only"] and got["t48_exit_utc"].startswith("2026-12-11T00:00") and got["rolled_from_weekend"]


@pytest.mark.parametrize("stamped,cal,reason", [
    ([], [], "missing"),
    ([pd.Timestamp("2026-11-01", tz="UTC")], [], "no future date"),
    ([], [date(2027, 1, 20), date(2027, 1, 27)], "ambiguous calendar range 2027-01-20 to 2027-01-27"),
])
def test_missing_past_ambiguous_are_data_missing(stamped, cal, reason):
    got = earnings.pick(stamped, cal, NOW)
    assert got["status"] == "DATA_MISSING" and got["reason"] == reason


def test_fetch_error_and_timeout_are_data_missing():
    def boom(sym):
        raise RuntimeError("yahoo down")
    assert earnings.next_earnings("X", NOW, fetch=boom) == {"status": "DATA_MISSING", "reason": "error: RuntimeError"}

    def slow(sym):
        time.sleep(1.0)
        return [], []
    got = earnings.next_earnings("X", NOW, timeout=0.1, fetch=slow)
    assert got["status"] == "DATA_MISSING" and got["reason"].startswith("timeout")


# ================================================================ currency-aware sizing
FX = (1.25, "GBPUSD=X")


@pytest.mark.parametrize("ccy", ["GBp", "GBX"])
def test_london_pence_quotes_are_divided_by_100(ccy):
    s = sizing.size("GRG.L", 2000.0, ccy, 1000, FX)  # 2,000p = £20.00
    assert s["price"] == 20.0 and s["currency"] == "GBP" and s["shares"] == 50 and s["quoted_in"] == ccy
    assert s["fx_source"] is None


def test_sterling_quote_is_not_divided():
    s = sizing.size("XYZ.L", 20.0, "GBP", 1000, FX)
    assert s["price"] == 20.0 and s["shares"] == 50


def test_us_listing_converts_gbp_target_to_usd():
    s = sizing.size("ZVIA", 2.50, "USD", 1000, FX)
    assert s["budget"] == 1250.0 and s["shares"] == 500 and s["fx_source"] == "GBPUSD=X"


def test_fx_fallback_to_config_rate():
    assert sizing.gbpusd(lambda: None, 1.27) == (1.27, "CONFIG_FALLBACK")
    assert sizing.gbpusd(lambda: (_ for _ in ()).throw(RuntimeError("x")), 1.27) == (1.27, "CONFIG_FALLBACK")
    assert sizing.gbpusd(lambda: 12.6, 1.27) == (1.27, "CONFIG_FALLBACK")  # garbage quote rejected
    assert sizing.gbpusd(lambda: 1.2634, 1.27) == (1.2634, "GBPUSD=X")


def test_quote_currency_detection_and_missing_price():
    assert sizing.quote_currency("GRG.L", "GBp", "GBP") == "GBp"  # yfinance's report wins
    assert sizing.quote_currency("GRG.L", None, None) == "GBp"
    assert sizing.quote_currency("ZVIA", None, None) == "USD"
    assert sizing.size("ZVIA", None, "USD", 1000, FX)["status"] == "DATA_MISSING"


# ================================================================ atomic persistence + dedupe
def test_atomic_write_keeps_old_file_when_replace_fails(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    state.atomic_write_text(p, '{"ok": 1}')
    monkeypatch.setattr(state.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        state.atomic_write_text(p, '{"ok": 2, "half": ')
    assert p.read_text() == '{"ok": 1}' and [x.name for x in tmp_path.iterdir()] == ["state.json"]


def test_ledger_write_is_atomic(tmp_path, monkeypatch):
    c, j = tmp_path / "l.csv", tmp_path / "l.jsonl"
    hit = {"ticker": "ZVIA", "phrase": "p", "confidence": "high", "flags": []}
    ledger.append([hit], TODAY, 30, set(), c, j)
    before = c.read_text()
    monkeypatch.setattr(state.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        ledger.append([{**hit, "phrase": "q"}], TODAY, 30, set(), c, j)
    assert c.read_text() == before


NEWS_WEAK = {"status": "WEAK", "outlets": 0, "negative": 0, "headlines": []}
NEWS_HIT = {"status": "SIGNAL", "outlets": 3, "negative": 0, "headlines": ["Zviabrand sold out nationwide"]}
UNC = lambda c, cfg: {"status": social.UNCONFIRMED, "positive_authors": 0, "negative_authors": 0, "brand": "x", "sources": {}}


def fake_deps(**over):
    surge = {"status": "SIGNAL", "term": "Zviabrand", "geo": "US", "reason": None,
             "prescreen": {"status": "SIGNAL", "matched": ["zviabrand restock"]}, "trends": {"ratio": 4.0}}
    closes = [(TODAY - timedelta(days=i), 10.0, 1000.0) for i in range(80, -1, -1)]
    d = dict(layer_a=lambda c, p, t, cfg: {"status": shopify.INVENTORY_UNAVAILABLE, "reason": "bot_blocked (HTTP 429)",
                                           "events": [], "state": {}, "products": 0},
             prescreen=lambda c, cfg: dict(surge),
             trends=lambda c, term, cfg: {"status": "SIGNAL", "trends": {"ratio": 4.0}, "reason": None, "spent": True},
             news_demand=lambda c, term, geo, cfg: dict(NEWS_WEAK),
             layer_c=lambda c, cfg: {"status": social.CONFIRMED, "positive_authors": 7, "negative_authors": 0,
                                     "brand": "Zviabrand", "sources": {}},
             market=lambda ts, today: {t: closes for t in ts}, currency=lambda t: "USD",
             news=lambda c, outlets, mx: {"status": "PASS", "stories": 0, "reason": None},
             revenue=lambda c, today, age: {"value": 1.6e8, "currency": "USD", "source": "SEC_VERIFIED", "basis": "4Q"},
             earnings=lambda t, now: earnings.pick([pd.Timestamp("2027-02-23 21:05", tz="UTC")], [], now),
             gbpusd=lambda: 1.25, clock=lambda: 0.0)
    d.update(over)
    return run.Deps(**d)


def test_full_scan_alerts_once_and_logs_once(tmp_path):
    sp, lp = tmp_path / "state.json", (tmp_path / "l.csv", tmp_path / "l.jsonl")
    r1 = run.scan([co()], deadline=1e9, deps=fake_deps(), now=NOW, state_path=sp, ledger_paths=lp)
    assert [a["ticker"] for a in r1["alerts"]] == ["ZVIA"] and r1["alerts"][0]["discovery"] == run.SEARCH_SURGE
    title, body = run.alert_text(r1["alerts"][0])
    for needle in ("ZVIA", "SEARCH_SURGE", "HIGH (SEC_VERIFIED", "T-48h exit 2027-02-19T21:05Z (rolled back from weekend)",
                   "125 shares @ 10.0 USD", "£1,000 = $1,250 at 1.2500 (GBPUSD=X)"):
        assert needle in title + body, needle
    r2 = run.scan([co()], deadline=1e9, deps=fake_deps(), now=NOW + timedelta(days=1), state_path=sp, ledger_paths=lp)
    assert r2["alerts"] == [] and r2["watch"][0]["alert_skip"] == "already alerted (active WATCH)"
    rows = list(csv.DictReader(open(lp[0], encoding="utf-8")))
    assert len(rows) == 1 and rows[0]["layer"] == "SEARCH_SURGE" and rows[0]["revenue_source"] == "SEC_VERIFIED"
    assert rows[0]["t48_exit"].startswith("2027-02-19T21:05") and rows[0]["target_shares"] == "125"
    st = json.loads(sp.read_text())
    assert st["watch"]["ZVIA"]["alerted_at"] == "2026-12-06" and st["watch"]["ZVIA"]["last_seen"] == "2026-12-07"


def test_dry_run_mutates_nothing(tmp_path):
    sp, lp = tmp_path / "state.json", (tmp_path / "l.csv", tmp_path / "l.jsonl")
    r = run.scan([co()], deadline=1e9, dry_run=True, deps=fake_deps(), now=NOW, state_path=sp, ledger_paths=lp)
    assert len(r["alerts"]) == 1 and r["ledger_rows"] == [] and list(tmp_path.iterdir()) == []


def test_lag_gate_rejects_moved_stock_before_checking_news(tmp_path):
    news_calls = []
    up = [(TODAY - timedelta(days=i), 10.0 if i >= 30 else 14.0, 1000.0) for i in range(80, -1, -1)]
    deps = fake_deps(market=lambda ts, today: {t: up for t in ts},
                     news=lambda *a: news_calls.append(1) or {"status": "PASS"})
    r = run.scan([co()], deadline=1e9, deps=deps, now=NOW, state_path=tmp_path / "s.json",
                 ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    assert r["alerts"] == [] and r["records"][0]["outcome"].startswith("REJECTED_LAG: price already ran up +40.0%")
    assert news_calls == []


def test_social_negative_discards_and_unconfirmed_watches_without_push(tmp_path):
    kw = dict(deadline=1e9, now=NOW, state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    neg = fake_deps(layer_c=lambda c, cfg: {"status": social.NEGATIVE, "positive_authors": 1, "negative_authors": 4,
                                            "brand": "x", "sources": {}}, news_demand=lambda *a: dict(NEWS_HIT))
    r = run.scan([co()], deps=neg, **kw)
    assert r["watch"] == [] and r["records"][0]["outcome"].startswith("REJECTED_SOCIAL")
    # Layer A stockout + social UNCONFIRMED: WATCH, but not pushed (one source only)
    stock = lambda c, p, t, cfg: {"status": "OK", "reason": None, "products": 9, "state": {},
                                  "events": [{"kind": "product", "title": "Hero", "variant": None, "runs": 2, "price": "9.99"}]}
    unc = fake_deps(layer_a=stock, layer_c=UNC)
    r = run.scan([co()], deps=unc, **kw)
    assert r["watch"][0]["discovery"] == run.DTC_STOCKOUT and r["alerts"] == []
    assert "UNCONFIRMED" in r["watch"][0]["alert_skip"]


def test_two_free_sources_promote_to_watch_and_push_without_social(tmp_path):
    """autocomplete + Google News agree; social UNCONFIRMED: corroborated already -> WATCH + push."""
    r = run.scan([co("AAA", "WHOLESALE_ONLY")], deadline=1e9, deps=fake_deps(layer_c=UNC, news_demand=lambda *a: dict(NEWS_HIT)),
                 now=NOW, state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    rec = r["records"][0]
    assert rec["layer_b"]["hits"] == ["autocomplete", "news", "news_quiet_wall_street"]
    assert rec["layer_b"]["press_boost"] is True and rec["discovery"] == run.SEARCH_SURGE
    assert rec["outcome"] == "WATCH" and [a["ticker"] for a in r["alerts"]] == ["AAA"]


def test_spillover_without_autocomplete_and_without_any_serpapi_budget(tmp_path):
    """news + social agree, autocomplete weak, SerpApi exhausted: still WATCH + push on the spot."""
    weak = lambda c, cfg: {"status": "WEAK", "term": "Aaabrand", "geo": "US", "reason": None, "trends": None,
                           "prescreen": {"status": "WEAK", "matched": []}}
    gone = lambda c, term, cfg: {"status": search.SKIPPED, "trends": None, "spent": False,
                                 "reason": "serpapi: monthly cap of 100 reached"}
    r = run.scan([co("AAA", "WHOLESALE_ONLY")], deadline=1e9,
                 deps=fake_deps(prescreen=weak, trends=gone, news_demand=lambda *a: dict(NEWS_HIT)), now=NOW,
                 state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    rec = r["records"][0]
    assert rec["discovery"] == run.SPILLOVER and rec["outcome"] == "WATCH" and r["alerts"][0]["ticker"] == "AAA"
    assert rec["trends"]["status"] == search.SKIPPED  # enrichment only: the outcome never waited on it


def test_one_free_source_is_not_enough_and_nothing_waits(tmp_path):
    """A lone autocomplete hit is NO_SIGNAL this run (re-evaluated next run), never a retry queue."""
    from scanner import dashboard
    r = run.scan([co("AAA", "WHOLESALE_ONLY")], deadline=1e9, deps=fake_deps(layer_c=UNC), now=NOW,
                 state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    rec = r["records"][0]
    assert rec["layer_b"]["status"] == "WEAK" and rec["outcome"].startswith("SEARCH WEAK (1/3 free sources")
    assert dashboard.verdict(rec) == "NO_SIGNAL" and "pending_trends" not in rec and rec.get("trends") is None


def test_every_layer_b_ticker_is_evaluated_every_run_regardless_of_serpapi(budget, tmp_path):
    """120 wholesale tickers, SerpApi at its monthly cap: every one gets all three free sources,
    none is SKIPPED, and no SerpApi request is made for discovery."""
    path, fake = budget
    path.write_text(json.dumps({"serpapi": {"month": state.month_key(), "calls": 100, "recent": []}}))
    seen = {"pre": [], "news": [], "social": []}
    pre = lambda c, cfg: seen["pre"].append(c["ticker"]) or {
        "status": "WEAK", "term": c["ticker"], "geo": "US", "reason": None, "trends": None, "prescreen": {"status": "WEAK", "matched": []}}
    nw = lambda c, term, geo, cfg: seen["news"].append(c["ticker"]) or dict(NEWS_WEAK)
    soc = lambda c, cfg: seen["social"].append(c["ticker"]) or UNC(c, cfg)
    names = [f"T{i:03d}" for i in range(120)]
    r = run.scan([co(n, "WHOLESALE_ONLY") for n in names], deadline=1e9,
                 deps=fake_deps(prescreen=pre, news_demand=nw, layer_c=soc, trends=search.trends_check), now=NOW,
                 state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    assert [x["ticker"] for x in r["records"]] == names                 # order kept despite threads
    assert all(sorted(v) == names for v in seen.values())
    assert not any((x["layer_b"] or {}).get("status") == search.SKIPPED for x in r["records"])
    assert fake.serp == []


def test_youtube_only_runs_once_another_free_source_hit():
    from scanner.commerce import demand
    cfgs = []
    soc = lambda c, cfg: cfgs.append(cfg["youtube"]) or UNC(c, cfg)
    weak = lambda c, cfg: {"status": "WEAK", "term": "X", "geo": "US", "prescreen": {"status": "WEAK", "matched": []}}
    demand.evaluate(co("A", "WHOLESALE_ONLY"), {}, {}, prescreen=weak, news_fn=lambda *a: dict(NEWS_WEAK), social_fn=soc)
    demand.evaluate(co("B", "WHOLESALE_ONLY"), {}, {}, prescreen=weak, news_fn=lambda *a: dict(NEWS_HIT), social_fn=soc)
    assert cfgs == [False, True]
    calls = []
    out = social.layer_c(co("A", "WHOLESALE_ONLY"), {"youtube": False},
                         get=lambda url, **k: calls.append(url) or FakeResp(403, "<html>", "text/html"))
    assert all("youtube" not in u for u in calls) and out["sources"]["youtube"] == "NOT_RUN"


def test_news_demand_counts_unique_publishers_and_rejects_recalls():
    from scanner.commerce import demand
    it = lambda t, src: {"title": t, "source": src, "source_url": ""}
    hits = [it("Zevia sold out at Target", "Food Dive"), it("Zevia flavor selling out", "Food Dive"),
            it("Why Zevia keeps selling out", "Bon Appetit")]
    assert demand.news_verdict(hits, "Zevia")["status"] == "SIGNAL" and demand.news_verdict(hits, "Zevia")["outlets"] == 2
    assert demand.news_verdict(hits[:2], "Zevia")["status"] == "WEAK"               # one publisher only
    rec = hits + [it("Zevia recall over contamination", "AP"), it("Zevia recall widens", "Reuters")]
    assert demand.news_verdict(rec, "Zevia")["status"] == "NEGATIVE"
    assert demand.news_verdict(None, "Zevia")["status"] == "DATA_MISSING"
    assert demand.classify_headline("Other brand sold out", "Zevia") is None


def test_trends_enrichment_rotates_across_watch_finalists(budget, tmp_path):
    """Trends only touches WATCH finalists, <= 3 a run, least recently checked first."""
    _, fake = budget
    names = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    pre = lambda c, cfg: {"status": "SIGNAL", "term": c["ticker"], "geo": "US", "reason": None, "trends": None,
                          "prescreen": {"status": "SIGNAL", "matched": [c["ticker"].lower() + " restock"]}}
    deps = fake_deps(prescreen=pre, trends=search.trends_check, layer_c=UNC, news_demand=lambda *a: dict(NEWS_HIT))
    kw = dict(deadline=1e9, deps=deps, state_path=tmp_path / "s.json",
              ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    companies = [co(n, "WHOLESALE_ONLY") for n in names]
    r1 = run.scan(companies, now=NOW, **kw)
    assert [x["outcome"] for x in r1["records"]] == ["WATCH"] * 5          # all promoted, credits or not
    serpapi.reset_run()
    serpapi.set_dry_run(False)
    run.scan(companies, now=NOW + timedelta(days=1), **kw)
    assert [p["q"] for p in fake.serp] == ["AAA", "BBB", "CCC", "DDD", "EEE", "AAA"]
    st = json.loads((tmp_path / "s.json").read_text())
    assert st["trends_checked"] == {"AAA": "2026-12-07", "BBB": "2026-12-06", "CCC": "2026-12-06",
                                    "DDD": "2026-12-07", "EEE": "2026-12-07"}
    t = {x["ticker"]: x["trends"]["status"] for x in r1["records"]}
    assert t == {"AAA": "SIGNAL", "BBB": "SIGNAL", "CCC": "SIGNAL", "DDD": "SKIPPED", "EEE": "SKIPPED"}
    assert [w["ticker"] for w in r1["watch"]][:3] == ["AAA", "BBB", "CCC"]  # Trends-confirmed rank first


def test_commerce_save_keeps_credits_spent_during_the_run(budget):
    """state.json is shared: the end-of-run save must not overwrite the SerpApi counter that
    trends_check incremented mid-run (that would silently reset the 100/month cap)."""
    path, fake = budget
    path.write_text(json.dumps({"serpapi": {"month": state.month_key(), "calls": 97, "recent": []}}))
    pre = lambda c, cfg: {"status": "SIGNAL", "term": c["ticker"], "geo": "US", "reason": None, "trends": None,
                          "prescreen": {"status": "SIGNAL", "matched": ["x restock"]}}
    run.scan([co("AAA", "WHOLESALE_ONLY"), co("BBB", "WHOLESALE_ONLY")], deadline=1e9,
             deps=fake_deps(prescreen=pre, trends=search.trends_check, layer_c=UNC, news_demand=lambda *a: dict(NEWS_HIT)),
             now=NOW, state_path=path, ledger_paths=(path.parent / "l.csv", path.parent / "l.jsonl"))
    assert json.loads(path.read_text())["serpapi"]["calls"] == 99 and len(fake.serp) == 2


def test_social_verdict_rules():
    posts = [{"author": f"a{i}", "text": "Zevia finally restocked at my store"} for i in range(5)]
    assert social.verdict(posts, "Zevia")["status"] == social.CONFIRMED
    bad = posts[:2] + [{"author": f"n{i}", "text": "Zevia recall notice, do not drink"} for i in range(3)]
    assert social.verdict(bad, "Zevia")["status"] == social.NEGATIVE
    assert social.verdict([{"author": "x", "text": "Zevia shipping delays again"}] * 3 + posts, "Zevia")["status"] == social.CONFIRMED
    assert social.verdict([], "Zevia")["status"] == social.UNCONFIRMED
    assert social.verdict(None, "Zevia")["status"] == social.DATA_MISSING
    assert social.classify_text("Zevia discontinued my flavour", "Zevia") == "neg"


# ================================================================ fatal vs partial failure
def test_one_broken_ticker_does_not_abort_the_scan(tmp_path):
    def flaky_b(c, cfg):
        if c["ticker"] == "BAD":
            raise ValueError("parser blew up")
        return {"status": "WEAK", "prescreen": {"status": "WEAK"}, "term": "Okbrand", "geo": "US", "reason": "autocomplete weak"}
    r = run.scan([co("BAD", "WHOLESALE_ONLY"), co("OK", "WHOLESALE_ONLY")], deadline=1e9,
                 deps=fake_deps(prescreen=flaky_b, layer_c=UNC), now=NOW, state_path=tmp_path / "s.json",
                 ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    out = {x["ticker"]: x["outcome"] for x in r["records"]}
    assert out["BAD"] == "DATA_MISSING (error: ValueError)" and out["OK"].startswith("SEARCH WEAK (0/3 free sources")
    assert r["sources_ok"] == 3  # OK's autocomplete, news and social all answered


def test_time_budget_marks_rest_not_checked(tmp_path):
    started = []
    clock = lambda: 10.0 if started else 0.0  # the deadline passes once the first ticker has started
    pre = lambda c, cfg: started.append(c["ticker"]) or {"status": "WEAK", "prescreen": {"status": "WEAK"},
                                                       "term": c["ticker"], "geo": "US", "reason": None}
    r = run.scan([co("A", "WHOLESALE_ONLY")] + [co(f"B{i}", "WHOLESALE_ONLY") for i in range(9)], deadline=5.0,
                 deps=fake_deps(clock=clock, prescreen=pre),
                 now=NOW, state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    outs = [x["outcome"] for x in r["records"]]
    assert len(outs) == 10 and sum(o.startswith("NOT_CHECKED (time budget)") for o in outs) >= 6


def test_crash_sends_fatal_alert_and_reraises_original(monkeypatch):
    def crash(args):
        raise KeyError("boom-root-cause")
    monkeypatch.setattr(cli, "cmd_scan", crash)
    sent = []
    with pytest.raises(KeyError, match="boom-root-cause"):
        cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a))
    assert len(sent) == 1 and "KeyError" in sent[0][0] and "boom-root-cause" in sent[0][1]


def test_failing_fatal_alert_never_masks_root_cause(monkeypatch):
    monkeypatch.setattr(cli, "cmd_scan", lambda args: (_ for _ in ()).throw(ZeroDivisionError("root")))

    def broken_ntfy(*a):
        raise ConnectionError("ntfy down")
    with pytest.raises(ZeroDivisionError, match="root"):
        cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=broken_ntfy)


def test_zero_sources_is_fatal_with_nonzero_exit(monkeypatch):
    monkeypatch.setattr(cli, "cmd_scan", lambda args: (_ for _ in ()).throw(cli.ZeroSources("nothing answered")))
    sent = []
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a)) == 3
    assert len(sent) == 1 and "measured nothing" in sent[0][0]
    sent.clear()
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=True), send_fatal=lambda *a: sent.append(a)) == 3
    assert sent == []  # dry run: no push, even for a fatal


def test_partial_degradation_is_not_fatal(monkeypatch):
    monkeypatch.setattr(cli, "cmd_scan", lambda args: 0)
    sent = []
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a)) == 0
    assert sent == []


# ================================================================ workflow / dependencies
def test_workflow_schedule_permissions_and_skip_ci():
    wf = open(".github/workflows/daily-scan.yml", encoding="utf-8").read()
    clock = open(".github/workflows/clock.yml", encoding="utf-8").read()
    assert 'cron:' not in wf and '("11:00", DAILY, SCAN, LIVE)' in clock   # 11:00 UTC, started by clock.yml
    assert "contents: write" in wf and "[skip ci]" in wf
    action = open(".github/actions/commit-data/action.yml", encoding="utf-8").read()
    assert "git add data" in action  # state.json and paper_ledger.csv live in data/


def test_requirements_include_yfinance_and_pyyaml():
    req = open("requirements.txt", encoding="utf-8").read().lower()
    assert "yfinance" in req and "pyyaml" in req


# ================================================================ follow-up: headers, UK names, config ping
class HeaderSession:
    """Records the headers each request carries."""
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, headers=None, **kw):
        self.calls.append({"url": url, "params": params, "headers": dict(headers or {})})
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def test_shopify_requests_send_browser_user_agent_and_json_accept(monkeypatch):
    from scanner import http
    sess = HeaderSession([FakeResp(200, json.dumps({"products": []}))])
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    shopify.layer_a(co(), {}, TODAY, {"max_pages": 10}, sleep=lambda s: None)
    h = sess.calls[0]["headers"]
    assert h["User-Agent"] == http.BROWSER_UA and h["User-Agent"].startswith("Mozilla/5.0")
    assert "python-requests" not in h["User-Agent"]
    assert h["Accept"] == "application/json"


def test_hero_handle_requests_send_the_same_headers(monkeypatch):
    sess = HeaderSession([FakeResp(200, json.dumps({"id": 1, "handle": "hero", "variants": []}),
                                   "application/javascript")])
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    shopify.layer_a(co(hero_handles=["hero"]), {}, TODAY, {"max_pages": 10}, sleep=lambda s: None)
    assert sess.calls and all(c["headers"]["Accept"] == "application/json" for c in sess.calls)
    assert sess.calls[0]["url"].endswith("/products/hero.js")


def test_429_still_retries_with_backoff_then_falls_back_to_layer_b(monkeypatch):
    sess = HeaderSession([FakeResp(429, '{"errors":"Too Many Requests"}')])
    monkeypatch.setattr(shopify.http, "session", lambda: sess)
    sleeps = []
    a = shopify.layer_a(co(), {}, TODAY, {"max_pages": 10}, sleep=sleeps.append)
    assert len(sess.calls) == 3 and sleeps == [2, 4]
    assert a["status"] == shopify.INVENTORY_UNAVAILABLE and a["reason"] == "bot_blocked (HTTP 429)"


def test_config_failure_ping_is_concise_and_lists_the_problems(monkeypatch, capsys):
    monkeypatch.setattr("scanner.config.universe", lambda: [co("ZVIA", channel="EMAIL"), co("ZVIA")])
    sent = []
    rc = cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a))
    assert rc == 2 and len(sent) == 1
    reason, detail, _url = sent[0]
    assert reason.startswith("universe.yaml invalid (2 problems)") and "scan did not run" in reason
    assert "invalid channel mode 'EMAIL'" in detail and "duplicate ticker ZVIA" in detail
    assert "config/universe.yaml is invalid" in capsys.readouterr().err  # still printed for the Actions log


def test_config_failure_ping_caps_long_error_lists(monkeypatch):
    monkeypatch.setattr("scanner.config.universe", lambda: [{"ticker": f"T{i}"} for i in range(5)])
    sent = []
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=lambda *a: sent.append(a)) == 2
    assert sent[0][1].count("\n- ") == 7 and "more" in sent[0][1].splitlines()[-1]


def test_config_failure_still_exits_2_when_ntfy_itself_fails(monkeypatch):
    monkeypatch.setattr("scanner.config.universe", lambda: [{"ticker": "BAD"}])

    def broken(*a):
        raise ConnectionError("ntfy.sh down")
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=False), send_fatal=broken) == 2


def test_config_failure_in_dry_run_sends_nothing(monkeypatch):
    monkeypatch.setattr("scanner.config.universe", lambda: [{"ticker": "BAD"}])
    sent = []
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=True), send_fatal=lambda *a: sent.append(a)) == 2
    assert sent == []


def test_config_failure_ping_reaches_ntfy_with_urgent_priority(monkeypatch):
    from scanner import notify
    posts = []

    class Sess:
        def post(self, url, data=None, headers=None, **kw):
            posts.append((url, data.decode(), headers))
            return type("R", (), {"raise_for_status": lambda self: None})()
    monkeypatch.setattr(notify.http, "session", lambda: Sess())
    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    monkeypatch.delenv("NTFY_SERVER", raising=False)
    monkeypatch.setattr("scanner.config.universe", lambda: [co("ZVIA", currency="DOLLARS")])
    assert cli.run_scan_guarded(argparse.Namespace(dry_run=False)) == 2
    assert len(posts) == 1
    url, body, headers = posts[0]
    assert url == "https://ntfy.sh/test-topic" and headers["Priority"] == "urgent"
    assert headers["Title"] == "Scanner FAILED" and "invalid currency code 'DOLLARS'" in body


@pytest.mark.parametrize("bad,needle", [
    (co("ABC.L", "WHOLESALE_ONLY", currency="GBp", geo="US"), "London listing must use geo GB"),
    (co(geo="FR"), "geo must be one of"),
    (co(trailing_revenue_as_of="June 2026"), "trailing_revenue_as_of must be YYYY-MM-DD"),
])
def test_geo_and_as_of_are_validated(bad, needle):
    assert any(needle in e for e in config_check.validate([bad]))


def test_configured_geo_drives_trends_and_autocomplete():
    assert search.trends_params("Brand", "ABC.L", "GB")["geo"] == "GB"
    assert search.trends_params("Brand", "ABC", "GB")["geo"] == "GB"   # explicit wins
    assert search.trends_params("Brand", "ABC")["geo"] == "US"
    seen = []
    search.prescreen_company(co("ABC.L", "WHOLESALE_ONLY", currency="GBp", geo="GB"), {},
                             get=lambda url, params=None, **k: seen.append(params) or None)
    assert seen and all(p["gl"] == "gb" for p in seen)


def test_repo_uk_listings_are_complete_and_use_config_revenue():
    from scanner.config import universe
    uk = [c for c in universe() if c["ticker"].endswith(".L")]
    assert len(uk) >= 15
    for c in uk:
        assert c["currency"] == "GBp" and c["geo"] == "GB" and c["trailing_revenue_currency"] == "GBP"
        # pounds, not pence: a sanity range (JD Sports ~£12.6bn is the largest; the commerce revenue
        # bands then reject anything above $5bn as TOO_LARGE, but the other scanners still use it)
        assert 1e7 < c["trailing_revenue"] < 2e10
        date.fromisoformat(c["trailing_revenue_as_of"])
        got = sec_revenue.trailing_revenue(c, TODAY, facts_fn=lambda k: pytest.fail("SEC called"),
                                           cik_fn=lambda: pytest.fail("SEC called"))
        assert got["source"] == "CONFIG_ESTIMATE" and got["value"] == c["trailing_revenue"]
    assert {c["ticker"] for c in uk if c["channel"] == "SHOPIFY"} == {"W7L.L"}
    assert "REVB.L" not in {c["ticker"] for c in universe()}   # not tradable on Trading 212


def test_expanded_universe_is_100_plus_valid_consumer_tickers():
    from scanner.config import universe
    cos = universe()
    assert len(cos) >= 100 and config_check.validate(cos) == []
    assert len({c["ticker"] for c in cos}) == len(cos)
    us, uk = [c for c in cos if not c["ticker"].endswith(".L")], [c for c in cos if c["ticker"].endswith(".L")]
    assert len(us) >= 80 and len(uk) >= 15
    assert all(c["geo"] == "US" for c in us) and all(c["geo"] == "GB" for c in uk)
    assert all(c["currency"] in ("GBp", "GBP", "GBX") and c["trailing_revenue_currency"] == "GBP"
               and c["trailing_revenue"] > 0 and c["trailing_revenue_as_of"] for c in uk)
    assert {c["channel"] for c in cos} == {"SHOPIFY", "WHOLESALE_ONLY"}
    assert all(c.get("shop_domain") for c in cos if c["channel"] == "SHOPIFY")
    assert all(not c.get("shop_domain") for c in cos if c["channel"] == "WHOLESALE_ONLY")
    cats = {c.get("category") for c in cos}
    assert {"apparel", "beauty", "beverages", "snacks", "pet", "fitness", "household"} <= cats


# ================================================================ free gates, then Trends enrichment only
def _hit(c, cfg):
    return {"status": "SIGNAL", "term": c["ticker"], "geo": "US", "reason": None, "trends": None,
            "prescreen": {"status": "SIGNAL", "matched": [c["ticker"].lower() + " restock"]}}


FLAT = [(TODAY - timedelta(days=i), 10.0, 1000.0) for i in range(80, -1, -1)]
RAN = [(TODAY - timedelta(days=i), 10.0 if i >= 30 else 14.0, 1000.0) for i in range(80, -1, -1)]   # +40% in 30d
SPIKE = [(TODAY - timedelta(days=i), 10.0, 1000.0 if i >= 30 else 5000.0) for i in range(80, -1, -1)]  # volume x5


def _scan_hits(tmp_path, names, series, **over):
    """Every name is a 2-source free surge (autocomplete + news); social UNCONFIRMED."""
    kw = dict(prescreen=_hit, trends=search.trends_check, layer_c=UNC, news_demand=lambda *a: dict(NEWS_HIT),
              market=lambda ts, today: {t: series.get(t, FLAT) for t in ts})
    kw.update(over)
    return run.scan([co(n, "WHOLESALE_ONLY") for n in names], deadline=1e9, deps=fake_deps(**kw), now=NOW,
                    state_path=tmp_path / "s.json", ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))


def test_price_already_ran_up_is_rejected_and_never_costs_a_serpapi_credit(budget, tmp_path):
    path, fake = budget
    revenue_calls = []
    r = _scan_hits(tmp_path, ["RUNUP"], {"RUNUP": RAN},
                   revenue=lambda c, t, a: revenue_calls.append(c["ticker"]) or {"value": 1e8, "currency": "USD", "source": "SEC_VERIFIED"})
    rec = r["records"][0]
    assert fake.serp == []                                            # no SerpApi request at all
    assert serpapi.run_calls() == 0 and serpapi.usage()["calls"] == 0  # nothing counted against 3/run or 100/month
    assert rec["outcome"].startswith("REJECTED_LAG: price already ran up +40.0% in 30d")
    assert rec.get("trends") is None
    assert "RUNUP" not in json.loads((tmp_path / "s.json").read_text()).get("trends_checked", {})
    assert revenue_calls == []                                        # lag fails first: revenue not even fetched
    assert r["watch"] == [] and r["alerts"] == []


def test_volume_spike_is_rejected_with_no_credit_too(budget, tmp_path):
    _, fake = budget
    r = _scan_hits(tmp_path, ["LOUD"], {"LOUD": SPIKE})
    assert fake.serp == [] and r["records"][0]["outcome"].startswith("REJECTED_LAG: volume 5.0x")


def test_company_too_large_is_rejected_with_no_credit(budget, tmp_path):
    _, fake = budget
    big = lambda c, t, a: {"value": 9e9, "currency": "USD", "source": "SEC_VERIFIED", "basis": "annual"}
    r = _scan_hits(tmp_path, ["HUGE"], {}, revenue=big)
    rec = r["records"][0]
    assert fake.serp == [] and rec.get("trends") is None
    assert rec["outcome"].startswith("REJECTED_SCALE: trailing revenue $9.0B")


def test_credits_go_only_to_watch_finalists_oldest_checked_first(budget, tmp_path):
    """6 free-source surges, 2 already ran up: the 4 others are all WATCH; the 3 credits enrich 3
    of them, least recently checked first; the 4th is WATCH without Trends (never queued)."""
    _, fake = budget
    state.save({"trends_checked": {"AAA": "2026-12-05", "BBB": "2026-12-01", "CCC": "2026-11-20", "DDD": "2026-12-04"}},
               tmp_path / "s.json")
    r = _scan_hits(tmp_path, ["AAA", "BBB", "CCC", "DDD", "MOV1", "MOV2"], {"MOV1": RAN, "MOV2": RAN})
    assert [p["q"] for p in fake.serp] == ["CCC", "BBB", "DDD"]        # oldest last_checked first
    out = {x["ticker"]: x for x in r["records"]}
    assert {t: out[t]["outcome"] for t in ("AAA", "BBB", "CCC", "DDD")} == dict.fromkeys(("AAA", "BBB", "CCC", "DDD"), "WATCH")
    assert out["AAA"]["trends"]["status"] == search.SKIPPED and "run cap of 3" in out["AAA"]["trends"]["reason"]
    assert out["MOV1"].get("trends") is None and out["MOV2"].get("trends") is None
    st = json.loads((tmp_path / "s.json").read_text())
    assert st["trends_checked"] == {"AAA": "2026-12-05", "BBB": "2026-12-06", "CCC": "2026-12-06", "DDD": "2026-12-06"}


def test_missing_price_data_is_not_a_rejection(budget, tmp_path):
    _, fake = budget
    r = _scan_hits(tmp_path, ["NODATA"], {"NODATA": []})
    assert r["records"][0]["lag"]["status"] == lag.DATA_MISSING and r["records"][0]["outcome"] == "WATCH"
    assert [p["q"] for p in fake.serp] == ["NODATA"]


def test_consumer_buzz_with_quiet_wall_street_counts_as_two_sources():
    """>= 3 consumer / trade outlets and <= 1 Wall Street story: news alone reaches min_sources."""
    from scanner.commerce import demand
    pre = lambda c, cfg: {"term": "Hero", "geo": "US", "prescreen": {"status": "WEAK"}}
    soc = lambda c, cfg: {"status": social.UNCONFIRMED}

    def ev(outlets, fin):
        nw = {"status": "SIGNAL", "outlets": outlets, "finance_stories": fin}
        return demand.evaluate({"ticker": "AAA"}, {"min_sources": 2}, {}, prescreen=pre,
                               news_fn=lambda *a: nw, social_fn=soc)["layer_b"]
    quiet = ev(3, 1)
    assert quiet["status"] == "SIGNAL" and quiet["press_boost"] is True
    assert quiet["hits"] == ["news", "news_quiet_wall_street"] and "1/3 free sources agree: news + consumer" in quiet["reason"]
    assert ev(3, 2)["status"] == "WEAK" and ev(3, 2)["press_boost"] is False      # Wall Street already writing
    assert ev(2, 0)["status"] == "WEAK" and ev(2, 0)["press_boost"] is False      # buzz too thin to count twice


@pytest.mark.parametrize("source, url, kind", [
    ("Grocery Dive", "https://www.grocerydive.com", "trade"), ("Just Drinks", "https://www.just-drinks.com", "trade"),
    ("Hypebeast", "https://hypebeast.com", "trade"), ("Gear Patrol", "https://www.gearpatrol.com", "trade"),
    ("WWD", "https://wwd.com", "trade"), ("Allure", "https://www.allure.com", "consumer"),
    ("Zacks Investment Research", "https://www.zacks.com", "finance"), ("Reuters", "https://www.reuters.com", "finance"),
    ("Yahoo Finance", "https://finance.yahoo.com", "finance"), ("Zacks", "", "finance")])
def test_press_kind_splits_consumer_trade_from_wall_street(source, url, kind):
    from scanner import config
    from scanner.commerce import demand
    cfg = config.settings()
    fin = cfg["information_parity"]["outlets"]
    trade = cfg["commerce"]["demand"]["trade_press"]
    assert demand.press_kind({"source": source, "source_url": url}, fin, trade) == kind


def test_revenue_is_fetched_once_per_finalist(tmp_path):
    calls = []
    deps = fake_deps(revenue=lambda c, t, a: calls.append(1) or {"value": 1.6e8, "currency": "USD", "source": "SEC_VERIFIED"})
    r = run.scan([co("ZVIA", "WHOLESALE_ONLY")], deadline=1e9, deps=deps, now=NOW, state_path=tmp_path / "s.json",
                 ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    assert r["watch"][0]["revenue"]["band"] == "HIGH" and calls == [1]


def test_dashboard_shows_price_already_ran_up(budget, tmp_path):
    from scanner import dashboard
    r = _scan_hits(tmp_path, ["RUNUP"], {"RUNUP": RAN})
    c = dashboard.card(r["records"][0])
    assert (c["verdict"], c["reject_reason"], c["credit_saved"]) == ("REJECTED", "Price already ran up", False)
    assert [g["status"] for g in c["gates"]] == ["NOT_RUN", "PASS", "WATCH", "FAIL", "NOT_RUN"]
    assert "2/3 free sources agree" in c["gates"][1]["summary"] and "+40.0%" in c["gates"][3]["summary"]


def test_alert_names_the_trends_enrichment(tmp_path):
    r = run.scan([co("ZVIA", "WHOLESALE_ONLY")], deadline=1e9, deps=fake_deps(), now=NOW, state_path=tmp_path / "s.json",
                 ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    _, body = run.alert_text(r["alerts"][0])
    assert "Trends (enrichment): SIGNAL x4.0" in body


# ================================================================ upside-only price filter
def _series(move_pct, vol_mult=1.0):
    """81 daily closes: flat at 10 for the prior 60 days, then the last 30 days at 10*(1+move)."""
    hi = 10.0 * (1 + move_pct / 100)
    return [(TODAY - timedelta(days=i), 10.0 if i >= 30 else hi, 1000.0 if i >= 30 else 1000.0 * vol_mult)
            for i in range(80, -1, -1)]


@pytest.mark.parametrize("move,status", [
    (40.0, lag.FAIL), (15.1, lag.FAIL),          # ran up: rejected
    (15.0, lag.PASS), (0.0, lag.PASS),           # at or under +15%: passes
    (-15.1, lag.PASS), (-40.0, lag.PASS),        # pulled back: passes (was rejected when the rule was |move|)
])
def test_price_filter_is_upside_only(move, status):
    pv = lag.price_volume(_series(move), TODAY)
    m = lag.muted(pv, 15, 1.8)
    assert m["status"] == status
    if status == lag.FAIL:
        assert m["reason"] == f"price already ran up {pv['move_30d_pct']:+.1f}% in 30d"


@pytest.mark.parametrize("move", [0.0, -30.0, 10.0])
def test_volume_spike_still_rejects_whatever_the_price_did(move):
    m = lag.muted(lag.price_volume(_series(move, vol_mult=5.0), TODAY), 15, 1.8)
    assert m["status"] == lag.FAIL and m["reason"].startswith("volume 5.0x")


def test_pulled_back_stock_reaches_watch(budget, tmp_path):
    _, fake = budget
    r = _scan_hits(tmp_path, ["DIPPED"], {"DIPPED": _series(-40.0)},
                   layer_c=lambda c, cfg: {"status": social.CONFIRMED, "positive_authors": 6, "negative_authors": 0,
                                           "brand": "x", "sources": {}})
    rec = r["records"][0]
    assert [p["q"] for p in fake.serp] == ["DIPPED"]                    # enriched as a WATCH finalist
    assert rec["lag"]["status"] == lag.PASS
    assert rec["outcome"] == "WATCH"


def test_run_up_is_rejected_with_no_credit_even_with_quiet_volume(budget, tmp_path):
    _, fake = budget
    r = _scan_hits(tmp_path, ["RAN16"], {"RAN16": _series(16.0)})
    assert fake.serp == [] and r["records"][0]["outcome"].startswith("REJECTED_LAG: price already ran up +16.0%")
    assert r["records"][0].get("trends") is None


# ================================================================ commerce source status
def test_commerce_source_status_lists_the_six_live_sources():
    from scanner import dashboard
    fb = lambda pre, news, soc, st, hits: {"status": st, "prescreen": {"status": pre, "matched": []}, "term": "x", "geo": "US",
                                           "news": {"status": news, "outlets": 0}, "hits": hits,
                                           "sources": {"autocomplete": pre, "news": news, "social": soc}}
    recs = [
        {"ticker": "ZVIA", "channel": "SHOPIFY", "layer_a": {"status": "OK"}, "discovery": "DTC_STOCKOUT",
         "layer_c": {"status": "CONFIRMED", "sources": {"bluesky": "DATA_MISSING", "youtube": "ok"}},
         "earnings": {"status": "OK"}, "trends": {"status": "SIGNAL", "ratio": 3.0}},
        {"ticker": "COCO", "channel": "SHOPIFY", "layer_a": {"status": "INVENTORY_UNAVAILABLE", "reason": "bot_blocked (HTTP 429)"},
         "layer_b": fb("WEAK", "WEAK", "WEAK", "WEAK", []),
         "layer_c": {"status": "UNCONFIRMED", "sources": {"bluesky": "DATA_MISSING", "youtube": "NOT_RUN"}}},
        {"ticker": "ELF", "channel": "WHOLESALE_ONLY", "layer_b": fb("SIGNAL", "SIGNAL", "WEAK", "SIGNAL", ["autocomplete", "news"]),
         "layer_c": {"status": "UNCONFIRMED", "sources": {"bluesky": "DATA_MISSING", "youtube": "DATA_MISSING"}},
         "earnings": {"status": "OK"}, "trends": {"status": "SKIPPED", "reason": "serpapi: run cap of 3 reached"}},
        {"ticker": "GPRO", "channel": "WHOLESALE_ONLY", "layer_b": fb("DATA_MISSING", "DATA_MISSING", "DATA_MISSING", "DATA_MISSING", []),
         "layer_c": {"status": "DATA_MISSING", "sources": {"bluesky": "DATA_MISSING", "youtube": "NOT_RUN"}}},
    ]
    s = {x["source"]: x for x in dashboard.commerce_sources(recs)}
    assert list(s) == list(dashboard.SOURCES) and len(s) == 6
    assert s["Shopify DTC"]["status"] == "SIGNAL" and "COCO: bot_blocked (HTTP 429)" in s["Shopify DTC"]["note"]
    assert (s["Google Autocomplete"]["checked"], s["Google Autocomplete"]["answered"], s["Google Autocomplete"]["hits"]) == (3, 2, 1)
    assert (s["Google News RSS"]["checked"], s["Google News RSS"]["answered"], s["Google News RSS"]["hits"]) == (3, 2, 1)
    assert s["Bluesky / Reddit / YouTube"]["note"].startswith("Bluesky answered 0/4, Reddit fallback 0/0, YouTube 1/2")
    t = s["SerpApi Google Trends"]
    assert (t["layer"], t["checked"], t["hits"], t["status"]) == ("enrichment", 1, 1, "SIGNAL")
    assert "never blocks" in t["note"] and "1 not enriched (serpapi: run cap of 3 reached)" in t["note"]
    assert s["yfinance Earnings"]["status"] == "OK"


def test_source_status_when_nothing_reached_a_source():
    from scanner import dashboard
    only_skipped = [{"ticker": "X", "channel": "WHOLESALE_ONLY",
                     "layer_b": {"status": "SKIPPED", "prescreen": {"status": "SIGNAL"}, "trends": None,
                                 "reason": "dry run (no credits spent)"}}]
    s = {x["source"]: x for x in dashboard.commerce_sources(only_skipped)}
    assert s["SerpApi Google Trends"]["status"] == "SKIPPED" and "dry run" in s["SerpApi Google Trends"]["note"]
    assert s["Shopify DTC"]["status"] == "NOT_RUN" and s["yfinance Earnings"]["status"] == "NOT_RUN"


def test_trends_row_says_enrichment_even_with_no_watch_finalist():
    from scanner import dashboard
    rec = {"ticker": "A", "channel": "WHOLESALE_ONLY",
           "layer_b": {"status": "WEAK", "prescreen": {"status": "WEAK"}, "news": {"status": "WEAK"}, "hits": [],
                       "sources": {"autocomplete": "WEAK", "news": "WEAK", "social": "DATA_MISSING"}}}
    t = {x["source"]: x for x in dashboard.commerce_sources([rec])}["SerpApi Google Trends"]
    assert (t["layer"], t["status"], t["checked"]) == ("enrichment", "SKIPPED", 0) and "never blocks" in t["note"]



# ================================================================ SerpApi pacing: 1 at 11:00, 2 at 18:00
@pytest.mark.parametrize("hh,mm,cap", [
    (11, 0, 1), (11, 47, 1), (14, 59, 1),   # 11:00 run, even when GitHub starts it late
    (18, 0, 2), (18, 40, 2), (23, 59, 2),   # 18:00 run
    (3, 0, 1),                              # a manual run before 11:00 takes the morning cap
])
def test_run_cap_follows_the_scheduled_slot(hh, mm, cap):
    cfg = settings()["serpapi"]
    got, label = serpapi.cap_for(datetime(2026, 12, 6, hh, mm, tzinfo=timezone.utc), cfg)
    assert got == cap and label == ("18:00 UTC run" if cap == 2 else "11:00 UTC run")


def test_daily_split_keeps_the_month_inside_100_credits():
    caps = {int(h): int(c) for h, c in settings()["serpapi"]["run_caps_utc"].items()}
    assert caps == {11: 1, 18: 2}
    assert sum(caps.values()) * 31 <= settings()["serpapi"]["max_calls_per_month"]   # 93 <= 100


@pytest.mark.parametrize("hh,spent", [(11, 1), (18, 2)])
def test_run_spends_at_most_its_slot_cap(monkeypatch, tmp_path, hh, spent):
    monkeypatch.setattr(serpapi, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    fake = TrendsHTTP()
    monkeypatch.setattr(serpapi.http, "get", fake)
    serpapi.reset_run(datetime(2026, 12, 6, hh, 3, tzinfo=timezone.utc))
    try:
        out = [search.trends_check(co(t, "WHOLESALE_ONLY"), t, {}) for t in ("AAA", "BBB", "CCC")]
        assert [o["status"] for o in out].count(search.SKIPPED) == 3 - spent and len(fake.serp) == spent
        assert f"run cap of {spent} reached ({hh:02d}:00 UTC run)" in out[-1]["reason"]
    finally:
        serpapi.reset_run()


def test_thirty_one_days_of_two_runs_never_pass_100(monkeypatch, tmp_path):
    monkeypatch.setattr(serpapi, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    fake = TrendsHTTP()
    monkeypatch.setattr(serpapi.http, "get", fake)
    monkeypatch.setattr(serpapi, "_month", lambda: "2027-01")
    monkeypatch.setattr(serpapi.state, "month_key", lambda *a, **k: "2027-01")
    try:
        for day in range(1, 32):
            for hh in (11, 18):
                serpapi.reset_run(datetime(2027, 1, day, hh, 5, tzinfo=timezone.utc))
                for t in ("AAA", "BBB", "CCC", "DDD"):   # more WATCH finalists than credits every run
                    search.trends_check(co(t, "WHOLESALE_ONLY"), t, {})
        assert len(fake.serp) == 93 and serpapi.usage()["calls"] == 93   # day 31 still enriched
    finally:
        serpapi.reset_run()


# ================================================================ Bluesky (authenticated) -> Reddit fallback
class SocialHTTP:
    """Fake get/post for Bluesky (PDS) and Reddit; records every call."""
    def __init__(self, bsky=200, reddit=200, session=200):
        self.codes = {"bsky": bsky, "reddit": reddit, "session": session}
        self.calls = []

    def _resp(self, code, body):
        r = FakeResp(code, json.dumps(body))
        if code >= 400:
            import requests
            err = requests.HTTPError(f"{code}")
            err.response = r
            raise err
        return r

    def post(self, url, json=None, **kw):
        self.calls.append(("post", url, json))
        return self._resp(self.codes["session"], {"accessJwt": "jwt-abc", "did": "did:plc:me"})

    def get(self, url, params=None, headers=None, **kw):
        self.calls.append(("get", url, dict(headers or {})))
        if "searchPosts" in url:
            posts = [{"author": {"did": f"did:{i}"}, "record": {"text": "Zevia sold out everywhere, finally got one"}}
                     for i in range(6)]
            return self._resp(self.codes["bsky"], {"posts": posts})
        if "reddit.com" in url:
            kids = [{"data": {"author": f"u{i}", "title": "Zevia restock?", "selftext": "where to buy Zevia"}}
                    for i in range(5)] + [{"data": {"author": "[deleted]", "title": "Zevia sold out"}}]
            return self._resp(self.codes["reddit"], {"data": {"children": kids}})
        return self._resp(404, {})


@pytest.fixture
def fresh_social():
    social.reset_run()
    yield
    social.reset_run()


ZEVIA = {"ticker": "ZVIA", "name": "Zevia", "brands": ["Zevia"]}


def test_bluesky_authenticates_once_then_searches_with_the_token(monkeypatch, fresh_social):
    monkeypatch.setenv("BLUESKY_HANDLE", "me.bsky.social")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "app-pass-1234")
    h = SocialHTTP()
    a = social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    b = social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    posts = [c for c in h.calls if c[0] == "post"]
    assert len(posts) == 1 and posts[0][1] == social.BSKY_SESSION                    # one session per run
    assert posts[0][2] == {"identifier": "me.bsky.social", "password": "app-pass-1234"}
    searches = [c for c in h.calls if c[0] == "get" and "searchPosts" in c[1]]
    assert len(searches) == 2 and all(c[1] == social.BSKY_SEARCH for c in searches)
    assert all(c[2]["Authorization"] == "Bearer jwt-abc" for c in searches)
    assert not any("reddit.com" in c[1] for c in h.calls)                            # no fallback needed
    assert a["status"] == social.CONFIRMED and a["sources"] == {"bluesky": "ok", "reddit": "NOT_RUN", "youtube": "NOT_RUN"}
    assert b["positive_authors"] == 6


def test_missing_bluesky_credentials_fall_back_to_reddit(monkeypatch, fresh_social):
    monkeypatch.delenv("BLUESKY_HANDLE", raising=False)
    monkeypatch.delenv("BLUESKY_APP_PASSWORD", raising=False)
    h = SocialHTTP()
    out = social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    assert not any(c[0] == "post" or "bsky" in c[1] for c in h.calls)             # Bluesky never called
    reddit_calls = [c for c in h.calls if "reddit.com/search.json" in c[1]]
    assert len(reddit_calls) == 1 and reddit_calls[0][2]["User-Agent"] == http.BOT_UA
    assert out["sources"] == {"bluesky": "DATA_MISSING", "reddit": "ok", "youtube": "NOT_RUN"}
    assert out["status"] == social.CONFIRMED and out["positive_authors"] == 5      # [deleted] not counted
    assert "no BLUESKY_HANDLE" in out["why"]["bluesky"]


def test_reddit_query_is_last_week_newest_first(monkeypatch, fresh_social):
    monkeypatch.delenv("BLUESKY_HANDLE", raising=False)
    seen = []
    def get(url, params=None, headers=None, **kw):
        seen.append((url, params))
        return FakeResp(200, json.dumps({"data": {"children": []}}))
    social.layer_c(ZEVIA, {"youtube": False}, get=get)
    assert seen == [(social.REDDIT, {"q": '"Zevia"', "t": "week", "sort": "new", "limit": 100, "raw_json": 1})]


@pytest.mark.parametrize("where", ["session", "bsky"])
def test_bluesky_403_falls_back_to_reddit_and_stays_off_for_the_run(monkeypatch, fresh_social, where):
    monkeypatch.setenv("BLUESKY_HANDLE", "me.bsky.social")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "app-pass-1234")
    h = SocialHTTP(**{where: 403})
    first = social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    second = social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    for out in (first, second):
        assert out["sources"]["bluesky"] == "DATA_MISSING" and out["sources"]["reddit"] == "ok"
        assert "403" in out["why"]["bluesky"]
    bsky_calls = [c for c in h.calls if c[0] == "post" or "searchPosts" in c[1]]
    assert len(bsky_calls) == (1 if where == "session" else 2)   # 403 -> not asked again this run
    assert len([c for c in h.calls if "reddit.com" in c[1]]) == 2
    assert "app-pass-1234" not in json.dumps([first, second])     # the password is never echoed


def test_reddit_403_is_data_missing_and_not_retried_this_run(monkeypatch, fresh_social):
    monkeypatch.delenv("BLUESKY_HANDLE", raising=False)
    h = SocialHTTP(reddit=403)
    outs = [social.layer_c({**ZEVIA, "ticker": t}, {"youtube": False}, get=h.get, post=h.post) for t in "ABC"]
    assert len([c for c in h.calls if "reddit.com" in c[1]]) == 1                 # circuit breaker
    assert all(o["status"] == social.DATA_MISSING and o["sources"]["reddit"] == "DATA_MISSING" for o in outs)
    assert "not retried this run" in outs[-1]["why"]["reddit"]
    social.reset_run()                                                            # next run tries again
    social.layer_c(ZEVIA, {"youtube": False}, get=h.get, post=h.post)
    assert len([c for c in h.calls if "reddit.com" in c[1]]) == 2


def test_reddit_counts_as_the_social_vote_in_layer_b(monkeypatch, fresh_social):
    """No Bluesky credentials: autocomplete + Reddit buyers agree -> 2 of 3 -> discovery."""
    from scanner.commerce import demand
    monkeypatch.delenv("BLUESKY_HANDLE", raising=False)
    h = SocialHTTP()
    pre = lambda c, cfg: {"status": "SIGNAL", "term": "Zevia", "geo": "US", "prescreen": {"status": "SIGNAL", "matched": ["zevia restock"]}}
    ev = demand.evaluate(ZEVIA, {}, {}, prescreen=pre, news_fn=lambda *a: dict(NEWS_WEAK),
                         social_fn=lambda c, cfg: social.layer_c(c, cfg, get=h.get, post=h.post))
    assert ev["layer_b"]["hits"] == ["autocomplete", "social"] and ev["layer_b"]["status"] == "SIGNAL"


# ================================================================ cleanup: freebies, navigational autocomplete, removed tickers
def _prod(handle, prices, available=False, **kw):
    return {"handle": handle, "title": handle.title(), "updated_at": "2026-12-05T10:00:00Z",
            "variants": [{"id": f"{handle}-{i}", "title": f"v{i}", "available": available, "price": p,
                          "compare_at": None, "updated_at": "2026-12-05T10:00:00Z"} for i, p in enumerate(prices)], **kw}


def test_free_variants_never_count_as_a_stockout():
    """A $0.00 / £0.00 gift-with-purchase sold out for 2+ runs is not demand."""
    products = [_prod("free-gift", [0.0]), _prod("free-sample", [0.0, 0.0]), _prod("no-price", [None]),
                _prod("cherry-lime", [6.99])]
    events, st = shopify.detect(products, {}, TODAY, min_runs=1)
    assert [e["handle"] for e in events] == ["cherry-lime"]
    assert set(st["products"]) == {"cherry-lime"}
    events2, _ = shopify.detect(products, st, TODAY + timedelta(days=1), min_runs=2)
    assert [e["handle"] for e in events2] == ["cherry-lime"] and events2[0]["price"] == 6.99


def test_free_variant_of_a_paid_product_is_ignored_not_counted():
    """A free variant beside priced ones: the product's stockout is judged on its priced variants."""
    in_stock_paid = {"id": "p-paid", "title": "full", "available": True, "price": 12.0, "compare_at": None}
    mixed = _prod("palette", [0.0])
    mixed["variants"].append(in_stock_paid)
    events, st = shopify.detect([mixed], {}, TODAY, min_runs=1)
    assert events == [] and st["products"] == {}                       # paid variant still in stock
    hero_free = _prod("hero", [0.0, 15.0])                              # hero product: free variant out, paid out
    events, st = shopify.detect([hero_free], {}, TODAY, hero_handles=["hero"], min_runs=1)
    assert [e["price"] for e in events] == [15.0]


def test_layer_a_skips_free_items_end_to_end(monkeypatch):
    body = json.dumps({"products": [{"handle": "gift", "title": "Free Gift", "updated_at": "2026-12-05T10:00:00Z",
                                     "variants": [{"id": 1, "title": "Default", "available": False, "price": "0.00",
                                                   "updated_at": "2026-12-05T10:00:00Z"}]}]})
    monkeypatch.setattr(shopify.http, "session", lambda: FakeSession([FakeResp(200, body), FakeResp(200, '{"products": []}')]))
    prev = {"products": {"gift": {"first_out": "2026-12-05", "runs": 1, "price": 0.0, "title": "Free Gift"}}}
    a = shopify.layer_a(co(), prev, TODAY, {"max_pages": 10, "min_runs_out": 2}, sleep=lambda s: None)
    assert a["status"] == "OK" and a["events"] == [] and a["state"]["products"] == {}


@pytest.mark.parametrize("suggestion", [
    "zevia near me", "zevia store locator", "zevia hours", "zevia locations", "zevia jobs", "zevia careers",
    "zevia restock near me", "Zevia Store Hours", "zevia sold out near me",
])
def test_navigational_autocomplete_is_ignored(suggestion):
    assert search.navigational(suggestion)
    out = search.prescreen("Zevia", [suggestion])
    assert out["status"] == "WEAK" and out["matched"] == [] and out["ignored"] == 1


@pytest.mark.parametrize("suggestion", ["zevia restock", "zevia sold out", "zevia where to buy", "zevia dupe",
                                        "zevia hourglass flavor restock"])
def test_real_demand_completions_still_count(suggestion):
    assert not search.navigational(suggestion)          # "hourglass" is not "hours"
    assert search.prescreen("Zevia", [suggestion])["status"] == "SIGNAL"


def test_near_me_is_no_longer_a_demand_term():
    assert "near me" not in search.DEMAND_TERMS
    out = search.prescreen("Warby Parker", ["warby parker near me", "warby parker hours", "warby parker careers"])
    assert out == {"status": "WEAK", "matched": [], "ignored": 3}


def test_removed_ticker_state_is_pruned_on_the_next_scan(tmp_path):
    sp = tmp_path / "s.json"
    state.save({"watch": {"REVB.L": {"first_seen": "2026-12-06", "last_seen": "2026-12-06", "layer": "DTC_STOCKOUT",
                                     "detail": "x", "alerted_at": None},
                          "ZVIA": {"first_seen": "2026-12-06", "last_seen": "2026-12-06", "layer": "DTC_STOCKOUT",
                                   "detail": "y", "alerted_at": None}},
                "shopify": {"REVB.L": {"products": {"a": {"runs": 2}}}, "ZVIA": {"products": {}}},
                "trends_checked": {"REVB.L": "2026-12-06"}}, sp)
    r = run.scan([co("ZVIA", "WHOLESALE_ONLY")], deadline=1e9, deps=fake_deps(layer_c=UNC), now=NOW, state_path=sp,
                 ledger_paths=(tmp_path / "l.csv", tmp_path / "l.jsonl"))
    st = json.loads(sp.read_text())
    assert "REVB.L" in r["pruned"]
    assert "REVB.L" not in st["watch"] and "REVB.L" not in st["shopify"] and "REVB.L" not in st.get("trends_checked", {})
    assert "ZVIA" in st["watch"]


def test_repo_state_has_no_revb_watch_or_streaks():
    st = json.loads((Path(__file__).resolve().parent.parent / "data/state.json").read_text(encoding="utf-8"))
    assert all("REVB.L" not in (st.get(k) or {}) for k in ("watch", "shopify", "trends_checked"))


# ---------------------------------------------------------------- consumer / trade press vs Wall Street press

def _item(title, source, url=""):
    return {"title": title, "source": source, "source_url": url}


FIN = settings()["information_parity"]["outlets"]


def test_consumer_and_trade_press_confirm_demand_but_wall_street_press_never_does():
    from scanner.commerce import demand
    trade = [_item("Zevia sells out at Tesco", "Retail Gazette", "https://www.retailgazette.co.uk"),
             _item("Zevia flying off shelves", "The Grocer", "https://www.thegrocer.co.uk")]
    wall_st = [_item("Zevia stock jumps as cans sold out", "Bloomberg", "https://www.bloomberg.com"),
               _item("Zevia stock jumps as cans sold out", "Bloomberg.com", ""),               # syndicated copy
               _item("Zevia shares: soda selling out fast", "Reuters", ""),                    # publisher name only
               _item("Is Zevia stock a buy after viral sell-out?", "The Motley Fool", "https://www.fool.com"),
               _item("Zevia restock frenzy", "Yahoo Finance", "https://finance.yahoo.com")]
    v = demand.news_verdict(trade, "Zevia", finance_outlets=FIN)
    assert (v["status"], v["outlets"], v["trade"], v["consumer"], v["finance_stories"]) == ("SIGNAL", 2, 2, 0, 0)
    # five Wall Street demand headlines (four distinct stories) + one trade outlet: still only ONE demand publisher
    v = demand.news_verdict(trade[:1] + wall_st, "Zevia", finance_outlets=FIN)
    assert (v["status"], v["outlets"], v["finance_stories"]) == ("WEAK", 1, 4)
    assert v["headlines"] == ["Zevia sells out at Tesco"] and "[Bloomberg]" in v["finance_headlines"][0]
    # a lifestyle / viral site that is on neither list counts as consumer press
    v = demand.news_verdict(trade[:1] + [_item("Zevia is trending on TikTok", "BuzzFeed", "https://www.buzzfeed.com")],
                            "Zevia", finance_outlets=FIN)
    assert (v["status"], v["trade"], v["consumer"]) == ("SIGNAL", 1, 1)
    assert demand.press_kind(_item("x", "Barron's"), FIN) == demand.FINANCE
    assert demand.press_kind(_item("x", "FoodBev Media", "https://www.foodbev.com"), FIN) == demand.TRADE
    assert demand.press_kind(_item("x", "TechCrunch", "https://techcrunch.com"), FIN) == demand.TRADE


@pytest.mark.parametrize("title", ["Zevia sold out nationwide", "Zevia selling out", "Zevia restock date",
                                   "Zevia back in stock", "Zevia flying off shelves", "Zevia waitlist hits 10k",
                                   "Zevia shortage", "Zevia goes viral", "Zevia trending on TikTok",
                                   "Zevia posts record sales"])
def test_broadened_demand_keywords(title):
    from scanner.commerce import demand
    assert demand.classify_headline(title, "Zevia") == "pos"


def test_news_demand_queries_company_and_brand_terms_7d_in_the_tickers_geo():
    from scanner.commerce import demand
    calls = []
    hits = [_item("Stanley Quencher sold out again", "Retail Gazette", "https://www.retailgazette.co.uk"),
            _item("PMI's Quencher restock frenzy", "Today", "https://www.today.com"),
            _item("Pacific Market stock soars on Quencher craze", "CNBC", "https://www.cnbc.com")]

    def search_fn(q, days, geo):
        calls.append((q, days, geo))
        return hits
    company = {"ticker": "PMI.L", "name": "Pacific Market International plc", "brands": ["Stanley", "Quencher"]}
    v = demand.news_demand(company, "Stanley Quencher", "GB", {"news_days": 7}, search_fn=search_fn,
                           finance_outlets=FIN)
    (q, days, geo), = calls
    assert (days, geo) == (7, "GB")
    assert q.startswith('("Stanley Quencher" OR "Pacific Market International" OR "Stanley" OR "Quencher") (')
    for w in ("sold out", '"selling out"', "restock", '"back in stock"', '"flying off shelves"', "waitlist",
              "shortage", "viral", "trending", '"record sales"'):
        assert w in q
    assert v["terms"] == ["Stanley Quencher", "Pacific Market International", "Stanley", "Quencher"]
    assert (v["status"], v["outlets"], v["finance_stories"]) == ("SIGNAL", 2, 1)      # brand-only headline counts
    assert demand.short_name("The Vita Coco Company, Inc.") == "The Vita Coco"


def test_wall_street_lag_gate_uses_company_and_brand_terms_30d_and_fails_at_two_finance_stories():
    calls = []
    company = co("PMI.L", "WHOLESALE_ONLY", name="Pacific Market International plc", brands=["Stanley"])
    one = [_item("Stanley cup maker's shares surge", "Reuters", ""),                                 # name only
           _item("Stanley cup maker's shares surge", "Reuters", ""),                                 # same story
           _item("Stanley cups sold out everywhere", "Retail Gazette", "https://www.retailgazette.co.uk"),
           _item("Stanley stock chatter on TikTok", "BuzzFeed", "https://www.buzzfeed.com")]          # consumer press
    two = one + [_item("Is Pacific Market stock a buy?", "The Motley Fool", "https://www.fool.com")]

    def search(items):
        return lambda q, days, geo: calls.append((q, days, geo)) or items
    r = lag.thin_news(company, FIN, 1, search=search(one))
    assert (r["status"], r["stories"]) == ("PASS", 1)            # consumer / trade press never counts here
    assert calls[0] == ('("Pacific Market International" OR "Stanley") (stock OR shares OR investors)', 30, "GB")
    r = lag.thin_news(company, FIN, 1, search=search(two))
    assert (r["status"], r["stories"], r["reason"]) == ("FAIL", 2, "2 mainstream finance stories in 30d")
    r = lag.thin_news(co("ZVIA", "WHOLESALE_ONLY", name="Zevia PBC", brands=["Zevia"]), FIN, 1, search=search([]))
    assert calls[-1] == ('("Zevia PBC" OR "Zevia") (stock OR shares OR investors)', 30, "US") and r["status"] == "PASS"
    assert lag.thin_news(company, FIN, 1, search=lambda q, days, geo: None)["status"] == "DATA_MISSING"
