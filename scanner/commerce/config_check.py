"""Startup validation of config/universe.yaml: runs before any network call and fails fast
with every problem listed, so a typo never silently drops a ticker from the scan."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

CHANNELS = ("SHOPIFY", "WHOLESALE_ONLY")
GEOS = ("GB", "US")
# ISO 4217 codes the scanner can size in, plus London pence quotes (GBp / GBX).
CURRENCIES = {"USD", "GBP", "GBp", "GBX", "EUR", "CAD", "AUD", "CHF", "SEK", "NOK", "DKK", "JPY"}
UK_QUOTES = {"GBP", "GBp", "GBX"}
RELATIONSHIPS = ("owner", "licensor")
REQUIRED = ("ticker", "name", "relationship", "currency", "channel", "geo")  # `channel` is the channel_type
DOMAIN_RE = re.compile(r"^(?!https?://)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9\-]*$")


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("config/universe.yaml is invalid:\n  - " + "\n  - ".join(errors))


def validate(companies: Any) -> list[str]:
    """Pure: every problem found, as readable messages (empty list = valid)."""
    if not isinstance(companies, list) or not companies:
        return ["`companies:` must be a non-empty list"]
    errs: list[str] = []
    seen: set[str] = set()
    for i, co in enumerate(companies):
        where = f"companies[{i}]" + (f" ({co.get('ticker')})" if isinstance(co, dict) and co.get("ticker") else "")
        if not isinstance(co, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        for k in REQUIRED:
            if co.get(k) in (None, ""):
                errs.append(f"{where}: missing required field `{k}`")
        t = str(co.get("ticker") or "")
        if t:
            if t != t.upper() or not re.fullmatch(r"[A-Z0-9.\-]+", t):
                errs.append(f"{where}: ticker must be upper-case letters/digits (e.g. ELF, GRG.L), got {t!r}")
            if t in seen:
                errs.append(f"{where}: duplicate ticker {t}")
            seen.add(t)
        rel = co.get("relationship")
        if rel not in (None, "") and rel not in RELATIONSHIPS:
            errs.append(f"{where}: relationship must be one of {RELATIONSHIPS}, got {rel!r}")
        ch = co.get("channel")
        if ch not in (None, "") and ch not in CHANNELS:
            errs.append(f"{where}: invalid channel mode {ch!r}; use one of {CHANNELS}")
        cur = co.get("currency")
        if cur not in (None, "") and cur not in CURRENCIES:
            errs.append(f"{where}: invalid currency code {cur!r}; use one of {sorted(CURRENCIES)}")
        if t.endswith(".L") and cur not in (None, "") and cur not in UK_QUOTES:
            errs.append(f"{where}: London listing must quote in GBP, GBp or GBX, got {cur!r}")
        geo = co.get("geo")
        if geo not in (None, "") and geo not in GEOS:
            errs.append(f"{where}: geo must be one of {GEOS}, got {geo!r}")
        elif t.endswith(".L") and geo not in (None, "", "GB"):
            errs.append(f"{where}: London listing must use geo GB, got {geo!r}")
        asof = co.get("trailing_revenue_as_of")
        if asof not in (None, ""):
            try:
                date.fromisoformat(str(asof))
            except ValueError:
                errs.append(f"{where}: trailing_revenue_as_of must be YYYY-MM-DD, got {asof!r}")
        if ch == "SHOPIFY":
            dom = co.get("shop_domain")
            if not dom:
                errs.append(f"{where}: channel SHOPIFY needs `shop_domain` (e.g. shop.example.com)")
            elif not DOMAIN_RE.match(str(dom)):
                errs.append(f"{where}: shop_domain must be a bare host name like brand.com, got {dom!r}")
        for h in co.get("hero_handles") or []:
            if not HANDLE_RE.match(str(h)):
                errs.append(f"{where}: hero handle {h!r} is not a Shopify product handle")
        tr = co.get("trailing_revenue")
        if tr is not None:
            if not isinstance(tr, (int, float)) or tr <= 0:
                errs.append(f"{where}: trailing_revenue must be a positive number")
            if not co.get("trailing_revenue_currency"):
                errs.append(f"{where}: trailing_revenue needs `trailing_revenue_currency`")
        if t.endswith(".L") and (tr is None or co.get("trailing_revenue_currency") != "GBP"
                                 or not co.get("trailing_revenue_as_of")):
            errs.append(f"{where}: London listing needs trailing_revenue in GBP with trailing_revenue_as_of "
                        "(SEC XBRL has no figure for it)")
        trc = co.get("trailing_revenue_currency")
        if trc not in (None, "") and trc not in CURRENCIES - {"GBp", "GBX"}:
            errs.append(f"{where}: invalid trailing_revenue_currency {trc!r}")
        if co.get("search_terms") is not None and not (
                isinstance(co["search_terms"], list) and all(isinstance(x, str) and x.strip() for x in co["search_terms"])):
            errs.append(f"{where}: search_terms must be a list of non-empty strings")
    return errs


def check(companies: Any) -> None:
    errs = validate(companies)
    if errs:
        raise ConfigError(errs)
