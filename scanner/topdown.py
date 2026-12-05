"""Top-down sweep (Stock -> Trends) over the full consumer universe.

1. Volume screen: bulk-download ~4 months of daily bars for every stock in
   batches of 100 (a handful of requests) and flag unusual volume.
2. Brand search screen: Google Trends in 5-keyword batches. Volume-spike
   stocks go first; the rest of the universe rotates through a daily request
   budget (state in data/cache/topdown_state.json) so every brand is swept
   every few days without getting rate-limited.
Hits are promoted to full gate evaluation.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from .config import DATA_DIR, settings
from .models import Candidate
from .sources import trends

log = logging.getLogger(__name__)

STATE = DATA_DIR / "cache" / "topdown_state.json"


def volume_spikes(tickers: list[str], ratio: float, chunk: int = 100) -> dict[str, float]:
    import yfinance as yf
    spikes: dict[str, float] = {}
    for i in range(0, len(tickers), chunk):
        batch = tickers[i:i + chunk]
        try:
            df = yf.download(batch, period="4mo", interval="1d", group_by="ticker", threads=True,
                             progress=False, auto_adjust=False)
        except Exception as exc:
            log.warning("bulk download failed for batch %d: %s", i, exc)
            continue
        for t in batch:
            try:
                vol = (df[t]["Volume"] if len(batch) > 1 else df["Volume"]).dropna()
                if len(vol) < 40:
                    continue
                recent, base = vol.iloc[-5:].mean(), vol.iloc[-65:-5].mean()
                if base > 0 and recent / base >= ratio:
                    spikes[t] = round(float(recent / base), 2)
            except Exception:
                continue
        time.sleep(1.0)
    return spikes


def _load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"offset": 0}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def sweep(stocks: list[dict], deadline: float) -> tuple[list[Candidate], dict]:
    cfg, lb = settings()["topdown"], settings()["lookback"]
    tickers = [s["ticker"] for s in stocks]
    spikes = volume_spikes(tickers, cfg["volume_spike_ratio"])
    log.info("volume spikes: %d / %d", len(spikes), len(tickers))

    by_ticker = {s["ticker"]: s for s in stocks}
    state = _load_state()
    offset = state.get("offset", 0) % max(len(stocks), 1)
    rotation = stocks[offset:] + stocks[:offset]
    ordered = [by_ticker[t] for t in sorted(spikes, key=lambda t: -spikes[t])] + \
              [s for s in rotation if s["ticker"] not in spikes]

    # One keyword per stock per pass (its top brand term), geo by listing region.
    # Share classes (e.g. UA/UAA) share a brand; Trends rejects duplicate keywords in one request.
    queue, seen_kw = [], set()
    for s in ordered:
        if s.get("brands") and s["brands"][0].lower() not in seen_kw:
            seen_kw.add(s["brands"][0].lower())
            queue.append((s["brands"][0], s))
    hits: list[Candidate] = []
    requests_used, swept = 0, 0
    bs = cfg["trends_batch_size"]
    i = 0
    while i < len(queue) and requests_used < cfg["trends_request_budget"] and time.time() < deadline:
        geo = "GB" if queue[i][1].get("region") == "GB" else "US"
        batch = [q for q in queue[i:i + bs * 2] if ("GB" if q[1].get("region") == "GB" else "US") == geo][:bs]
        i += len(batch) if batch else 1
        if not batch:
            continue
        series_map = trends.batch_interest([kw for kw, _ in batch], geo,
                                           days=lb["window_days"] + lb["baseline_days"])
        requests_used += 1
        if series_map is None:
            continue
        for kw, stock in batch:
            swept += 1
            m = trends.surge_metrics(series_map.get(kw, []), datetime.now(timezone.utc).date(), lb)
            if m.get("ok") and m["surge_pct"] >= cfg["prescreen_surge_pct"] and m["peak_age_days"] <= lb["window_days"]:
                c = Candidate(product=kw, ticker=stock["ticker"], company=stock.get("name"),
                              relationship="owner", origin="topdown")
                c.notes.append(f"topdown prescreen {geo} surge {m['surge_pct']}%"
                               + (f", volume x{spikes[stock['ticker']]}" if stock["ticker"] in spikes else ""))
                hits.append(c)
    rotated = sum(1 for _, s in queue[:i] if s["ticker"] not in spikes)
    state["offset"] = (offset + rotated) % max(len(stocks), 1)
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    _save_state(state)
    stats = {"universe": len(stocks), "volume_spikes": len(spikes), "brands_swept": swept,
             "trends_requests": requests_used, "promoted": len(hits[: cfg["max_promoted"]])}
    return hits[: cfg["max_promoted"]], stats
