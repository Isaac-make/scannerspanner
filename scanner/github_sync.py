"""Push watchlist.json to GitHub from the local UI so the daily Action sees it.

Needs GITHUB_TOKEN (fine-grained PAT with Contents: read/write on this repo)
and GITHUB_REPOSITORY ("owner/repo"). Without them the UI only saves locally.
"""
from __future__ import annotations

import base64
import json

from . import http
from .config import env


def configured() -> bool:
    return bool(env("GITHUB_TOKEN") and env("GITHUB_REPOSITORY"))


def push_file(path_in_repo: str, content: str, message: str) -> str:
    repo, token = env("GITHUB_REPOSITORY"), env("GITHUB_TOKEN")
    url = f"https://api.github.com/repos/{repo}/contents/{path_in_repo}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    sha = None
    r = http.session().get(url, headers=headers, timeout=20)
    if r.status_code == 200:
        sha = r.json().get("sha")
    body = {"message": message, "content": base64.b64encode(content.encode()).decode()}
    if sha:
        body["sha"] = sha
    r = http.session().put(url, headers=headers, data=json.dumps(body), timeout=20)
    r.raise_for_status()
    return r.json()["commit"]["html_url"]
