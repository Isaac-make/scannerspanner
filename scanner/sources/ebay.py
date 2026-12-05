"""eBay Browse API: active new-condition listings, used as the resale-price proof.

Set EBAY_CLIENT_ID / EBAY_CLIENT_SECRET (free production keyset from
https://developer.ebay.com). eBay retired public *sold/completed* search for
third-party apps, so markup is measured on live asking prices (median of
matching new listings), checked on both eBay US and eBay UK.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from statistics import median
from typing import Optional

from .. import http
from ..config import env
from .text import normalize

log = logging.getLogger(__name__)

_token: Optional[str] = None
_expiry = 0.0

JUNK = re.compile(
    r"\b(lot of|bundle|case of|empty box|box only|replica|custom|inspired|compatible|"
    r"replacement|parts|broken|for parts|sticker|decal|poster|card only|keychain|"
    r"cover for|case for|skin for|charger for|manual)\b",
    re.I,
)

GBP_TO_USD_FALLBACK = 1.27


def configured() -> bool:
    return bool(env("EBAY_CLIENT_ID") and env("EBAY_CLIENT_SECRET"))


def _token_get() -> Optional[str]:
    global _token, _expiry
    cid, secret = env("EBAY_CLIENT_ID"), env("EBAY_CLIENT_SECRET")
    if not (cid and secret):
        return None
    if _token and time.time() < _expiry - 60:
        return _token
    try:
        basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        resp = http.session().post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            headers={"Authorization": f"Basic {basic}",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials",
                  "scope": "https://api.ebay.com/oauth/api_scope"},
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        _token, _expiry = body["access_token"], time.time() + int(body.get("expires_in", 7200))
        return _token
    except Exception as exc:
        log.warning("eBay OAuth failed: %s", exc)
        return None


def _title_matches(title: str, product: str) -> bool:
    t = normalize(title)
    tokens = [tok for tok in normalize(product).split() if len(tok) > 1]
    return all(tok in t for tok in tokens) and not JUNK.search(title)


def listing_prices(product: str, marketplace: str = "EBAY_US", gbp_usd: float = GBP_TO_USD_FALLBACK
                   ) -> Optional[list[float]]:
    token = _token_get()
    if not token:
        return None
    try:
        data = http.get(
            "https://api.ebay.com/buy/browse/v1/item_summary/search",
            params={"q": product, "limit": 200,
                    "filter": "conditionIds:{1000|1500},buyingOptions:{FIXED_PRICE}"},
            headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": marketplace},
        ).json()
    except Exception as exc:
        log.warning("eBay search failed for %r on %s: %s", product, marketplace, exc)
        return None
    prices = []
    for item in data.get("itemSummaries", []) or []:
        if not _title_matches(item.get("title", ""), product):
            continue
        price = item.get("price") or {}
        try:
            value = float(price.get("value"))
        except (TypeError, ValueError):
            continue
        cur = price.get("currency", "USD")
        if cur == "GBP":
            value *= gbp_usd
        elif cur != "USD":
            continue
        prices.append(value)
    return prices


def resale_markup(product: str, msrp: float, gbp_usd: float = GBP_TO_USD_FALLBACK) -> Optional[dict]:
    us = listing_prices(product, "EBAY_US", gbp_usd)
    uk = listing_prices(product, "EBAY_GB", gbp_usd)
    if us is None and uk is None:
        return None
    prices = (us or []) + (uk or [])
    if not prices:
        return {"listings": 0, "median_price": None, "markup_pct": None}
    med = median(prices)
    return {
        "listings": len(prices),
        "listings_us": len(us or []),
        "listings_uk": len(uk or []),
        "median_price": round(med, 2),
        "msrp": msrp,
        "markup_pct": round((med / msrp - 1) * 100, 1),
    }
