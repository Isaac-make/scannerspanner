"""Retailer product-page availability via schema.org structured data.

Many retailer pages embed JSON-LD like {"offers": {"availability":
"https://schema.org/OutOfStock"}}. We only trust that machine-readable field,
never loose page text. Some retailers block bots; those come back "unknown".
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from .. import http

log = logging.getLogger(__name__)

SCARCE = {"outofstock", "soldout", "backorder", "preorder", "discontinued"}
IN_STOCK = {"instock", "limitedavailability", "onlineonly", "instoreonly"}

_LD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
_META = re.compile(r'(?:itemprop|property)=["\'](?:availability|og:availability|product:availability)["\'][^>]*'
                   r'(?:content|href)=["\']([^"\']+)', re.I)


def _walk(node: Any):
    if isinstance(node, dict):
        for k, v in node.items():
            if k.lower() == "availability" and isinstance(v, str):
                yield v
            else:
                yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _norm(value: str) -> str:
    return value.rsplit("/", 1)[-1].replace(" ", "").replace("_", "").lower()


def _walk_offers(node: Any):
    """Yield (price, currency) from schema.org Offer / AggregateOffer nodes."""
    if isinstance(node, dict):
        kind = str(node.get("@type", "")).lower()
        if "offer" in kind:
            for key in ("price", "lowPrice"):
                raw = node.get(key)
                try:
                    val = float(str(raw).replace(",", ""))
                except (TypeError, ValueError):
                    continue
                if val > 0:
                    yield val, node.get("priceCurrency")
                    break
        for v in node.values():
            yield from _walk_offers(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_offers(v)


def prices(url: str) -> list[tuple[float, str | None]]:
    """Listed retail prices on a product page (structured data only). [] if blocked/unknown."""
    try:
        html = http.get(url, headers={"User-Agent": http.BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"},
                        timeout=25).text
    except Exception as exc:
        log.warning("[WARN] retail page %s unreadable: %s", url[:80], str(exc)[:100])
        return []
    out = []
    for block in _LD.findall(html):
        try:
            out.extend(_walk_offers(json.loads(block.strip())))
        except Exception:
            continue
    return out


def availability(url: str) -> dict:
    try:
        html = http.get(url, headers={"User-Agent": http.BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"},
                        timeout=25).text
    except Exception as exc:
        return {"url": url, "status": "unknown", "detail": f"fetch failed: {exc.__class__.__name__}"}
    values: list[str] = []
    for block in _LD.findall(html):
        try:
            values.extend(_walk(json.loads(block.strip())))
        except Exception:
            continue
    values.extend(_META.findall(html))
    normed = {_norm(v) for v in values}
    if normed & SCARCE:
        return {"url": url, "status": "scarce", "detail": sorted(normed & SCARCE)}
    if normed & IN_STOCK:
        return {"url": url, "status": "in_stock", "detail": sorted(normed & IN_STOCK)}
    return {"url": url, "status": "unknown", "detail": "no structured availability found"}
