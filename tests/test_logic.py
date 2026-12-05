"""Offline tests for the pure logic (no network)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from scanner import gates
from scanner.config import settings
from scanner.context import Context, short_company
from scanner.models import (CONTRARIAN_TURNAROUND, FAIL, LATE_ENTRY, PASS, PRICE_GUARDRAIL, REJECTED,
                            UNDENIABLE, Candidate, Evaluation, GateResult)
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


def test_market_cap_band_uses_6b_ceiling():
    cfg = settings()["materiality"]
    assert cfg["max_market_cap"] == 6_000_000_000
    c = Candidate("X", "XYZ")
    for cap, expected in [(5.9e9, PASS), (6.1e9, FAIL), (1e8, FAIL)]:
        res = gates.market_cap(c, StubCtx({"market_cap": cap}, {}), Evaluation(c))
        assert res.status == expected, cap


@pytest.mark.parametrize("days,expected", [(13, FAIL), (14, PASS), (60, PASS), (90, PASS), (91, FAIL)])
def test_catalyst_window_14_to_90(days, expected):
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
