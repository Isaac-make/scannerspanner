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
from .sources.ratelimit import RateLimited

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
    # Priority: brands a rate-limit blocked last run, then volume spikes, then the rotation.
    carried = [by_ticker[t] for t in state.get("retry_tickers", []) if t in by_ticker]
    ordered = carried + [by_ticker[t] for t in sorted(spikes, key=lambda t: -spikes[t])] + rotation

    # One keyword per stock per pass (its top brand term), geo by listing region.
    # Share classes (e.g. UA/UAA) share a brand; Trends rejects duplicate keywords in one request.
    queue, seen_kw, seen_t = [], set(), set()
    for s in ordered:
        if s["ticker"] in seen_t or not s.get("brands") or s["brands"][0].lower() in seen_kw:
            continue
        seen_t.add(s["ticker"])
        seen_kw.add(s["brands"][0].lower())
        queue.append((s["brands"][0], s))

    # Batches never mix regions; keep overall priority order by each batch's first position.
    bs = cfg["trends_batch_size"]
    batches = []
    for geo in ("US", "GB"):
        items = [(pos, kw, s) for pos, (kw, s) in enumerate(queue)
                 if ("GB" if s.get("region") == "GB" else "US") == geo]
        for j in range(0, len(items), bs):
            chunk = items[j:j + bs]
            batches.append((chunk[0][0], geo, [(kw, s) for _, kw, s in chunk]))
    batches.sort(key=lambda b: b[0])

    hits: list[Candidate] = []
    requests_used, swept = 0, 0
    processed: set[str] = set()
    rate_limited: list[str] = []
    for _, geo, batch in batches:
        if requests_used >= cfg["trends_request_budget"] or time.time() >= deadline:
            break
        requests_used += 1
        try:
            series_map = trends.batch_interest([kw for kw, _ in batch], geo,
                                               days=lb["window_days"] + lb["baseline_days"])
        except RateLimited:
            # Not checked != not trending: these go to the front of the next run.
            rate_limited.extend(s["ticker"] for _, s in batch)
            processed.update(s["ticker"] for _, s in batch)
            continue
        processed.update(s["ticker"] for _, s in batch)
        if series_map is None:
            continue
        for kw, stock in batch:
            swept += 1
            m = trends.surge_metrics(series_map.get(kw, []), datetime.now(timezone.utc).date(), lb)
            passes, _route = trends.trend_passes(m, settings()["velocity"], surge_min=cfg["prescreen_surge_pct"])
            if passes:
                c = Candidate(product=kw, ticker=stock["ticker"], company=stock.get("name"),
                              relationship="owner", origin="topdown")
                c.notes.append(f"topdown prescreen {geo} surge {m['surge_pct']}%"
                               + (f", volume x{spikes[stock['ticker']]}" if stock["ticker"] in spikes else ""))
                hits.append(c)
    # Advance the rotation past the leading run of rotation stocks that got a request.
    rotated = 0
    for s in rotation:
        if s["ticker"] in processed:
            rotated += 1
        elif s["ticker"] in spikes or s["ticker"] in state.get("retry_tickers", []) or not s.get("brands"):
            rotated += 1  # handled via another lane / nothing to search
        else:
            break
    state["offset"] = (offset + rotated) % max(len(stocks), 1)
    state["retry_tickers"] = list(dict.fromkeys(rate_limited))
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    _save_state(state)
    stats = {"universe": len(stocks), "volume_spikes": len(spikes), "brands_swept": swept,
             "trends_requests": requests_used, "rate_limited_brands_carried": len(rate_limited),
             "promoted": len(hits[: cfg["max_promoted"]])}
    return hits[: cfg["max_promoted"]], stats
