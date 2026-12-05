"""Offline tests for the pure logic (no network)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from scanner import gates
from scanner.config import settings
from scanner.context import Context, short_company
from scanner.models import (CONTRARIAN_TURNAROUND, DATA_UNAVAILABLE_RETRY, FAIL, LATE_ENTRY, PASS,
                            PRICE_GUARDRAIL, REJECTED, UNDENIABLE, Candidate, Evaluation, GateResult)
from scanner.sources import ratelimit
from scanner.monitor import POST, PRE, earnings_event, exhaustion_drop
from scanner.sources.fundamentals import LICENSING_RE
from scanner.sources.keepa import longest_top_run
from scanner.sources.stockouts import restock_episodes
from scanner.sources.text import mentions_phrase, velocity
from scanner.sources.trends import surge_metrics

TODAY = date(2026, 12, 5)
LB = settings()["lookback"]


def series(baseline: float, recent: float, days: int = 90, ramp_days: int = 20):
    """Flat baseline, then a ramp up to `recent` over the last `ramp_days`."""
    out = []
    for i in range(days):
        d = TODAY - timedelta(days=days - 1 - i)
        left = days - 1 - i
        if left < ramp_days:
            v = baseline + (recent - baseline) * (ramp_days - left) / ramp_days
        else:
            v = baseline
        out.append((d, v))
    return out


# ---------------------------------------------------------------- velocity math
def test_surge_detected():
    m = surge_metrics(series(5, 60), TODAY, LB)
    assert m["ok"] and m["surge_pct"] > 300
    assert m["peak_age_days"] == 0 and m["building_in_window"]


def test_flat_series_no_surge():
    m = surge_metrics(series(40, 40), TODAY, LB)
    assert m["ok"] and abs(m["surge_pct"]) < 1


def test_stale_trend_detected_by_peak_age():
    s = [(d, 100.0 if (TODAY - d).days == 70 else 5.0) for d, _ in series(5, 5)]
    m = surge_metrics(s, TODAY, LB)
    assert m["peak_age_days"] == 70


def test_surge_ignores_future_points():
    s = series(5, 5) + [(TODAY + timedelta(days=3), 100.0)]
    m = surge_metrics(s, TODAY, LB)
    assert m["surge_pct"] < 10  # the future spike was not used (no look-ahead)


def test_velocity_ratio():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    stamps = [now - timedelta(days=d) for d in [1, 2, 3, 4, 5, 6, 7, 8, 20]]
    v = velocity(stamps, now=now)
    assert v["recent_count"] == 8 and v["older_count"] == 1 and v["_ratio_value"] > 5


# ---------------------------------------------------------------- text matching
def test_mentions_phrase_whole_words():
    assert mentions_phrase("The HEYDUDE Wally is sold out at Target!", "heydude")
    assert not mentions_phrase("heydudes-r-us", "hey dude")
    assert mentions_phrase("e.l.f. Halo Glow liquid filter", "Halo Glow")


def test_short_company():
    assert short_company("The Vita Coco Company, Inc.") == "Vita Coco"
    assert short_company("Crocs, Inc.") == "Crocs"
    assert short_company("e.l.f. Beauty, Inc.") == "e.l.f. Beauty"


def test_licensing_regex_targets_royalty_collectors_only():
    assert LICENSING_RE.search("Xcel is a brand management company that earns royalties from licensees")
    assert not LICENSING_RE.search("Funko pays royalties to licensors such as Disney for its Pop! figures")


# ---------------------------------------------------------------- mass market
def test_restock_episodes_cluster_by_gap():
    reps = [{"date": "2026-11-01", "retailers": ["Target"]}, {"date": "2026-11-02", "retailers": ["Walmart"]},
            {"date": "2026-11-12", "retailers": ["Amazon"]}, {"date": "2026-11-25", "retailers": ["Argos"]}]
    eps = restock_episodes(reps, 3)
    assert len(eps) == 3 and eps[0]["retailers"] == ["Target", "Walmart"]


def test_keepa_top_run():
    pts = [(date(2026, 11, 1), 500), (date(2026, 11, 10), 40), (date(2026, 11, 20), 300)]
    assert longest_top_run(pts, date(2026, 11, 5), date(2026, 11, 30)) == 10


# ---------------------------------------------------------------- verdicts
def ev_with(statuses: dict, flags=()):
    ev = Evaluation(candidate=Candidate(product="X", ticker="XYZ"))
    ev.gates = [GateResult(n, s, "") for n, s in statuses.items()]
    ev.flags = list(flags)
    return ev


def test_all_pass_is_undeniable():
    assert ev_with({"a": PASS, PRICE_GUARDRAIL: PASS}).verdict == UNDENIABLE


def test_only_guardrail_failed_is_late_entry():
    ev = ev_with({"a": PASS, PRICE_GUARDRAIL: FAIL})
    assert ev.verdict == LATE_ENTRY and not ev.alertable


def test_guardrail_plus_other_failure_is_rejected():
    assert ev_with({"a": FAIL, PRICE_GUARDRAIL: FAIL}).verdict == REJECTED


def test_turnaround_flag():
    ev = ev_with({"a": PASS}, flags=[CONTRARIAN_TURNAROUND])
    assert ev.verdict == CONTRARIAN_TURNAROUND and ev.alertable


def test_no_data_fails_closed():
    assert ev_with({"a": PASS, "b": "NO_DATA"}).verdict == REJECTED


# ---------------------------------------------------------------- gates with stubbed data
class StubCtx(Context):
    def __init__(self, snap, returns):
        super().__init__(as_of=TODAY)
        self._snap, self._returns = snap, returns

    def snapshot(self, ticker):
        return self._snap

    def price_return(self, ticker, days):
        return self._returns.get(days)


def test_market_cap_band_uses_7_5b_ceiling():
    cfg = settings()["materiality"]
    assert cfg["max_market_cap"] == 7_500_000_000
    c = Candidate("X", "XYZ")
    for cap, expected in [(6.05e9, PASS), (7.4e9, PASS), (7.6e9, FAIL), (1e8, FAIL)]:
        res = gates.market_cap(c, StubCtx({"market_cap": cap}, {}), Evaluation(c))
        assert res.status == expected, cap


@pytest.mark.parametrize("days,expected", [(13, FAIL), (14, PASS), (60, PASS), (96, PASS), (105, PASS),
                                           (106, FAIL)])
def test_catalyst_window_14_to_105(days, expected):
    c = Candidate("X", "XYZ")
    ctx = StubCtx({"next_earnings": (TODAY + timedelta(days=days)).isoformat()}, {})
    assert gates.catalyst(c, ctx, Evaluation(c)).status == expected


def test_price_guardrail():
    c = Candidate("X", "XYZ")
    assert gates.price_guardrail(c, StubCtx({}, {30: 25.0}), Evaluation(c)).status == FAIL
    assert gates.price_guardrail(c, StubCtx({}, {30: 12.0}), Evaluation(c)).status == PASS


def test_turnaround_override(monkeypatch):
    monkeypatch.setattr(gates, "_guidance_cuts", lambda company, ctx: [])
    c = Candidate("HEYDUDE", "CROX")
    snap = {"name": "Crocs, Inc.", "revenue": {"yoy_pct": -8.0, "period": "Q"}}
    ev = Evaluation(c)
    ev.metrics["surge_pct"] = 420.0
    res = gates.fundamental_health(c, StubCtx(snap, {182: -35.0}), ev)
    assert res.status == PASS and CONTRARIAN_TURNAROUND in ev.flags

    ev2 = Evaluation(c)
    ev2.metrics["surge_pct"] = 420.0
    res2 = gates.fundamental_health(c, StubCtx(snap, {182: -10.0}), ev2)  # not beaten down enough
    assert res2.status == FAIL and not ev2.flags


def test_guidance_cut_blocks_growth(monkeypatch):
    monkeypatch.setattr(gates, "_guidance_cuts", lambda company, ctx: [{"title": "X cuts guidance"}])
    c = Candidate("X", "XYZ")
    snap = {"name": "X Corp", "revenue": {"yoy_pct": 12.0}}
    assert gates.fundamental_health(c, StubCtx(snap, {}), Evaluation(c)).status == FAIL


# ---------------------------------------------------------------- exit monitor
def test_exhaustion_drop():
    vals = [10.0] * 60 + [80.0] * 20 + [20.0] * 14  # spike, then fade
    s = [(TODAY - timedelta(days=len(vals) - 1 - i), v) for i, v in enumerate(vals)]
    ex = exhaustion_drop(s, since=TODAY - timedelta(days=60))
    assert ex["peak_14d_avg"] == 80.0 and ex["drop_pct"] == 75.0

    steady = [(d, 50.0) for d, _ in s]
    assert exhaustion_drop(steady, since=TODAY - timedelta(days=60))["drop_pct"] == 0


def test_earnings_events():
    assert earnings_event(TODAY + timedelta(days=2), TODAY) == PRE
    assert earnings_event(TODAY + timedelta(days=1), TODAY) == PRE
    assert earnings_event(TODAY, TODAY) == POST
    assert earnings_event(TODAY + timedelta(days=5), TODAY) is None


# --- rate limits never reject -------------------------------------------------
def _ev(*statuses):
    ev = Evaluation(Candidate("X", "XYZ"))
    ev.gates = [GateResult(name, st, "") for name, st in statuses]
    return ev


def test_rate_limited_gate_is_retry_not_reject():
    assert _ev(("a", PASS), ("b", DATA_UNAVAILABLE_RETRY)).verdict == DATA_UNAVAILABLE_RETRY


def test_hard_fail_beats_retry():
    assert _ev(("a", FAIL), ("b", DATA_UNAVAILABLE_RETRY)).verdict == REJECTED


def test_retry_beats_late_entry():
    ev = _ev(("a", DATA_UNAVAILABLE_RETRY), (PRICE_GUARDRAIL, FAIL))
    assert ev.verdict == DATA_UNAVAILABLE_RETRY and ev.needs_retry


def test_with_backoff_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(ratelimit.time, "sleep", lambda s: None)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise Exception("The request failed: Google returned a response with code 429")
        return "ok"
    assert ratelimit.with_backoff("google_trends", flaky, attempts=4) == "ok"
    assert len(calls) == 3


def test_with_backoff_gives_up_as_rate_limited(monkeypatch):
    monkeypatch.setattr(ratelimit.time, "sleep", lambda s: None)

    def always_429():
        raise Exception("429 Too Many Requests")
    with pytest.raises(ratelimit.RateLimited):
        ratelimit.with_backoff("google_trends", always_429, attempts=3)


def test_with_backoff_reraises_other_errors(monkeypatch):
    monkeypatch.setattr(ratelimit.time, "sleep", lambda s: None)

    def broken():
        raise ValueError("bad payload")
    with pytest.raises(ValueError):
        ratelimit.with_backoff("x", broken)


# --- information parity: <= 1 minor mention passes -----------------------------
@pytest.mark.parametrize("stories,analyst,broken", [(0, 0, False), (1, 0, False), (2, 0, True), (0, 1, True)])
def test_parity_rule_matches_exit_rule(stories, analyst, broken):
    cfg = settings()["information_parity"]
    fm = {"mainstream_stories": stories, "analyst_notes": ["note"] * analyst}
    assert gates.parity_broken(fm, cfg["disqualify_at_articles"], cfg["disqualify_at_analyst_notes"]) is broken
    ex = settings()["exit"]
    assert gates.parity_broken(fm, ex["parity_min_outlets"], ex["parity_min_analyst_notes"]) is broken


# --- regional breakout: US OR UK -----------------------------------------------
@pytest.mark.parametrize("statuses,ok,pending", [
    ([FAIL, PASS], True, False),                     # UK-only surge (e.g. FNKO GB +802%) passes
    ([PASS, FAIL], True, False),                     # US-only surge passes
    ([FAIL, FAIL], False, False),
    ([FAIL, DATA_UNAVAILABLE_RETRY], False, True),   # the other region is still unchecked -> retry
])
def test_regional_breakout_either_geo(statuses, ok, pending):
    assert settings()["velocity"]["require_all_geos"] is False
    assert gates.regional_breakout(statuses) == (ok, pending)


def test_regional_breakout_strict_mode_needs_both():
    assert gates.regional_breakout([PASS, FAIL], require_all=True) == (False, False)
    assert gates.regional_breakout([PASS, PASS], require_all=True) == (True, False)


# --- keyless Reddit -------------------------------------------------------------
def _rp(sub, days_ago, now):
    return {"title": "Pop! Mystery sold out", "text": "", "subreddit": sub, "score": 5, "source": "test",
            "url": "u", "created": None if days_ago is None else now - timedelta(days=days_ago)}


def test_reddit_verdict_needs_mentions_and_spread():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    cfg = settings()["reddit"]
    accelerating = [_rp(s, d, now) for s, d in [("funkopop", 1), ("funkopop", 2), ("toys", 3), ("Target", 5),
                                                ("funkopop", 6), ("toys", 20)]]
    assert gates.reddit_verdict(accelerating, cfg, now, [])["status"] == PASS
    one_sub = [_rp("funkopop", d, now) for d in (1, 2, 3, 4, 5, 6)]
    assert gates.reddit_verdict(one_sub, cfg, now, [])["status"] == FAIL
    too_few = accelerating[:3]
    assert gates.reddit_verdict(too_few, cfg, now, [])["status"] == FAIL


def test_reddit_verdict_fading_fails_but_undated_skips_velocity():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    cfg = settings()["reddit"]
    fading = [_rp(s, d, now) for s, d in [("a", 16), ("b", 17), ("a", 18), ("b", 20), ("a", 25), ("b", 2)]]
    assert gates.reddit_verdict(fading, cfg, now, [])["status"] == FAIL
    undated = [_rp(s, None, now) for s in ("a", "b", "a", "c", "b")]   # Google results without dates
    r = gates.reddit_verdict(undated, cfg, now, [])
    assert r["status"] == PASS and r["velocity_ratio"] == "n/a (undated)"


def test_arctic_shift_posts_never_fake_acceleration():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    posts = [dict(_rp(s, 0.5, now), source="arctic_shift") for s in ("a", "b", "a", "c", "b")]
    r = gates.reddit_verdict(posts, settings()["reddit"], now, [])
    assert r["velocity_ratio"] == "n/a (undated)" and r["mentions_30d"] == 5


def test_parse_google_dates():
    from scanner.sources.reddit import parse_google_date
    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    assert parse_google_date("3 days ago", now) == now - timedelta(days=3)
    assert parse_google_date("2 weeks ago", now) == now - timedelta(weeks=2)
    assert parse_google_date("Nov 12, 2026", now).date() == date(2026, 11, 12)
    assert parse_google_date(None, now) is None and parse_google_date("recently", now) is None


def test_no_reddit_api_keys_anywhere():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for f in list((root / "scanner").rglob("*.py")) + list((root / ".github").rglob("*.yml")):
        assert "REDDIT_CLIENT" not in f.read_text(encoding="utf-8"), f
