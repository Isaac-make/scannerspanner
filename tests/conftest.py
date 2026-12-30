"""Shared test safety net: no test may reach Yahoo for short interest. Every scanner now looks up
shortPercentOfFloat / shortRatio for the tickers it qualifies (the squeeze multiplier tag), so the
network fetch is replaced by "no data" (DATA_MISSING) everywhere; tests that exercise the tag
inject their own fetch_fn or patch squeeze.fetch themselves."""
import pytest


@pytest.fixture(autouse=True)
def no_short_interest_network(monkeypatch):
    from scanner.catalysts import squeeze
    monkeypatch.setattr(squeeze, "fetch", lambda ticker: {})


@pytest.fixture(autouse=True)
def insider_trend_offline(monkeypatch):
    """Task M trend gate: no price download in tests; a steady uptrend (above the 50-day average)."""
    from datetime import date, timedelta
    from scanner.catalysts import insider
    monkeypatch.setattr(insider, "closes_fn", lambda t: [(date(2026, 9, 1) + timedelta(days=i), 40.0 + i * 0.1)
                                                         for i in range(200)])


@pytest.fixture(autouse=True)
def no_widenet_extra_network(monkeypatch):
    """Wide-Net's 13D/13G and RVOL modules read EDGAR and Yahoo's screener: off unless a test injects them."""
    from scanner import wide_net
    monkeypatch.setattr(wide_net, "default_extra_modules", lambda *a, **k: {})


ALL_ENGINES = {"COMMERCE", "INSIDER", "PEAD", "UK_RNS", "OPTIONS_SWEEP", "MATERIAL_8K", "WIDENET", "INDEX_INCLUSION", "CONFLUENCE"}


def pytest_configure(config):
    config.addinivalue_line("markers", "proven_edge: route every engine as PROVEN EDGE (its signals push at once)")


@pytest.fixture(autouse=True)
def scoreboard_routing(request, monkeypatch):
    """Two-tier push routing (scanner.notify.route) never reads the live ledgers in a test: no engine is
    PROVEN EDGE, so only high-conviction types push. Tests of the push mechanics themselves (dedupe,
    threads, alert text) for other types carry @pytest.mark.proven_edge: every engine routes as PROVEN
    EDGE, which pushes, exactly as a proven engine would in production."""
    from scanner import notify
    proven = ALL_ENGINES if request.node.get_closest_marker("proven_edge") else set()
    monkeypatch.setattr(notify, "proven_engines", lambda data_dir=None: set(proven))
