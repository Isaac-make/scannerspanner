"""Fundamental Catalyst Scanner: post-earnings announcement drift (PEAD) breakouts and clustered
open-market insider buying, over every ticker in config/universe.yaml.

Standalone from the commerce scanner: its own CLI command (`python -m scanner catalysts`), its own
workflow (.github/workflows/catalyst-scan.yml, 21:30 UTC Mon-Fri), and separate files per
detector: data/insider_state.json + data/insider_ledger.csv, data/pead_state.json +
data/pead_ledger.csv. It never reads or writes data/state.json and never spends SerpApi credits.
"""
from datetime import date, timedelta

PEAD_BREAKOUT, INSIDER_CLUSTER = "PEAD_BREAKOUT", "INSIDER_CLUSTER"
INSIDER_SINGLE_LARGE = "INSIDER_SINGLE_LARGE"  # one CEO / CFO / President / Director buying >= $250k
MATERIAL_8K = "MATERIAL_8K"  # 8-K Item 1.01 / 7.01 / 8.01 + >= +5% price on >= 2.0x average volume
INDEX_INCLUSION = "INDEX_INCLUSION"  # added to a passively tracked index (scanner/catalysts/index_inclusion.py)
HIT, NO_SIGNAL, DATA_MISSING = "HIT", "NO_SIGNAL", "DATA_MISSING"


def exit_date(start: date, days: int = 60) -> date:
    """start + `days` calendar days, rolled back to the Friday before if it lands on a weekend."""
    d = start + timedelta(days=days)
    while d.weekday() >= 5:  # Sat=5, Sun=6
        d -= timedelta(days=1)
    return d
