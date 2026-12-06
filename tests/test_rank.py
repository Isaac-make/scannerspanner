"""Offline tests for the tag ranker, DATA_MISSING accounting, partial exits and timeout bounds."""
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

from scanner import http, rank, tags
from scanner.config import settings
from scanner.monitor import (EXIT_T48, POST, PRE, STOP_LOSS, STOP_WARN, TRIM, migrate_state, position_rules,
                             weak_revenue)
from scanner.notify import ranked_to_alert
from scanner.sources import fundcache, ratelimit
from scanner.verify import PROVISIONAL, earnings_check

TODAY = date(2026, 12, 5)  # a Saturday
W = settings()["rank"]["weights"]
EXIT = settings()["exit"]


def weekly(values_by_week_start: dict[date, float]):
    return sorted(values_by_week_start.items())


def five_years(level: float = 10.0, recent: float | None = None, recent_weeks: int = 4, bump_years: float = 0.0):
    """Weekly points (Sunday starts) for ~5 years ending with the in-progress week of TODAY."""
    last_sunday = TODAY - timedelta(days=(TODAY.weekday() + 1) % 7)  # 2026-11-29
    pts = {}
    for i in range(260):
        d = last_sunday - timedelta(weeks=i)
        pts[d] = level
    if recent is not None:
        complete = sorted(d for d in pts if d + timedelta(days=6) < TODAY)
        for d in complete[-recent_weeks:]:
            pts[d] = recent
    pts[last_sunday] = 0.0  # the in-progress week always reads low
    return weekly(pts)


# ---------------------------------------------------------------- seasonal baseline math
def test_incomplete_current_week_is_dropped():
    s = five_years()
    kept = rank.drop_incomplete_weeks(s, TODAY)
    assert s[-1][0] == date(2026, 11, 29) and kept[-1][0] == date(2026, 11, 22)
    assert all(d + timedelta(days=6) < TODAY for d, _ in kept)


def test_seasonal_ratio_against_prior_years():
    m = rank.seasonal_comparison(five_years(level=10, recent=40), TODAY, recent_weeks=4, years=4)
    assert m["ok"] and m["years_used"] == 4
    assert m["recent_avg"] == 40 and m["seasonal_baseline"] == 10 and m["ratio"] == 4.0
    assert m["weeks"] == ["2026-11-01", "2026-11-22"]


def test_seasonal_bump_is_not_an_anomaly():
    """Same spike in the same weeks every year -> ratio 1 (it's seasonal)."""
    s = dict(five_years(level=10))
    for y in range(0, 5):
        for w in range(4):
            d = date(2026, 11, 22) - timedelta(weeks=w) - timedelta(days=364 * y)
            if d in s:
                s[d] = 40.0
    m = rank.seasonal_comparison(sorted(s.items()), TODAY, 4, 4)
    assert m["ratio"] == 1.0 and m["yoy_ratio"] == 1.0


def test_seasonal_years_weighted_equally_and_baseline_floored():
    s = dict(five_years(level=0.0, recent=3))
    m = rank.seasonal_comparison(sorted(s.items()), TODAY, 4, 4)
    assert m["seasonal_baseline"] == 0.5 and m["ratio"] == 6.0  # 0 baseline floored at 0.5


def test_seasonal_needs_a_year_of_history():
    short = [(d, v) for d, v in five_years() if d > TODAY - timedelta(days=200)]
    m = rank.seasonal_comparison(short, TODAY, 4, 4)
    assert not m["ok"] and "complete weeks" in m["reason"]


def test_ratio_score_scale():
    assert rank.ratio_score(1.0) == 0 and rank.ratio_score(0.5) == 0
    assert rank.ratio_score(8.0) == 1.0 and rank.ratio_score(20) == 1.0
    assert rank.ratio_score(2.0) == pytest.approx(1 / 3, abs=1e-3)


# ---------------------------------------------------------------- DATA_MISSING accounting
def test_search_missing_is_not_weak():
    missing = rank.search_source({"US": {"ok": False, "status": rank.DATA_MISSING, "reason": "rate_limited"},
                                  "GB": {"ok": False, "status": rank.DATA_MISSING, "reason": "request_failed"}})
    weak = rank.search_source({"US": {"ok": True, "ratio": 1.1}, "GB": {"ok": False, "reason": "rate_limited"}})
    assert missing["status"] == rank.DATA_MISSING and missing["score"] is None
    assert "rate_limited" in missing["reason"] and "request_failed" in missing["reason"]
    assert weak["status"] == rank.WEAK and weak["best_geo"] == "US"


def _sources(**over):
    base = {s: rank.missing("not_configured") for s in rank.SOURCES}
    base.update(over)
    return base


