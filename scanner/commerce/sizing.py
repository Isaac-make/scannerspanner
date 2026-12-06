"""Currency-aware target sizing (config-driven, GBP-denominated budget).

* London `.L` listings: yfinance usually quotes in pence (`GBp`, sometimes `GBX`). Those
  prices are divided by 100 to get GBP before sizing. A `GBP` quote is used as is.
* US listings: the GBP target is converted to USD with the live `GBPUSD=X` rate, falling back
  to `commerce.sizing.fallback_gbpusd` (tagged `fx_source: CONFIG_FALLBACK`).
"""
from __future__ import annotations

import logging
import math
from typing import Callable, Optional

log = logging.getLogger(__name__)
PENCE = {"GBp", "GBX", "GBx"}


def quote_currency(ticker: str, reported: Optional[str], configured: Optional[str]) -> str:
    """The currency a price is quoted in. yfinance's own report wins; for a .L listing with no
    report at all, assume pence (the LSE default) unless the config says GBP."""
    if reported:
        return reported
    if configured:
        return configured
    return "GBp" if ticker.upper().endswith(".L") else "USD"


def to_major(price: float, currency: str) -> tuple[float, str]:
    """Pure: (price in major units, ISO currency). 1234.5 GBp -> 12.345 GBP."""
    if currency in PENCE:
        return price / 100.0, "GBP"
    return price, currency.upper() if currency else "USD"


def gbpusd(fetch: Optional[Callable[[], Optional[float]]], fallback: float) -> tuple[float, str]:
    try:
        r = fetch() if fetch else None
        if r and math.isfinite(r) and 0.5 < r < 3.0:  # sanity band: reject garbage quotes
            return float(r), "GBPUSD=X"
    except Exception as exc:
        log.info("GBPUSD=X failed: %s", exc)
    return float(fallback), "CONFIG_FALLBACK"


def live_gbpusd() -> Optional[float]:
    import yfinance as yf
    df = yf.Ticker("GBPUSD=X").history(period="5d")
    return float(df["Close"].dropna().iloc[-1]) if len(df) else None


def size(ticker: str, price: Optional[float], currency: str, target_gbp: float,
         fx: tuple[float, str]) -> dict:
    """Pure: shares to buy for a GBP target. fx = (GBPUSD rate, source)."""
    if price is None or not price or price <= 0:
        return {"status": "DATA_MISSING", "reason": "no price"}
    px, ccy = to_major(float(price), currency)
    if ccy == "GBP":
        budget, note = float(target_gbp), f"£{target_gbp:,.0f}"
    elif ccy == "USD":
        budget = float(target_gbp) * fx[0]
        note = f"£{target_gbp:,.0f} = ${budget:,.0f} at {fx[0]:.4f} ({fx[1]})"
    else:
        return {"status": "DATA_MISSING", "reason": f"no FX path for {ccy}"}
    shares = int(budget // px)
    return {"status": "OK", "shares": shares, "price": round(px, 4), "currency": ccy,
            "quoted_in": currency, "budget": round(budget, 2), "cost": round(shares * px, 2), "note": note,
            "fx_source": fx[1] if ccy == "USD" else None}
