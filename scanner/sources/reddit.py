"""Reddit search via the official API (app-only OAuth).

Set REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET (a free "script" app at
https://www.reddit.com/prefs/apps). Without them we try the public JSON
endpoint, which Reddit frequently blocks from cloud IPs -> NO_DATA.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

from .. import http
from ..config import env
from .text import mentions_phrase

log = logging.getLogger(__name__)

_token: Optional[str] = None
_token_expiry = 0.0


def _oauth_token() -> Optional[str]:
    global _token, _token_expiry
    cid, secret = env("REDDIT_CLIENT_ID"), env("REDDIT_CLIENT_SECRET")
    if not (cid and secret):
        return None
    if _token and time.time() < _token_expiry - 60:
        return _token
    try:
        resp = http.session().post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(cid, secret),
            data={"grant_type": "client_credentials"},
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        _token = body["access_token"]
        _token_expiry = time.time() + int(body.get("expires_in", 3600))
        return _token
    except Exception as exc:
        log.warning("Reddit OAuth failed: %s", exc)
        return None


def _get(path: str, params: dict) -> Optional[dict]:
    token = _oauth_token()
    try:
        if token:
            resp = http.get(
                f"https://oauth.reddit.com{path}",
                params={**params, "raw_json": 1},
                headers={"Authorization": f"bearer {token}"},
            )
        else:
            resp = http.get(f"https://www.reddit.com{path}.json", params={**params, "raw_json": 1})
        return resp.json()
    except Exception as exc:
        log.warning("Reddit %s failed: %s", path, exc)
        return None
    finally:
        http.polite_sleep(1.1)


def _posts(listing: Optional[dict]) -> list[dict]:
    if not listing:
        return []
    out = []
    for child in listing.get("data", {}).get("children", []):
        d = child.get("data", {})
        out.append(
            {
                "title": d.get("title", ""),
                "text": d.get("selftext", "")[:2000],
                "subreddit": d.get("subreddit", ""),
                "score": int(d.get("score", 0)),
                "comments": int(d.get("num_comments", 0)),
                "created": datetime.fromtimestamp(d.get("created_utc", 0), tz=timezone.utc),
                "url": "https://www.reddit.com" + d.get("permalink", ""),
            }
        )
    return out


def search_posts(query: str) -> Optional[list[dict]]:
    """Posts from the last month whose title/body actually mentions `query`."""
    posts: list[dict] = []
    after = None
    for page in range(3):  # up to 300 newest posts, enough to cover a 30-day window
        params = {"q": f'"{query}"', "sort": "new", "t": "month", "limit": 100, "type": "link"}
        if after:
            params["after"] = after
        listing = _get("/search", params)
        if listing is None:
            return None if page == 0 else posts
        posts.extend(_posts(listing))
        after = listing.get("data", {}).get("after")
        if not after:
            break
    return [p for p in posts if mentions_phrase(p["title"] + " " + p["text"], query)]


def top_posts(subreddit: str, period: str = "week", limit: int = 50) -> list[dict]:
    return _posts(_get(f"/r/{subreddit}/top", {"t": period, "limit": limit}))
