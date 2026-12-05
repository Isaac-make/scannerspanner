"""Loads settings.yaml / watchlist.yaml and exposes repo paths."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = Path(os.environ.get("SCANNER_DATA_DIR", ROOT / "data"))


@lru_cache(maxsize=1)
def settings() -> dict[str, Any]:
    with open(CONFIG_DIR / "settings.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@lru_cache(maxsize=1)
def universe() -> list[dict[str, Any]]:
    with open(CONFIG_DIR / "universe.yaml", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("companies", []) or []


def env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None
