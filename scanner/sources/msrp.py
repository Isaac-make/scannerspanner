"""Automatic MSRP discovery for the eBay resale-markup check.

Used only when a product has no configured MSRP (universe.yaml / manual input).
Price sources, cheapest first:
  1. The product's retailer / brand-store pages (schema.org JSON-LD offer prices). Free.
  2. One Google Shopping search via SerpApi, within the credit budget (priority
     candidates only). Resale, marketplace and second-hand listings are dropped.
The baseline is the MEDIAN of the remaining new-retail prices, so one odd
listing can't move it. Too few prices -> None (the markup check is skipped,
never guessed).
"""
from __future__ import annotations

import logging
import re
from statistics import median
from typing import Optional

from ..config import settings
from . import retail, serpapi
from .text import mentions_phrase

log = logging.getLogger(__name__)

# Resale / peer-to-peer / second-hand sellers: their prices ARE the markup we test against.
RESALE_RE = re.compile(
    r"ebay|stockx|goat\b|mercari|poshmark|depop|vinted|grailed|whatnot|offerup|craigslist|facebook|"
    r"kidizen|thredup|therealreal|vestiaire|swappa|back ?market|gumtree|preloved|shpock|\bcex\b|"
    r"music ?magpie|etsy|novelship|kickscrew|flight club|stadium goods|alibaba|aliexpress|dhgate|temu|wish\.com|"
    r"bonanza|hollywood mint|entertainment earth resale|funko ?vault resale",
    re.I,
)
USED_RE = re.compile(r"\b(used|pre-?owned|refurbished|renewed|open box|second[- ]hand|resale|bundle|lot of)\b", re.I)


def _cfg() -> dict:
    return settings()["scarcity"]


def clean_prices(rows: list[dict], product: str) -> list[float]:
    """Pure: keep new-retail prices from shopping rows ({source, title, price, condition})."""
    out = []
    for r in rows:
        src, title = str(r.get("source") or ""), str(r.get("title") or "")
        if RESALE_RE.search(src) or RESALE_RE.search(r.get("link") or ""):
            continue
        if USED_RE.search(f"{title} {r.get('condition') or ''}"):
            continue
        if not mentions_phrase(title, product):
            continue
        try:
            price = float(r.get("price"))
        except (TypeError, ValueError):
            continue
        if price > 0:
            out.append(price)
    return out


def _from_retailer_pages(urls: list[str]) -> list[float]:
    from .fundamentals import usd_rate
    prices = []
    for u in urls or []:
        for amount, currency in retail.prices(u):
            rate = 1.0 if currency in (None, "", "USD") else usd_rate(currency)
            if rate == rate:  # not NaN
                prices.append(round(amount * rate, 2))
    return prices


def _from_shopping(product: str) -> list[float]:
    data = serpapi.search({"engine": "google_shopping", "q": product, "gl": "us", "hl": "en"},
                          purpose=f"msrp:{product}")
    if not data:
        return []
    rows = [{"source": r.get("source"), "title": r.get("title"), "price": r.get("extracted_price"),
             "condition": r.get("second_hand_condition") or r.get("tag"), "link": r.get("product_link")}
            for r in data.get("shopping_results", []) or []]
    return clean_prices(rows, product)


def discover(product: str, retailer_urls: Optional[list[str]] = None) -> Optional[dict]:
    """{'msrp', 'prices', 'method'} or None when no trustworthy baseline exists."""
    cfg = _cfg()
    pages = _from_retailer_pages(retailer_urls or [])
    if pages:  # the brand's / retailer's own listed price is the best baseline
        return {"msrp": round(median(pages), 2), "prices": len(pages), "method": "retailer pages"}
    shop = _from_shopping(product)
    if len(shop) >= cfg.get("msrp_min_prices", 3):
        return {"msrp": round(median(shop), 2), "prices": len(shop),
                "method": "Google Shopping median (resale excluded)"}
    if shop:
        log.info("MSRP for %s: only %d clean price(s); not enough for a baseline", product, len(shop))
    return None
