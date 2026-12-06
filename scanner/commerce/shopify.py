"""Layer A (DTC): Shopify storefront inventory.

Polls https://<shop_domain>/products.json?limit=250&page=N (hard cap 10 pages = 2,500
products) or, when `hero_handles` are configured, https://<shop_domain>/products/<handle>.js.

A signal is a stockout that has lasted 2+ runs while the price held firm:
  FULL_PRODUCT  every variant of a product unavailable (catalog products must have been
                updated in the last `recent_days`, so long-dead listings don't count)
  HERO_VARIANT  a variant of a configured hero product unavailable
Clearance is excluded: a variant with compare_at_price above its price is a markdown, and a
price cut since the stockout started resets the streak. Free items are excluded: a variant must
have price > 0 (a $0.00 / £0.00 gift-with-purchase or sample going out of stock is not demand).

Anything that is not a Shopify JSON answer (non-200, HTML, bot wall, other JSON) is returned
as INVENTORY_UNAVAILABLE with the reason, and the caller routes the ticker to Layer B.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

from .. import http

log = logging.getLogger(__name__)

INVENTORY_UNAVAILABLE = "INVENTORY_UNAVAILABLE"
FULL, HERO = "FULL_PRODUCT", "HERO_VARIANT"
# Standard browser User-Agent (never the default python-requests one) and a plain JSON Accept.
# A 429 / bot wall after this is NOT worked around: it becomes INVENTORY_UNAVAILABLE -> Layer B.
HEADERS = {"User-Agent": http.BROWSER_UA, "Accept": "application/json",
           "Accept-Language": "en-GB,en;q=0.9,en-US;q=0.8", "Cache-Control": "no-cache"}
BLOCK_CODES = {401, 403, 429, 430, 503}
BLOCK_WORDS = ("captcha", "access denied", "cf-chl", "attention required", "are you a robot", "px-captcha")


class Unavailable(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def classify(status: int, content_type: str, body: str) -> tuple[Optional[Any], Optional[str]]:
    """Pure: (parsed JSON, None) for a usable answer, else (None, reason)."""
    low = (body or "")[:2000].lower()
    if status in BLOCK_CODES or any(w in low for w in BLOCK_WORDS):
        return None, f"bot_blocked (HTTP {status})"
    if status != 200:
        return None, f"http_{status}"
    if "json" not in (content_type or "").lower() and "javascript" not in (content_type or "").lower() \
            and not low.lstrip().startswith(("{", "[")):
        return None, "non_json"
    try:
        return json.loads(body), None
    except Exception:
        return None, "non_json"


def _get(url: str, params: Optional[dict] = None, attempts: int = 3, sleep: Callable = time.sleep) -> Any:
    """GET + classify, retrying transient failures (429 / 5xx / network) with capped backoff."""
    reason = "request_failed"
    for i in range(attempts):
        try:
            r = http.session().get(url, params=params, headers=HEADERS, timeout=(5, 15), allow_redirects=True)
            data, reason = classify(r.status_code, r.headers.get("Content-Type", ""), r.text)
            if data is not None:
                return data
            if not (r.status_code in (429, 500, 502, 503, 504)):
                break  # 403, HTML, not Shopify: retrying won't help
        except Exception as exc:
            reason = f"request_failed ({type(exc).__name__})"
        if i < attempts - 1:
            sleep(min(2 ** (i + 1), 8))
    raise Unavailable(reason)


def _money(v: Any, cents: bool = False) -> Optional[float]:
    if v in (None, ""):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x / 100, 2) if cents else x


def normalize_product(p: dict, cents: bool = False) -> dict:
    """products.json (prices as "12.99") and <handle>.js (prices in cents) -> one shape."""
    return {"handle": p.get("handle"), "title": p.get("title"), "updated_at": p.get("updated_at"),
            "variants": [{"id": str(v.get("id")), "title": v.get("title") or v.get("public_title"),
                          "available": v.get("available"), "price": _money(v.get("price"), cents),
                          "compare_at": _money(v.get("compare_at_price"), cents),
                          "updated_at": v.get("updated_at")} for v in p.get("variants") or []]}


def fetch(domain: str, hero_handles: Optional[list[str]] = None, max_pages: int = 10, limit: int = 250,
          pause: float = 0.5, sleep: Callable = time.sleep) -> list[dict]:
    """Normalized products, or raises Unavailable(reason)."""
    base = f"https://{domain}"
    if hero_handles:
        out = []
        for h in hero_handles:
            out.append(normalize_product(_get(f"{base}/products/{h}.js", sleep=sleep), cents=True))
            sleep(pause)
        return out
    products: list[dict] = []
    for page in range(1, max(1, min(max_pages, 10)) + 1):  # hard cap: 10 pages / 2,500 items
        data = _get(f"{base}/products.json", params={"limit": min(limit, 250), "page": page}, sleep=sleep)
        if not isinstance(data, dict) or not isinstance(data.get("products"), list):
            raise Unavailable("not_shopify (no products list)")
        batch = data["products"]
        products.extend(normalize_product(p) for p in batch)
        if len(batch) < min(limit, 250):
            break
        sleep(pause)
    return products[:2500]


def _recent(ts: Optional[str], today: date, days: int) -> bool:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc).date()
    except Exception:
        return False
    return d >= today - timedelta(days=days)


def _firm(v: dict, first_price: Optional[float]) -> bool:
    """No markdown vs compare_at_price, and no price cut since the stockout began."""
    p, c = v.get("price"), v.get("compare_at")
    if p is None:
        return False
    if c is not None and c > p:
        return False
    return first_price is None or p >= first_price - 0.005


def paid(v: dict) -> bool:
    """Pure: the variant has a real price (> 0). Free promotional items are ignored."""
    return isinstance(v.get("price"), (int, float)) and v["price"] > 0


def detect(products: list[dict], prev: dict, today: date, hero_handles: Optional[list[str]] = None,
           min_runs: int = 2, recent_days: int = 14) -> tuple[list[dict], dict]:
    """Pure. prev/new state: {"products": {handle: streak}, "variants": {variant_id: streak}},
    streak = {"first_out", "runs", "price", "title"}. Only items currently out are kept."""
    prev = prev or {}
    pp, pv = prev.get("products") or {}, prev.get("variants") or {}
    new = {"products": {}, "variants": {}}
    events: list[dict] = []
    hero = set(hero_handles or [])
    for p in products:
        vs = [v for v in p["variants"] if v.get("available") is not None and paid(v)]
        if not vs:
            continue  # no priced variants (free gift / sample): never a stockout
        h = p["handle"]
        all_out = all(v["available"] is False for v in vs)
        if all_out:
            old = pp.get(h)
            prices = [v["price"] for v in vs if v.get("price") is not None]
            first_price = old["price"] if old else (min(prices) if prices else None)
            firm = all(_firm(v, None) for v in vs) and (not prices or min(prices) >= (first_price or 0) - 0.005)
            fresh = (h in hero) or old is not None or _recent(p.get("updated_at"), today, recent_days) \
                or any(_recent(v.get("updated_at"), today, recent_days) for v in vs)
            if firm and fresh:
                s = {"first_out": old["first_out"] if old else today.isoformat(),
                     "runs": (old["runs"] + 1) if old else 1, "price": first_price, "title": p.get("title")}
                new["products"][h] = s
                if s["runs"] >= min_runs:
                    events.append({"kind": FULL, "handle": h, "title": p.get("title"), "variant": None,
                                   "runs": s["runs"], "price": first_price, "first_out": s["first_out"]})
            continue
        if h not in hero:
            continue
        for v in vs:
            if v["available"] is not False:
                continue
            old = pv.get(v["id"])
            first_price = old["price"] if old else v.get("price")
            if not _firm(v, first_price):
                continue  # clearance or price cut: not a demand stockout
            s = {"first_out": old["first_out"] if old else today.isoformat(),
                 "runs": (old["runs"] + 1) if old else 1, "price": first_price,
                 "title": f"{p.get('title')} / {v.get('title')}"}
            new["variants"][v["id"]] = s
            if s["runs"] >= min_runs:
                events.append({"kind": HERO, "handle": h, "title": p.get("title"), "variant": v.get("title"),
                               "runs": s["runs"], "price": first_price, "first_out": s["first_out"]})
    return events, new


def layer_a(company: dict, prev: dict, today: date, cfg: dict, sleep: Callable = time.sleep) -> dict:
    """{"status": "OK"|INVENTORY_UNAVAILABLE, "reason", "events", "state", "products"}."""
    try:
        products = fetch(company["shop_domain"], company.get("hero_handles"), cfg.get("max_pages", 10),
                         cfg.get("page_limit", 250), cfg.get("pause_seconds", 0.5), sleep=sleep)
    except Unavailable as exc:
        return {"status": INVENTORY_UNAVAILABLE, "reason": exc.reason, "events": [], "state": prev or {},
                "products": 0}
    events, new = detect(products, prev, today, company.get("hero_handles"), cfg.get("min_runs_out", 2),
                         cfg.get("recent_days", 14))
    return {"status": "OK", "reason": None, "events": events, "state": new, "products": len(products)}
