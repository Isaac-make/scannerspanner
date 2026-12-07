"""Paper ledger: every marker / commerce hit, logged once, so forward results can be checked honestly.

  data/paper_ledger.csv     one row per new hit; existing rows are never changed or removed
  data/paper_ledger.jsonl   same rows as JSON lines (plus evidence links)
  Both are written atomically (temp file + os.replace, see scanner.state), so a crash mid-write
  leaves the previous ledger intact. Rows written before a column was added read back with "".
  data/paper_ledger_review.json   rebuilt each run: 30/60/90-day forward returns per row
                                  (derived from the ledger; the ledger itself is never rewritten)

A (ticker, phrase) pair is logged again only after `markers.ledger_cooldown_days`, so a
hit that persists for a week is one paper trade, not seven.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from . import csvlog
from .config import DATA_DIR
from .state import atomic_write_text

CSV_PATH = DATA_DIR / "paper_ledger.csv"
JSONL_PATH = DATA_DIR / "paper_ledger.jsonl"
REVIEW_PATH = DATA_DIR / "paper_ledger_review.json"
FIELDS = ["entry_date", "ticker", "phrase", "confidence", "matched_alias", "posts", "communities", "markers",
          "sources", "entry_price", "move_30d_pct", "flags", "alerted",
          # commerce-first columns (blank for marker rows)
          "layer", "revenue_band", "revenue_source", "next_earnings", "t48_exit", "target_shares", "quote_currency",
          "squeeze",  # [SQUEEZE_TENSION: ..] / NO_TENSION / DATA_MISSING (blank for rows written before it)
          "alert_utc"]  # when the alert was raised (UTC); the scorecard enters on the next close after it
EXTRA = FIELDS[FIELDS.index("layer"):]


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
    row = {"entry_date": today.isoformat(), "ticker": hit["ticker"], "phrase": hit["phrase"],
           "confidence": hit["confidence"], "matched_alias": hit.get("alias"), "posts": hit.get("posts"),
           "communities": len(hit.get("communities") or []), "markers": " ".join(hit.get("markers") or []),
           "sources": " ".join(hit.get("sources") or []), "entry_price": hit.get("entry_price"),
           "move_30d_pct": hit.get("move_30d_pct"), "flags": " ".join(hit.get("flags") or []),
           "alerted": "yes" if alerted else "no"}
    row.update({k: hit.get(k) for k in EXTRA})
    return row


def _csv_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows([{k: ("" if r.get(k) is None else r.get(k)) for k in FIELDS} for r in rows])
    return buf.getvalue()


def append(hits: list[dict], today: date, cooldown_days: int, alerted: set[str],
           csv_path: Path = CSV_PATH, jsonl_path: Path = JSONL_PATH) -> list[dict]:
    """Add new hits (skipping ones logged within the cooldown). Returns the rows written.
    Existing rows are carried over unchanged; the write is atomic."""
    existing = read(csv_path)
    rows = []
    for h in hits:
        if recently_logged(existing + rows, h["ticker"], h["phrase"], today, cooldown_days):
            continue
        rows.append(to_row(h, today, h["ticker"] in alerted))
    if not rows:
        return []
    # Rewrite (old rows unchanged + new rows) into a temp file, then os.replace: atomic.
    header, _ = csvlog.read(csv_path)  # keep columns other writers added (scorecard forward returns)
    atomic_write_text(csv_path, csvlog.render(csvlog.union(header, FIELDS), existing + rows))
    by_key = {(h["ticker"], h["phrase"]): h for h in hits}
    old_jsonl = jsonl_path.read_text(encoding="utf-8") if jsonl_path.exists() else ""
    if old_jsonl and not old_jsonl.endswith("\n"):
        old_jsonl += "\n"
    new_lines = "".join(json.dumps({**r, "communities_list": by_key[(r["ticker"], r["phrase"])].get("communities"),
                                    "examples": by_key[(r["ticker"], r["phrase"])].get("examples")},
                                   default=str) + "\n" for r in rows)
    atomic_write_text(jsonl_path, old_jsonl + new_lines)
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
    atomic_write_text(out_path, json.dumps(data, indent=1, default=str))
    return data