def test_missing_components_score_zero_but_lower_coverage():
    all_missing = rank.combine(_sources(), W)
    assert all_missing["score"] == 0 and all_missing["coverage"] == 0
    assert all(c["status"] == rank.DATA_MISSING for c in all_missing["components"].values())

    weak_everywhere = rank.combine({s: rank.graded(0.0) for s in rank.SOURCES}, W)
    assert weak_everywhere["score"] == 0 and weak_everywhere["coverage"] == 1.0
    assert all(c["status"] == rank.WEAK for c in weak_everywhere["components"].values())


def test_social_uses_whichever_source_has_data():
    r = rank.combine(_sources(google_trends=rank.graded(1.0), reddit=rank.graded(0.8)), W)
    assert r["components"]["social"]["score"] == 0.8
    assert r["score"] == pytest.approx(W["search"] + W["social"] * 0.8, abs=0.1)
    assert r["coverage"] == pytest.approx((W["search"] + W["social"]) / 100)


def test_consensus_lag_scaled_by_demand():
    silent = rank.consensus_source({"mainstream_stories": 0, "analyst_notes": []})
    dead = rank.combine(_sources(google_trends=rank.graded(0.0), finance_press=silent), W)
    hot = rank.combine(_sources(google_trends=rank.graded(1.0), finance_press=silent), W)
    assert dead["score"] == 0  # silence about a tag nobody searches earns nothing
    assert hot["score"] == W["search"] + W["consensus"]
    assert rank.consensus_source({"mainstream_stories": 1, "analyst_notes": [{"x": 1}]})["score"] == 0
    assert rank.consensus_source(None)["status"] == rank.DATA_MISSING


def test_tally_counts_each_status_per_source():
    results = [
        {"sources": _sources(google_trends=rank.graded(0.9), reddit=rank.graded(0.1))},
        {"sources": _sources(google_trends=rank.missing("rate_limited"))},
        {"sources": {**_sources(), "youtube": rank.source(rank.NOT_CHECKED, None, "time_budget")}},
    ]
    t = rank.tally(results)
    assert t["google_trends"]["SIGNAL"] == 1 and t["google_trends"]["DATA_MISSING"] == 2
    assert t["google_trends"]["missing_reasons"] == {"rate_limited": 1, "not_configured": 1}
    assert t["reddit"]["WEAK"] == 1 and t["reddit"]["DATA_MISSING"] == 2
    assert t["youtube"]["NOT_CHECKED"] == 1 and t["youtube"]["DATA_MISSING"] == 2
    assert all(sum(v for k, v in c.items() if k in rank.STATUSES) == 3 for c in t.values())


def test_stage2_checks_missing_search_before_weak():
    def r(tag, src):
        return {"tag": tag, "sources": {"google_trends": src}}
    order = rank.stage2_order([r("weak", rank.graded(0.2)), r("missing", rank.missing("rate_limited")),
                               r("hot", rank.graded(0.9)), r("warm", rank.graded(0.6))])
    assert [x["tag"] for x in order] == ["hot", "warm", "missing", "weak"]


def test_rank_orders_by_score_then_coverage():
    rows = [{"tag": "a", "score": 50, "coverage": 0.4}, {"tag": "b", "score": 50, "coverage": 0.9},
            {"tag": "c", "score": 80, "coverage": 0.2}]
    top = rank.rank(rows, 2)
    assert [x["tag"] for x in top] == ["c", "b"] and top[0]["rank"] == 1


def test_late_flag_and_price_move():
    closes = [(TODAY - timedelta(days=d), 10.0 if d >= 30 else 14.0) for d in range(0, 60)]
    mv = rank.pct_move(closes, TODAY, 30)
    assert mv == 40.0 and rank.late_flag(mv, 30) and not rank.late_flag(25.0, 30)
    assert rank.pct_move(closes[:5], TODAY, 30) is None and not rank.late_flag(None, 30)
    assert ranked_to_alert([{"score": 90, "flags": ["LATE"]}, {"score": 75, "flags": []},
                            {"score": 60, "flags": []}, {"score": 95, "flags": ["NO_PRICE_DATA"]}], 70)         == [{"score": 75, "flags": []}]


def test_trends_breaker_opens_after_limit():
    b = rank.Breaker(2)
    b.trip()
    assert not b.open
    b.trip()
    assert b.open


# ---------------------------------------------------------------- tags.yaml
def test_tags_seed_from_universe_without_demand_claims():
    cos = [{"ticker": "aaa", "relationship": "owner", "brands": ["A"], "products": [{"name": "Widget", "msrp": 9}]},
           {"ticker": "BBB", "relationship": "owner", "brands": ["B1", "B2", "B3", "B4"], "products": []}]
    seeded = tags.seed_from_universe(cos)
    assert [t["tag"] for t in seeded] == ["Widget", "B1", "B2", "B3", "B4"]
    assert seeded[0]["tickers"] == [{"ticker": "AAA", "role": "owner", "exposure": "high", "exposure_basis": "brand_count"}]
    assert seeded[1]["tickers"][0]["exposure"] == "diluted" and seeded[0]["msrp"] == 9
    assert not tags.validate(seeded)
    assert all(set(t) <= {"tag", "type", "tickers", "msrp", "retailer_urls", "asin_us", "asin_uk"} for t in seeded)


