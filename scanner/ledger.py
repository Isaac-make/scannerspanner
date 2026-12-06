"""Paper ledger: every marker hit, appended once, so forward results can be checked honestly.

  data/paper_ledger.csv     append-only, one row per new hit
  data/paper_ledger.jsonl   append-only, same rows as JSON lines (plus evidence links)
  data/paper_ledger_review.json   rebuilt each run: 30/60/90-day forward returns per row
                                  (derived from the ledger; the ledger itself is never rewritten)

A (ticker, phrase) pair is logged again only after `markers.ledger_cooldown_days`, so a
hit that persists for a week is one paper trade, not seven.
"""
from __future__ import annotations

import csv
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .config import DATA_DIR

CSV_PATH = DATA_DIR / "paper_ledger.csv"
JSONL_PATH = DATA_DIR / "paper_ledger.jsonl"
REVIEW_PATH = DATA_DIR / "paper_ledger_review.json"
FIELDS = ["entry_date", "ticker", "phrase", "confidence", "matched_alias", "posts", "communities", "markers",
          "sources", "entry_price", "move_30d_pct", "flags", "alerted"]


def read(path: Path = CSV_PATH) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def recently_logged(rows: list[dict], ticker: str, phrase: str, today: date, cooldown_days: int) -> bool:
    for r in rows:
        if r["ticker"] == ticker and r["phrase"] == phrase:
            if (today - date.fromisoformat(r["entry_date"])).days < cooldown_days:
                return True
    return False


def to_row(hit: dict, today: date, alerted: bool) -> dict:
    return {"entry_date": today.isoformat(), "ticker": hit["ticker"], "phrase": hit["phrase"],
            "confidence": hit["confidence"], "matched_alias": hit.get("alias"), "posts": hit.get("posts"),
            "communities": len(hit.get("communities") or []), "markers": " ".join(hit.get("markers") or []),
            "sources": " ".join(hit.get("sources") or []), "entry_price": hit.get("entry_price"),
            "move_30d_pct": hit.get("move_30d_pct"), "flags": " ".join(hit.get("flags") or []),
            "alerted": "yes" if alerted else "no"}


def append(hits: list[dict], today: date, cooldown_days: int, alerted: set[str],
           csv_path: Path = CSV_PATH, jsonl_path: Path = JSONL_PATH) -> list[dict]:
    """Append new hits (skipping ones logged within the cooldown). Returns the rows written.
    Only ever opens the files in append mode."""
    existing = read(csv_path)
    rows = []
    for h in hits:
        if recently_logged(existing + rows, h["ticker"], h["phrase"], today, cooldown_days):
            continue
        rows.append(to_row(h, today, h["ticker"] in alerted))
    if not rows:
        return []
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    new = not csv_path.exists()
    with open(csv_path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)
    by_key = {(h["ticker"], h["phrase"]): h for h in hits}
    with open(jsonl_path, "a", encoding="utf-8") as f:
        for r in rows:
            h = by_key[(r["ticker"], r["phrase"])]
            f.write(json.dumps({**r, "communities_list": h.get("communities"), "examples": h.get("examples")},
                               default=str) + "\n")
    return rows


def forward(entry_price: Optional[float], closes: list[tuple[date, float]], entry: date, today: date,
            horizons=(30, 60, 90)) -> dict:
    """Pure: % return at each horizon from the logged entry price; 'pending' until the date passes."""
    out = {}
    pts = sorted(closes)
    for h in horizons:
        due = entry + timedelta(days=h)
        if not entry_price or entry_price <= 0:
            out[f"{h}d"] = None
        elif due > today:
            out[f"{h}d"] = "pending"
        else:
            px = [v for d, v in pts if d <= due]
            out[f"{h}d"] = round((px[-1] / entry_price - 1) * 100, 1) if px else None
    return out


def review(today: date, path: Path = CSV_PATH, out_path: Path = REVIEW_PATH) -> dict:
    """Recompute forward returns for every ledger row (one batched price download)."""
    rows = read(path)
    if not rows:
        return {"rows": [], "summary": {}}
    import yfinance as yf
    tickers = sorted({r["ticker"] for r in rows})
    start = min(date.fromisoformat(r["entry_date"]) for r in rows) - timedelta(days=5)
    closes: dict[str, list] = {t: [] for t in tickers}
    try:
        df = yf.download(tickers, start=start.isoformat(), end=(today + timedelta(days=1)).isoformat(),
                         interval="1d", group_by="ticker", progress=False, auto_adjust=False, threads=True,
                         timeout=20)
        for t in tickers:
            try:
                s = df[t]["Close"].dropna()
            except KeyError:
                s = df["Close"].dropna()
            closes[t] = [(ts.date(), float(v)) for ts, v in s.items()]
    except Exception:
        pass
    out_rows = []
    for r in rows:
        price = float(r["entry_price"]) if r.get("entry_price") not in (None, "", "None") else None
        fwd = forward(price, closes.get(r["ticker"], []), date.fromisoformat(r["entry_date"]), today)
        out_rows.append({**r, "forward": fwd})
    summary = {}
    for h in ("30d", "60d", "90d"):
        done = [x["forward"][h] for x in out_rows if isinstance(x["forward"][h], (int, float))]
        summary[h] = {"n": len(done), "avg_pct": round(sum(done) / len(done), 1) if done else None,
                      "hit_rate_pct": round(100 * sum(v > 0 for v in done) / len(done)) if done else None}
    data = {"as_of": today.isoformat(), "rows": out_rows, "summary": summary}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    return data
