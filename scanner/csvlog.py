"""Header-preserving CSV ledgers (stdlib only).

Every ledger keeps the columns its file already has: an append never drops a column another
writer added (the scorecard's forward-return columns), and a writer with a new column of its own
extends the header instead of shifting rows. A row's identity is its values in the non-scorecard
columns, so a row the scorecard filled in later is the same row, never a duplicate.

The same merge rule lives in .github/actions/commit-data/merge3.py (which must not import the
scanner package); tests/test_scorecard.py checks the two agree.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

SCORE_COLS = ["price_0d", "price_1d", "ret_1d_pct", "price_5d", "ret_5d_pct", "price_10d", "ret_10d_pct",
              "price_20d", "ret_20d_pct", "max_gain_20d_pct"]
# the scorecard's cells in data/index_inclusion_ledger.csv only (never added to another ledger): the trade closed at
# the effective-date close, its benchmark and alpha over the same dates, and the return at the funds' closing auction
INCLUSION_COLS = ["entry_date", "exit_date", "exit_price", "net_inclusion_pct", "bench_inclusion_pct", "alpha_inclusion_pct",
                  "net_auction_pct"]


def parse(text: str) -> tuple[list[str], list[dict]]:
    if not (text or "").strip():
        return [], []
    r = csv.DictReader(io.StringIO(text))
    return list(r.fieldnames or []), [dict(row) for row in r]


def render(header: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({f: ("" if r.get(f) is None else r.get(f)) for f in header})
    return buf.getvalue()


def read(path) -> tuple[list[str], list[dict]]:
    p = Path(path)
    return parse(p.read_text(encoding="utf-8")) if p.exists() else ([], [])


def union(header: list[str], fields: list[str]) -> list[str]:
    return list(header) + [f for f in fields if f not in header]


def append_text(old: str, rows: list[dict], fields: list[str]) -> str:
    """Pure: old CSV text + rows, keeping every existing column (and order); new columns appended."""
    header, existing = parse(old)
    out = union(header, fields)
    if header and out == header:  # same columns: plain append, earlier bytes untouched
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=out, extrasaction="ignore", lineterminator="\n")
        for r in rows:
            w.writerow({f: ("" if r.get(f) is None else r.get(f)) for f in out})
        return (old if old.endswith("\n") else old + "\n") + buf.getvalue()
    return render(out, existing + rows)


def identity(row: dict, cols: list[str]) -> tuple:
    return tuple((row.get(c) or "") for c in cols)


def merge_rows(ancestor: str, remote: str, ours: str) -> str:
    """Pure three-way ledger merge. Remote's rows first; ours' rows that remote lacks are appended
    (unless remote deleted them since the ancestor); a row on both sides takes ours' non-empty
    scorecard values where remote has none. Header = remote's + ours' extra columns."""
    rh, rr = parse(remote)
    oh, orows = parse(ours)
    if not rh:
        return ours
    if not oh:
        return remote
    _, arows = parse(ancestor)
    header = union(rh, oh)
    filled = SCORE_COLS + (INCLUSION_COLS if "effective_date" in rh else [])
    key_cols = [c for c in rh if c in oh and c not in filled]
    index = {}
    for r in rr:
        index.setdefault(identity(r, key_cols), r)
    gone = {identity(r, key_cols) for r in arows} - set(index)
    for r in orows:
        k = identity(r, key_cols)
        if k in index:
            mine = index[k]
            for c in filled:
                if r.get(c) not in (None, "") and mine.get(c) in (None, ""):
                    mine[c] = r[c]
        elif k not in gone:
            index[k] = r
            rr.append(r)
    return render(header, rr)
