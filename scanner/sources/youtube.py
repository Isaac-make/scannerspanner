"""YouTube Data API v3 (optional, set YOUTUBE_API_KEY). Counts videos published
about the product in the last 30 days, split into two 15-day halves for velocity.
Each search costs 100 quota units (10,000/day free)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from .. import http
from ..config import env

log = logging.getLogger(__name__)


def _count(query: str, after: datetime, before: datetime, key: str) -> Optional[int]:
    try:
        data = http.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "part": "id",
                "q": f'"{query}"',
                "type": "video",
                "publishedAfter": after.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "publishedBefore": before.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "maxResults": 50,
                "key": key,
            },
        ).json()
        return int(data.get("pageInfo", {}).get("totalResults", 0))
    except Exception as exc:
        log.warning("YouTube search failed for %r: %s", query, exc)
        return None


def video_counts(query: str, window_days: int = 30, split_days: int = 14,
                 end: Optional[datetime] = None) -> Optional[dict]:
    key = env("YOUTUBE_API_KEY")
    if not key:
        return None
    now = end or datetime.now(timezone.utc)
    split = now - timedelta(days=split_days)
    start = now - timedelta(days=window_days)
    recent = _count(query, split, now, key)
    older = _count(query, start, split, key)
    if recent is None or older is None:
        return None
    recent_rate = recent / split_days
    older_rate = older / max(window_days - split_days, 1)
    ratio = recent_rate / older_rate if older_rate else (float("inf") if recent else 0.0)
    return {"window_count": recent + older, "recent_count": recent, "older_count": older,
            "_ratio_value": ratio,
            "velocity_ratio": round(ratio, 2) if ratio != float("inf") else "new"}
