"""Per-run context: the as-of date (live or backtest) plus memoised lookups so
several gates can share one fetch."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from .config import settings
from .sources import fundamentals, stockouts

_SUFFIX = re.compile(r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|holdings|group|plc|ltd|limited|"
                     r"brands|international|n\.?v|s\.?a)\.?$", re.I)


def short_company(name: Optional[str]) -> str:
    if not name:
        return ""
    n = re.sub(r"^the\s+", "", name.strip(), flags=re.I)
    n = re.sub(r"\(.*?\)", "", n).strip()
    for _ in range(3):
        n2 = _SUFFIX.sub("", n).strip()
        if n2 == n:
            break
        n = n2
    return n


@dataclass
class Context:
    as_of: Optional[date] = None  # None = live
    cfg: dict[str, Any] = field(default_factory=settings)
    _cache: dict[str, Any] = field(default_factory=dict)
    # sources that hit persistent 429s for the candidate being evaluated
    rate_limited: set = field(default_factory=set)

    @property
    def live(self) -> bool:
        return self.as_of is None

    @property
    def day(self) -> date:
        return self.as_of or datetime.now(timezone.utc).date()

    @property
    def end_dt(self) -> datetime:
        return datetime.combine(self.day, time(23, 59), tzinfo=timezone.utc)

    @property
    def news_end(self) -> Optional[date]:
        return self.as_of

    def memo(self, key: str, fn):
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    def snapshot(self, ticker: str) -> dict:
        return self.memo(f"snap:{ticker}", lambda: fundamentals.snapshot(ticker, self.as_of))

    def reddit_posts(self, product: str) -> Optional[list[dict]]:
        from .sources import reddit
        return self.memo(f"reddit:{product}", lambda: reddit.search_posts(
            product, self.as_of, self.cfg["lookback"]["window_days"]))

    def stockout_reports(self, product: str) -> Optional[list[dict]]:
        retailers = sorted(set(self.cfg["scarcity"]["major_retailers"]) |
                           set(self.cfg["mass_market"]["mass_retailers"]))
        return self.memo(f"stock:{product}", lambda: stockouts.collect(
            product, retailers, self.as_of, self.cfg["lookback"]["window_days"], self.rate_limited,
            reddit_posts=lambda: self.reddit_posts(product)))

    def price_return(self, ticker: str, days: int) -> Optional[float]:
        """% change from `days` calendar days before the as-of date to the as-of date."""
        def calc():
            now = fundamentals.close_on_or_before(ticker, self.day)
            then = fundamentals.close_on_or_before(ticker, self.day - timedelta(days=days))
            if not now or not then or then[1] <= 0:
                return None
            return round((now[1] / then[1] - 1) * 100, 1)
        return self.memo(f"ret:{ticker}:{days}", calc)
