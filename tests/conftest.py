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
def no_widenet_extra_network(monkeypatch):
    """Wide-Net's 13D/13G and RVOL modules read EDGAR and Yahoo's screener: off unless a test injects them."""
    from scanner import wide_net
    monkeypatch.setattr(wide_net, "default_extra_modules", lambda *a, **k: {})
