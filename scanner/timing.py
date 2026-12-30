"""Alert prefixes of the three independent scanners, and the shared pre-earnings timing tag.

  [PRE-JUMP | COMMERCE]          commerce / marker scan  -> data/paper_ledger.csv, data/state.json
  [PRE-JUMP | INSIDER_CLUSTER]   Form 4 insider clusters -> data/insider_ledger.csv, data/insider_state.json
  [POST-JUMP | PEAD]             post-earnings drift     -> data/pead_ledger.csv, data/pead_state.json
  [PRE-JUMP | MATERIAL_8K]       8-K Item 1.01/7.01/8.01 + >= +5% on >= 2x volume
                                                         -> data/material_8k_ledger.csv, data/material_8k_state.json
  [PRE-JUMP | WIDENET_SOCIAL / WIDENET_CATALYST / WIDENET_FILING]   Wide-Net discovery (scanner/wide_net.py)
  [PRE-JUMP | WIDENET_13D / WIDENET_13G]   activist 13D / >= 25% 13G stake raise (scanner/filing_poller.py)
  [PRE-JUMP | WIDENET_RVOL]      >= +4% on >= 3.0x 20-day volume, quiet news (scanner/rvol.py)
                                                         -> data/widenet_ledger.csv, data/widenet_state.json

A PRE-JUMP hit whose next earnings date (yfinance, only when it is a valid future date) is
7-45 days away is tagged PRE_EARNINGS_WINDOW (Xd to earnings). The window comes from
config/settings.yaml `confluence.pre_earnings_window` (defaults 7 and 45).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

COMMERCE, INSIDER_CLUSTER, PEAD = "COMMERCE", "INSIDER_CLUSTER", "PEAD"
PREFIX = {COMMERCE: "[PRE-JUMP | COMMERCE]", INSIDER_CLUSTER: "[PRE-JUMP | INSIDER_CLUSTER]",
          PEAD: "[POST-JUMP | PEAD]"}
UK_RNS, OPTIONS_SWEEP = "UK_RNS", "OPTIONS_SWEEP"
INSIDER_SINGLE_LARGE = "INSIDER_SINGLE_LARGE"
UK_RNS_UPGRADE, UK_PDMR_BUY = "UK_RNS_UPGRADE", "UK_PDMR_BUY"
UK_RNS_COMMERCIAL = "UK_RNS_COMMERCIAL"
MATERIAL_8K = "MATERIAL_8K"
WIDENET = "WIDENET"  # scanner/wide_net.py; the three types below all vote as this one source
WIDENET_SOCIAL, WIDENET_CATALYST, WIDENET_FILING = "WIDENET_SOCIAL", "WIDENET_CATALYST", "WIDENET_FILING"
WIDENET_13D, WIDENET_13G, WIDENET_RVOL = "WIDENET_13D", "WIDENET_13G", "WIDENET_RVOL"  # also vote as WIDENET
INDEX_INCLUSION = "INDEX_INCLUSION"  # scanner/catalysts/index_inclusion.py
REVISIONS, REVISION_MOMENTUM = "REVISIONS", "REVISION_MOMENTUM"  # scanner/quant/revisions.py (digest only, never pushed)
EXTRA_PREFIX = {UK_RNS_UPGRADE: "[PRE-JUMP | UK_RNS_UPGRADE]", UK_PDMR_BUY: "[PRE-JUMP | UK_PDMR_BUY]",
                UK_RNS_COMMERCIAL: "[PRE-JUMP | UK_RNS_COMMERCIAL]", MATERIAL_8K: "[PRE-JUMP | MATERIAL_8K]",
                UK_RNS: "[PRE-JUMP | UK_RNS]", OPTIONS_SWEEP: "[PRE-JUMP | OPTIONS_SWEEP]",
                INSIDER_SINGLE_LARGE: "[PRE-JUMP | INSIDER_SINGLE_LARGE]",
                WIDENET: "[PRE-JUMP | WIDENET]", WIDENET_SOCIAL: "[PRE-JUMP | WIDENET_SOCIAL]",
                WIDENET_CATALYST: "[PRE-JUMP | WIDENET_CATALYST]", WIDENET_FILING: "[PRE-JUMP | WIDENET_FILING]",
                WIDENET_13D: "[PRE-JUMP | WIDENET_13D]", WIDENET_13G: "[PRE-JUMP | WIDENET_13G]",
                WIDENET_RVOL: "[PRE-JUMP | WIDENET_RVOL]",
                INDEX_INCLUSION: "[PRE-JUMP | INDEX_INCLUSION]",
                REVISIONS: "[PRE-JUMP | REVISIONS]", REVISION_MOMENTUM: "[PRE-JUMP | REVISION_MOMENTUM]"}
PRE_EARNINGS_WINDOW = "PRE_EARNINGS_WINDOW"


def prefix(name: str) -> str:
    """Alert prefix for any scanner / signal type."""
    return PREFIX.get(name) or EXTRA_PREFIX[name]


DEFAULT_WINDOW = (7, 45)


def window() -> tuple[int, int]:
    try:
        from .config import settings
        w = (settings().get("confluence") or {}).get("pre_earnings_window") or {}
        return int(w.get("min_days", DEFAULT_WINDOW[0])), int(w.get("max_days", DEFAULT_WINDOW[1]))
    except Exception:
        return DEFAULT_WINDOW


def days_until(earnings: Optional[dict], today: date) -> Optional[int]:
    """Pure: whole days from `today` to a next_earnings() result; None unless it is a valid future date."""
    if not earnings or earnings.get("status") != "OK" or not earnings.get("earnings_utc"):
        return None
    try:
        d = datetime.fromisoformat(str(earnings["earnings_utc"]).replace("Z", "+00:00")).astimezone(timezone.utc).date()
    except ValueError:
        return None
    n = (d - today).days
    return n if n >= 0 else None


def pre_earnings(days: Optional[int], lo: Optional[int] = None, hi: Optional[int] = None) -> dict:
    """Pure (given lo/hi): {"days_to_earnings", "timing"}; timing is the tag inside the window, else None."""
    if lo is None or hi is None:
        lo, hi = window()
    tag = f"{PRE_EARNINGS_WINDOW} ({days}d to earnings)" if days is not None and lo <= days <= hi else None
    return {"days_to_earnings": days, "timing": tag}


def line(p: Optional[dict]) -> str:
    """Pure: the alert line for a pre_earnings() result."""
    days = (p or {}).get("days_to_earnings")
    if days is None:
        return "Next earnings: DATA_MISSING (no valid future date)"
    if (p or {}).get("timing"):
        return f"Next earnings: in {days}d · {p['timing']}"
    lo, hi = window()
    return f"Next earnings: in {days}d (outside the {lo}-{hi}d pre-earnings window)"


def next_earnings_days(ticker: str, now: Optional[datetime] = None) -> Optional[int]:
    """yfinance next earnings date -> days from today (None when not a valid future date)."""
    from .commerce.earnings import next_earnings
    now = now or datetime.now(timezone.utc)
    return days_until(next_earnings(ticker, now), now.astimezone(timezone.utc).date())
