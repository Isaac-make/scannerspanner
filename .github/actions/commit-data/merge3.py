"""Three-way merge for one conflicted data file during `git pull --rebase` (stdlib only).

    python3 merge3.py data/confluence_ledger.csv

Reads the three index stages git leaves for a conflicted path while rebasing:
  :1 base    the common ancestor
  :2 remote  origin/main (the commit being rebased onto: the other workflow's push)
  :3 ours    this run's commit being replayed
and writes the merged file to the working tree. Nothing from either side is dropped:
  *.json  key-by-key: a key changed on one side only takes that side; changed on both
          -> objects merge recursively, lists keep remote's items then append ours' new ones,
          scalars take ours (this run is the newer write)
  *.csv   ledgers, row by row: remote's rows, then ours' rows remote lacks; a row both sides
          have (same values outside the scorecard columns) is one row, and takes ours'
          scorecard values (price_Nd / ret_Nd_pct / max_gain_20d_pct) where remote's are empty.
          Header = remote's columns + any ours added. Same rule as scanner/csvlog.merge_rows.
  other   (*.md logs) remote's lines, then the lines ours added that remote does not already
          have, in our order
Exit 0 = merged and written; exit 1 = cannot merge (the caller aborts the rebase and retries).
"""
import csv
import io
import json
import subprocess
import sys

MISSING = object()
SCORE_COLS = ["price_0d", "price_1d", "ret_1d_pct", "price_5d", "ret_5d_pct", "price_10d", "ret_10d_pct",
              "price_20d", "ret_20d_pct", "max_gain_20d_pct"]  # = scanner/csvlog.SCORE_COLS
INCLUSION_COLS = ["entry_date", "exit_date", "exit_price", "net_inclusion_pct", "bench_inclusion_pct", "alpha_inclusion_pct",
                  "net_auction_pct"]  # = scanner/csvlog.INCLUSION_COLS (index_inclusion_ledger.csv only)


def stage(n, path):
    r = subprocess.run(["git", "show", f":{n}:{path}"], capture_output=True)
    return r.stdout.decode("utf-8") if r.returncode == 0 else None


def merge_json(base, remote, ours):
    if ours == base:
        return remote
    if remote == base or remote == ours:
        return ours
    if isinstance(remote, dict) and isinstance(ours, dict):
        b = base if isinstance(base, dict) else {}
        out = {}
        for k in list(remote) + [k for k in ours if k not in remote]:
            v = merge_json(b.get(k, MISSING), remote.get(k, MISSING), ours.get(k, MISSING))
            if v is not MISSING:
                out[k] = v
        return out
    if isinstance(remote, list) and isinstance(ours, list):
        seen = {json.dumps(x, sort_keys=True) for x in remote}
        return remote + [x for x in ours if json.dumps(x, sort_keys=True) not in seen]
    return ours


def merge_lines(base, remote, ours):
    have = set(remote.splitlines())
    added = [ln for ln in ours.splitlines() if ln not in set(base.splitlines()) and ln not in have]
    out = remote if remote.endswith("\n") or not remote else remote + "\n"
    return out + "".join(ln + "\n" for ln in added)


def _parse(text):
    if not (text or "").strip():
        return [], []
    r = csv.DictReader(io.StringIO(text))
    return list(r.fieldnames or []), [dict(row) for row in r]


def merge_csv(ancestor, remote, ours):
    rh, rr = _parse(remote)
    oh, orows = _parse(ours)
    if not rh:
        return ours
    if not oh:
        return remote
    header = rh + [c for c in oh if c not in rh]
    filled = SCORE_COLS + (INCLUSION_COLS if "effective_date" in rh else [])
    key_cols = [c for c in rh if c in oh and c not in filled]
    ident = lambda row: tuple((row.get(c) or "") for c in key_cols)
    index = {}
    for r in rr:
        index.setdefault(ident(r), r)
    gone = {ident(r) for r in _parse(ancestor)[1]} - set(index)
    for r in orows:
        k = ident(r)
        if k in index:
            for c in filled:
                if r.get(c) not in (None, "") and index[k].get(c) in (None, ""):
                    index[k][c] = r[c]
        elif k not in gone:
            index[k] = r
            rr.append(r)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rr:
        w.writerow({f: ("" if r.get(f) is None else r.get(f)) for f in header})
    return buf.getvalue()


def merge_text(path, base, remote, ours):
    if remote is None or ours is None:  # deleted on one side: keep the side that still has it
        return ours if remote is None else remote
    base = base or ""
    if path.endswith(".json"):
        loads = lambda s: json.loads(s) if s.strip() else MISSING
        r = loads(remote)
        merged = merge_json(loads(base), r, loads(ours))
        lines = remote.splitlines()  # keep remote's layout: its indent width and key order
        indent = len(lines[1]) - len(lines[1].lstrip(" ")) if len(lines) > 1 else None
        sort = isinstance(r, dict) and list(r) == sorted(r)
        return json.dumps(merged, indent=indent or None, sort_keys=sort, ensure_ascii=False, default=str) + "\n"
    if path.endswith(".csv"):
        return merge_csv(base, remote, ours)
    return merge_lines(base, remote, ours)


def main(path):
    try:
        text = merge_text(path, stage(1, path), stage(2, path), stage(3, path))
    except (ValueError, TypeError) as exc:
        print(f"merge3: cannot merge {path}: {exc}", file=sys.stderr)
        return 1
    if text is None:
        return 1
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"merge3: merged {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