def test_tags_file_is_valid_and_primary_ticker():
    entries = tags.load()
    assert entries and not tags.validate(entries)
    assert tags.validate([{"tag": "x", "type": "fad", "tickers": [{"ticker": "Z", "role": "owner", "exposure": "huge"}]}])
    e = {"tickers": [{"ticker": "D", "role": "owner", "exposure": "diluted"},
                     {"ticker": "H", "role": "supplier", "exposure": "high"}]}
    assert tags.primary_ticker(e)["ticker"] == "H"


# ---------------------------------------------------------------- partial exits / stops
def test_trim_half_once_and_keep_remaining_state():
    ev, st = position_rules(41.0, None, False, {"remaining": 1.0}, EXIT)
    assert [e[0] for e in ev] == [TRIM] and st["remaining"] == 0.5 and st["trimmed"]
    ev2, st2 = position_rules(55.0, None, False, st, EXIT)
    assert ev2 == [] and st2["remaining"] == 0.5  # no second trim
    held = {"remaining": 1.0}
    position_rules(45.0, None, False, held, EXIT)
    assert held == {"remaining": 1.0}  # input state is never mutated


def test_stop_alerts_between_minus_15_and_minus_20():
    assert position_rules(-14.9, None, False, {}, EXIT)[0] == []
    assert position_rules(-15.0, None, False, {}, EXIT)[0][0][0] == STOP_WARN
    assert position_rules(-19.9, None, False, {}, EXIT)[0][0][0] == STOP_WARN
    ev, _ = position_rules(-20.0, None, False, {"remaining": 0.5, "trimmed": True}, EXIT)
    assert ev[0][0] == STOP_LOSS and "50%" in ev[0][2]


def test_t48_full_exit_only_for_weak_revenue_turnarounds():
    assert position_rules(5.0, 2, True, {}, EXIT)[0][0][0] == EXIT_T48
    assert position_rules(5.0, 1, False, {}, EXIT)[0][0][0] == PRE
    assert position_rules(5.0, 0, True, {}, EXIT)[0][0][0] == POST
    assert position_rules(5.0, 5, True, {}, EXIT)[0] == []
    assert weak_revenue({"thesis": "turnaround"}, 12.0) and weak_revenue({}, -3.0) and weak_revenue({}, 0.0)
    assert not weak_revenue({}, 4.0) and not weak_revenue({}, None)


def test_old_monitor_state_migrates():
    assert migrate_state({"parity": "2026-11-01"}) == {"events": {"parity": "2026-11-01"},
                                                       "position": {"remaining": 1.0}}
    new = {"events": {}, "position": {"remaining": 0.5, "trimmed": True}}
    assert migrate_state(new) is new


# ---------------------------------------------------------------- verifier
@pytest.mark.parametrize("days,flag", [(14, PROVISIONAL), (10, PROVISIONAL), (18, PROVISIONAL), (9, None),
                                       (19, None), (45, None)])
def test_provisional_earnings_flag_near_14_days(days, flag):
    e = earnings_check(TODAY + timedelta(days=days), TODAY, 14, 4)
    assert e["days"] == days and e["flag"] == flag
    assert earnings_check(TODAY + timedelta(days=14), TODAY, 14, 4, source="ir_page")["flag"] is None
    assert earnings_check(None, TODAY)["flag"] is None


# ---------------------------------------------------------------- weekly fundamentals cache
def test_fundamentals_cache_weekly(tmp_path):
    path = tmp_path / "f.json"
    calls = []

    def fetch(t):
        calls.append(t)
        return {"name": "Co", "market_cap": 1e9, "revenue_yoy_pct": 5.0}

    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    assert fundcache.get("abc", now=now, days=7, fetch=fetch, path=path)["cache"] == "refreshed"
    assert fundcache.get("ABC", now=now + timedelta(days=6), days=7, fetch=fetch, path=path)["cache"] == "hit"
    assert calls == ["ABC"]
    assert fundcache.get("ABC", now=now + timedelta(days=8), days=7, fetch=fetch, path=path)["cache"] == "refreshed"
    assert calls == ["ABC", "ABC"]

    def broken(t):
        raise RuntimeError("down")
    stale = fundcache.get("ABC", now=now + timedelta(days=30), days=7, fetch=broken, path=path)
    assert stale["cache"] == "stale" and stale["name"] == "Co"
    assert fundcache.get("NEW", now=now, days=7, fetch=broken, path=path) is None


