"""Plain data containers shared across the pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

PASS = "PASS"
FAIL = "FAIL"
NO_DATA = "NO_DATA"  # treated as FAIL (fail-closed), but labelled so you can see why
# A source was rate-limited (429) after backoff. Not a rejection: the candidate
# can't pass yet, so it goes to the retry queue and is re-checked.
DATA_UNAVAILABLE_RETRY = "DATA_UNAVAILABLE_RETRY"


@dataclass
class GateResult:
    name: str
    status: str  # PASS | FAIL | NO_DATA | DATA_UNAVAILABLE_RETRY
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status == PASS


@dataclass
class Candidate:
    product: str
    ticker: Optional[str] = None
    company: Optional[str] = None
    relationship: str = "unknown"  # owner | licensor | private | unknown
    msrp: Optional[float] = None
    msrp_source: str = "none"  # watchlist | manual | llm_estimate | none
    retailer_urls: list[str] = field(default_factory=list)
    asin_us: Optional[str] = None
    asin_uk: Optional[str] = None
    origin: str = "watchlist"  # watchlist | reddit | trends | manual
    notes: list[str] = field(default_factory=list)


UNDENIABLE = "UNDENIABLE"
CONTRARIAN_TURNAROUND = "CONTRARIAN_TURNAROUND"
LATE_ENTRY = "LATE_ENTRY"
REJECTED = "REJECTED"
ALERTABLE = {UNDENIABLE, CONTRARIAN_TURNAROUND}

PRICE_GUARDRAIL = "Don't-chase price guardrail"


@dataclass
class Evaluation:
    candidate: Candidate
    gates: list[GateResult] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    as_of: Optional[str] = None  # None = live scan

    @property
    def verdict(self) -> str:
        if not self.gates:
            return REJECTED
        failed = [g for g in self.gates if not g.passed]
        hard = [g for g in failed if g.status != DATA_UNAVAILABLE_RETRY and g.name != PRICE_GUARDRAIL]
        if hard:
            return REJECTED  # proven failure: rate limits elsewhere don't matter
        if any(g.status == DATA_UNAVAILABLE_RETRY for g in failed):
            return DATA_UNAVAILABLE_RETRY  # nothing disproven, but couldn't finish: re-check
        if failed:
            # Everything passed except the price guardrail -> real signal, but too late.
            return LATE_ENTRY
        return CONTRARIAN_TURNAROUND if CONTRARIAN_TURNAROUND in self.flags else UNDENIABLE

    @property
    def alertable(self) -> bool:
        return self.verdict in ALERTABLE

    @property
    def needs_retry(self) -> bool:
        return self.verdict == DATA_UNAVAILABLE_RETRY

    @property
    def undeniable(self) -> bool:
        return self.alertable

    @property
    def first_failure(self) -> Optional[GateResult]:
        return next((g for g in self.gates if not g.passed), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "as_of": self.as_of,
            "flags": self.flags,
            "candidate": asdict(self.candidate),
            "metrics": self.metrics,
            "gates": [asdict(g) for g in self.gates],
        }
