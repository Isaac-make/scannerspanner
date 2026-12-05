"""Optional Claude helper (only used when ANTHROPIC_API_KEY is set).

It does two jobs the deterministic code can't: pull branded product names out
of messy Reddit titles / rising search queries, and name the PUBLIC parent
company of a brand. Every answer is advisory: tickers are re-verified against
live market data, and LLM-estimated MSRPs are labelled as estimates.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from .config import env, settings

log = logging.getLogger(__name__)

PRODUCT_SCHEMA = {
    "type": "object",
    "properties": {
        "products": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "product": {"type": "string", "description": "Specific product name as consumers search it"},
                    "brand": {"type": "string"},
                    "parent_company": {"type": "string"},
                    "ticker": {"type": "string", "description": "Primary US ticker, or empty if private"},
                    "relationship": {"type": "string", "enum": ["owner", "licensor", "private", "unknown"]},
                    "msrp_usd": {"type": "number", "description": "Typical US retail price, 0 if unknown"},
                },
                "required": ["product", "brand", "parent_company", "ticker", "relationship", "msrp_usd"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["products"],
    "additionalProperties": False,
}

SYSTEM = (
    "You help a stock researcher map viral consumer products to the public companies that sell them. "
    "Only include specific, branded physical consumer products (not memes, people, shows, or generic "
    "categories). For each, name the brand owner. If the brand is privately held, set relationship "
    "'private' and ticker ''. If a public company only licenses the brand name to someone else and "
    "collects royalties, set relationship 'licensor'. Set relationship 'owner' only when the public "
    "company designs/sells the product and books its revenue. Give the primary US-listed ticker (an ADR "
    "or OTC ticker is fine). If you are not confident about any field, use 'unknown', '' or 0 rather "
    "than guessing."
)


def available() -> bool:
    return env("ANTHROPIC_API_KEY") is not None


def _call(user: str) -> Optional[list[dict]]:
    if not available():
        return None
    try:
        import anthropic
    except ImportError:
        log.warning("anthropic package not installed")
        return None
    cfg = settings()["llm"]
    client = anthropic.Anthropic()
    kwargs = dict(
        model=cfg["model"],
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": cfg.get("effort", "medium"),
                       "format": {"type": "json_schema", "schema": PRODUCT_SCHEMA}},
    )
    try:
        try:
            # Server-side fallback: if a safety classifier declines, another model continues.
            resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                               fallbacks="default", **kwargs)
        except (TypeError, anthropic.BadRequestError):
            resp = client.messages.create(**kwargs)
    except anthropic.RateLimitError as exc:
        log.warning("Claude rate-limited: %s", exc)
        return None
    except anthropic.APIStatusError as exc:
        log.warning("Claude API error %s: %s", exc.status_code, exc)
        return None
    except anthropic.APIConnectionError as exc:
        log.warning("Claude connection error: %s", exc)
        return None

    if resp.stop_reason == "refusal":
        log.warning("Claude declined the request")
        return None
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    try:
        return json.loads(text).get("products", [])
    except json.JSONDecodeError:
        log.warning("Claude returned unparseable JSON")
        return None


def extract_products(snippets: list[str]) -> list[dict]:
    if not snippets:
        return []
    joined = "\n".join(f"- {s[:300]}" for s in snippets[:150])
    out = _call("These are this week's trending shopping posts and rising search queries (US + UK). "
                "List the distinct viral branded products they mention:\n" + joined)
    return out or []


def resolve_product(product: str) -> Optional[dict]:
    out = _call(f"Identify the brand owner and public parent company for this product: {product!r}. "
                "Return exactly one item.")
    return out[0] if out else None


BRANDS_SCHEMA = {
    "type": "object",
    "properties": {"companies": {"type": "array", "items": {
        "type": "object",
        "properties": {"ticker": {"type": "string"},
                       "brands": {"type": "array", "items": {"type": "string"}}},
        "required": ["ticker", "brands"], "additionalProperties": False}}},
    "required": ["companies"], "additionalProperties": False,
}


def flagship_brands(companies: list[tuple[str, str]]) -> dict[str, list[str]]:
    """{ticker: [consumer-facing brand / product names people actually search]} (monthly enrichment)."""
    if not available() or not companies:
        return {}
    import anthropic
    cfg = settings()["llm"]
    listing = "\n".join(f"{t}: {n}" for t, n in companies)
    try:
        resp = anthropic.Anthropic().messages.create(
            model=cfg["model"], max_tokens=16000,
            messages=[{"role": "user", "content":
                       "For each listed company, give up to 5 consumer-facing brand or flagship product names "
                       "that shoppers type into Google (e.g. 'HEYDUDE', 'Halo Glow'). Use an empty list for "
                       "companies with no consumer brands or that you don't recognise. Don't guess.\n" + listing}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": BRANDS_SCHEMA}},
        )
    except anthropic.APIError as exc:
        log.warning("flagship_brands failed: %s", exc)
        return {}
    if resp.stop_reason == "refusal":
        return {}
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    try:
        return {c["ticker"]: c["brands"] for c in json.loads(text).get("companies", [])}
    except json.JSONDecodeError:
        return {}
