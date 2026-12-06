"""Consumer tags -> tickers (config/tags.yaml).

A tag is the thing consumers search for and talk about:
  sku         a specific product ("Halo Glow")
  habit       a behaviour ("cold plunge")
  ingredient  an input that shows up across products ("beef tallow")
  venue       a place or format ("Trader Joe's")

Each tag maps to one or more tickers with
  role      owner | licensor | supplier | retailer   (how the company touches the tag)
  exposure  high | medium | diluted                  (how much of the company the tag can move)

`seed_from_universe()` builds the initial file mechanically from config/universe.yaml:
every listed product (or, when a company lists none, each brand) becomes an `sku` tag.
Exposure is a brand-count heuristic only (1 brand = high, 2-3 = medium, 4+ = diluted)
and is marked `exposure_basis: brand_count`, so it can be told apart from a judgement
someone wrote by hand. Nothing in the seed claims demand exists.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .config import CONFIG_DIR

TAGS_FILE = CONFIG_DIR / "tags.yaml"
TYPES = ("sku", "habit", "ingredient", "venue")
ROLES = ("owner", "licensor", "supplier", "retailer")
EXPOSURES = ("high", "medium", "diluted")
EXPOSURE_WEIGHT = {"high": 1.0, "medium": 0.6, "diluted": 0.3}
# brand_count: seeded heuristic; unverified: judgement with no revenue evidence yet;
# segment_revenue: backed by reported segment revenue
EXPOSURE_BASES = ("brand_count", "unverified", "segment_revenue")
SOURCES = ("manual", "auto")  # auto = written by the weekly auto_seed job; manual rows are never touched


def exposure_from_brand_count(n_brands: int) -> str:
    if n_brands <= 1:
        return "high"
    if n_brands <= 3:
        return "medium"
    return "diluted"


def seed_from_universe(companies: list[dict]) -> list[dict]:
    """Pure: universe.yaml companies -> tag entries (no demand claims, see module doc)."""
    tags: dict[str, dict] = {}
    for co in companies:
        ticker = co.get("ticker")
        if not ticker:
            continue
        brands = co.get("brands") or []
        link = {"ticker": ticker.upper(), "role": co.get("relationship") or "owner",
                "exposure": exposure_from_brand_count(len(brands)), "exposure_basis": "brand_count"}
        items = [(p["name"], p) for p in (co.get("products") or []) if p.get("name")]
        if not items:
            items = [(b, {}) for b in brands]
        for name, prod in items:
            entry = tags.setdefault(name.lower(), {"tag": name, "type": "sku", "tickers": []})
            if all(t["ticker"] != link["ticker"] for t in entry["tickers"]):
                entry["tickers"].append(dict(link))
            for key in ("msrp", "retailer_urls", "asin_us", "asin_uk"):
                if prod.get(key) and key not in entry:
                    entry[key] = prod[key]
    return list(tags.values())


def validate(entries: list[dict]) -> list[str]:
    """Problems found in a tags list (empty = valid)."""
    errs = []
    seen = set()
    for i, e in enumerate(entries):
        name = e.get("tag")
        where = f"tags[{i}] ({name!r})"
        if not name:
            errs.append(f"{where}: missing 'tag'")
            continue
        if name.lower() in seen:
            errs.append(f"{where}: duplicate tag")
        seen.add(name.lower())
        if e.get("type") not in TYPES:
            errs.append(f"{where}: type must be one of {TYPES}")
        if not e.get("tickers"):
            errs.append(f"{where}: needs at least one ticker")
        for t in e.get("tickers") or []:
            if not t.get("ticker"):
                errs.append(f"{where}: ticker entry without 'ticker'")
            if t.get("role") not in ROLES:
                errs.append(f"{where}: {t.get('ticker')} role must be one of {ROLES}")
            if t.get("exposure") not in EXPOSURES:
                errs.append(f"{where}: {t.get('ticker')} exposure must be one of {EXPOSURES}")
            if t.get("exposure_basis", "unverified") not in EXPOSURE_BASES:
                errs.append(f"{where}: {t.get('ticker')} exposure_basis must be one of {EXPOSURE_BASES}")
        if e.get("source", "manual") not in SOURCES:
            errs.append(f"{where}: source must be one of {SOURCES}")
        if e.get("source") == "auto" and any(t.get("exposure_basis") != "unverified" for t in e.get("tickers") or []):
            errs.append(f"{where}: auto-seeded rows must use exposure_basis: unverified")
    return errs


def load(path: Path = TAGS_FILE) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("tags") or []
    errs = validate(entries)
    if errs:
        raise ValueError("config/tags.yaml is invalid:\n  " + "\n  ".join(errs))
    return entries


def find(tag: str, entries: list[dict] | None = None) -> dict | None:
    entries = load() if entries is None else entries
    return next((e for e in entries if e["tag"].lower() == tag.strip().lower()), None)


def primary_ticker(entry: dict) -> dict:
    """The ticker the tag can move most (highest exposure, owners first)."""
    order = {x: i for i, x in enumerate(EXPOSURES)}
    return sorted(entry["tickers"], key=lambda t: (order.get(t["exposure"], 9), t["role"] != "owner"))[0]
