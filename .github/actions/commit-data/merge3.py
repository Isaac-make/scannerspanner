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
  other   (*.csv ledgers, *.md logs) remote's lines, then the lines ours added that remote
          does not already have, in our order
Exit 0 = merged and written; exit 1 = cannot merge (the caller aborts the rebase and retries).
"""
import json
import subprocess
import sys

MISSING = object()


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