# ---------------------------------------------------------------- timeout / retry bounds
def test_timeouts_are_clamped():
    assert http.bounded_timeout(None) == (http.CONNECT_TIMEOUT, http.DEFAULT_READ_TIMEOUT)
    assert http.bounded_timeout(60) == (http.CONNECT_TIMEOUT, http.MAX_READ_TIMEOUT)
    assert http.bounded_timeout((30, 90)) == (http.CONNECT_TIMEOUT, http.MAX_READ_TIMEOUT)
    assert http.bounded_timeout((2, 3)) == (2.0, 3.0)


def test_session_applies_bounded_timeout(monkeypatch):
    seen = {}

    def fake_request(self, method, url, **kw):
        seen.update(kw)
        return None
    monkeypatch.setattr(requests.Session, "request", fake_request)
    http.BoundedSession().get("https://example.invalid", timeout=120)
    assert seen["timeout"] == (http.CONNECT_TIMEOUT, http.MAX_READ_TIMEOUT)


def test_transport_retries_are_bounded():
    r = http.make_retry()
    assert r.total == http.RETRY_TOTAL <= 2
    assert 429 not in r.status_forcelist  # 429s go to ratelimit.with_backoff, once
    assert r.respect_retry_after_header is False  # a server can't make us sleep for an hour
    assert http.worst_case_seconds() <= 80


def test_backoff_total_wait_is_capped(monkeypatch):
    slept, calls = [], []
    monkeypatch.setattr(ratelimit.time, "sleep", lambda s: slept.append(s))

    def always_429():
        calls.append(1)
        raise Exception("429 Too Many Requests")
    with pytest.raises(ratelimit.RateLimited):
        ratelimit.with_backoff("test", always_429, attempts=10, base=50, max_wait=1000)
    assert len(calls) <= ratelimit.MAX_ATTEMPTS
    assert sum(slept) <= ratelimit.MAX_TOTAL_WAIT
    assert all(s <= ratelimit.MAX_DELAY * 1.3 for s in slept)


def test_backoff_does_not_retry_other_errors(monkeypatch):
    monkeypatch.setattr(ratelimit.time, "sleep", lambda s: None)
    calls = []

    def boom():
        calls.append(1)
        raise ValueError("bad payload")
    with pytest.raises(ValueError):
        ratelimit.with_backoff("test", boom)
    assert calls == [1]


def test_daily_budget_fits_under_twelve_minutes():
    rc, rt = settings()["rank"], settings()["runtime"]
    assert rc["stage1_budget_minutes"] <= rc["soft_budget_minutes"] <= 10 < 12 <= rt["max_minutes"]


def test_t48_exit_for_micro_caps_under_100m():
    from scanner.monitor import t48_reasons
    assert t48_reasons({}, 12.0, 60e6, EXIT) == ["micro-cap under $100M (dilution risk)"]
    assert t48_reasons({}, 12.0, 100e6, EXIT) == []  # at the line: not a micro-cap
    assert t48_reasons({}, 12.0, None, EXIT) == []  # unknown cap never forces an exit
    assert len(t48_reasons({"thesis": "turnaround"}, -5.0, 50e6, EXIT)) == 2
    ev, _ = position_rules(3.0, 2, True, {}, EXIT, t48_reason="micro-cap under $100M (dilution risk)")
    assert ev[0][0] == EXIT_T48 and "micro-cap" in ev[0][2]


def test_rotation_resumes_by_tag_name_then_offset():
    ents = [{"tag": n} for n in ("a", "b", "c", "d")]
    assert rank.resume_offset({}, ents) == 0
    assert rank.resume_offset({"offset": 2}, ents) == 2
    assert rank.resume_offset({"offset": 2, "next_tag": "D"}, ents) == 3  # name wins over a stale index
    assert rank.resume_offset({"offset": 6, "next_tag": "gone"}, ents) == 2  # removed tag -> offset fallback
    assert rank.next_state(ents, 2, 3) == {"offset": 1, "next_tag": "b", "last_run_started_at": "c",
                                           "last_run_searched": 3}


def test_tags_exposure_basis_and_source_validated():
    row = {"tag": "x", "type": "habit", "tickers": [{"ticker": "Z", "role": "owner", "exposure": "high",
                                                     "exposure_basis": "unverified"}], "source": "manual"}
    assert tags.validate([row]) == []
    assert tags.validate([{**row, "source": "robot"}])
    assert tags.validate([{**row, "tickers": [{**row["tickers"][0], "exposure_basis": "vibes"}]}])
    assert tags.validate([{**row, "source": "auto", "tickers": [{**row["tickers"][0], "exposure_basis": "brand_count"}]}])
