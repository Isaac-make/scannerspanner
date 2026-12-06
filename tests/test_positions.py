"""Offline tests for position exits, the fundamentals cache, timeout bounds and the daily budget.
(Moved unchanged from the retired tests/test_rank.py, minus the tag-ranker tests.)"""
from datetime import datetime, timedelta, timezone

import pytest
import requests

from scanner import http
from scanner.config import settings
from scanner.monitor import (EXIT_T48, POST, PRE, STOP_LOSS, STOP_WARN, TRIM, migrate_state, position_rules,
                             weak_revenue)
from scanner.sources import fundcache, ratelimit

EXIT = settings()["exit"]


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


def test_t48_exit_for_micro_caps_under_100m():
    from scanner.monitor import t48_reasons
    assert t48_reasons({}, 12.0, 60e6, EXIT) == ["micro-cap under $100M (dilution risk)"]
    assert t48_reasons({}, 12.0, 100e6, EXIT) == []  # at the line: not a micro-cap
    assert t48_reasons({}, 12.0, None, EXIT) == []  # unknown cap never forces an exit
    assert len(t48_reasons({"thesis": "turnaround"}, -5.0, 50e6, EXIT)) == 2
    ev, _ = position_rules(3.0, 2, True, {}, EXIT, t48_reason="micro-cap under $100M (dilution risk)")
    assert ev[0][0] == EXIT_T48 and "micro-cap" in ev[0][2]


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


def test_scan_budgets_fit_inside_the_action_timeout():
    """commerce ladder -> marker pass -> hard stop, all inside the workflow's 30-minute timeout."""
    import yaml
    from scanner.config import ROOT
    cc, mc, rt = settings()["commerce"], settings()["markers"], settings()["runtime"]
    wf = yaml.safe_load((ROOT / ".github/workflows/daily-scan.yml").read_text(encoding="utf-8"))
    assert cc["budget_minutes"] < mc["soft_budget_minutes"] <= rt["max_minutes"] < wf["jobs"]["scan"]["timeout-minutes"]


def test_serpapi_caps_split_across_the_two_daily_runs():
    s = settings()["serpapi"]
    caps = {int(h): int(c) for h, c in s["run_caps_utc"].items()}
    assert caps == {11: 1, 18: 2} and s["max_calls_per_month"] == 100
    assert settings()["markers"]["serpapi_queries"] <= max(caps.values())


def test_exit_thresholds_unchanged():
    assert (EXIT["stop_warn_pct"], EXIT["stop_loss_pct"], EXIT["trim_gain_pct"], EXIT["trim_fraction"]) == (-15, -20, 40, 0.5)
    assert EXIT["t48_exit_max_market_cap"] == 100_000_000
