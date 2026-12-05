"""Small text helpers used to decide whether a piece of text mentions a product."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    text = text.lower().replace("’", "'").replace("‘", "'")
    text = re.sub(r"[^a-z0-9' ]+", " ", text)
    return _WS.sub(" ", text).strip()


def mentions_phrase(text: str, phrase: str) -> bool:
    """Whole-phrase, case/punctuation-insensitive match."""
    p = normalize(phrase)
    if not p:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", normalize(text)) is not None


def velocity(timestamps: list[datetime], now: datetime | None = None, split_days: int = 14,
             window_days: int = 30) -> dict:
    """Items/day in the last `split_days` vs. the rest of the window."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=window_days)
    split = now - timedelta(days=split_days)
    in_window = [t for t in timestamps if t >= start]
    recent = [t for t in in_window if t >= split]
    older = [t for t in in_window if t < split]
    recent_rate = len(recent) / split_days
    older_rate = len(older) / max(window_days - split_days, 1)
    ratio = recent_rate / older_rate if older_rate > 0 else (float("inf") if recent else 0.0)
    return {
        "window_count": len(in_window),
        "recent_count": len(recent),
        "older_count": len(older),
        "velocity_ratio": round(ratio, 2) if ratio != float("inf") else "new",
        "_ratio_value": ratio,
    }
