"""Parallel scanners: own concurrency lanes, and a push step that survives simultaneous pushes
without losing either run's data (.github/actions/commit-data)."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

from scanner.config import ROOT

ACTION = ROOT / ".github/actions/commit-data"
spec = importlib.util.spec_from_file_location("merge3", ACTION / "merge3.py")
merge3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(merge3)

LANES = {"daily-scan.yml": "scanner-daily", "uk-rns-watch.yml": "scanner-uk-rns",
         "options-watch.yml": "scanner-options", "catalyst-scan.yml": "scanner-catalysts",
         "scorecard.yml": "scanner-scorecard", "rns-fast-watch.yml": "scanner-rns-fast"}


def wf(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_each_scanner_has_its_own_concurrency_lane():
    for name, group in LANES.items():
        assert wf(name)["concurrency"] == {"group": group, "cancel-in-progress": False}
    fast = wf("fast-catalyst-watch.yml")
    assert "concurrency" not in fast                          # per job: earnings must start during insiders
    assert {j: v["concurrency"]["group"] for j, v in fast["jobs"].items()} == {
        "prepare-reporters": "scanner-fast-watch-reporters", "watch-earnings": "scanner-fast-watch-earnings",
        "watch-insiders": "scanner-fast-watch-insiders"}
    assert all(not v["concurrency"]["cancel-in-progress"] for v in fast["jobs"].values())
    groups = list(LANES.values()) + [v["concurrency"]["group"] for v in fast["jobs"].values()]
    assert len(set(groups)) == len(groups)


def test_push_step_uses_rebase_autostash_with_retries_and_no_x_theirs():
    run = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"][0]["run"]
    assert "git pull --rebase --autostash origin" in run and "for i in 1 2 3 4 5" in run
    assert "RANDOM" in run and "-X theirs" not in run


# ---------------------------------------------------------------- merge3 (pure)

def test_json_merge_keeps_both_sides_keys():
    base = {"alerted": {"A": "2026-12-01"}, "last_run": {"run_utc": "t0"}}
    remote = {"alerted": {"A": "2026-12-01", "OPTIONS_SWEEP:ELF": "2026-12-07"}, "last_run": {"run_utc": "t1"}}
    ours = {"alerted": {"A": "2026-12-01", "UK_PDMR_BUY:FEVR.L": "2026-12-07"}, "last_run": {"run_utc": "t2"}}
    assert merge3.merge_json(base, remote, ours) == {
        "alerted": {"A": "2026-12-01", "OPTIONS_SWEEP:ELF": "2026-12-07", "UK_PDMR_BUY:FEVR.L": "2026-12-07"},
        "last_run": {"run_utc": "t2"}}
    assert merge3.merge_json(base, remote, base) == remote                       # ours unchanged
    assert merge3.merge_json({"x": 1, "y": 2}, {"x": 1}, {"x": 1, "y": 2}) == {"x": 1}   # remote deleted y
    assert merge3.merge_json([1], [1, 2], [1, 3]) == [1, 2, 3]


def test_ledger_merge_appends_ours_new_rows_after_remotes():
    base = "date,ticker\n2026-12-01,AAA\n"
    remote = base + "2026-12-07,BBB\n"
    ours = base + "2026-12-07,CCC\n"
    assert merge3.merge_lines(base, remote, ours) == "date,ticker\n2026-12-01,AAA\n2026-12-07,BBB\n2026-12-07,CCC\n"
    assert merge3.merge_lines(base, remote, remote) == remote                    # same row: no duplicate


def test_json_merge_keeps_remotes_layout():
    remote = json.dumps({"b": {"x": 1}, "a": 1}, indent=1, sort_keys=True) + "\n"
    out = merge3.merge_text("s.json", '{"a": 0}', remote, '{"a": 2, "b": {"x": 1}}')
    assert out == json.dumps({"a": 2, "b": {"x": 1}}, indent=1, sort_keys=True) + "\n"


# ---------------------------------------------------------------- real simultaneous pushes

BASH = shutil.which("bash")


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.mark.skipif(not BASH, reason="needs bash + git")
def test_five_scanners_pushing_at_the_same_second_all_land_with_no_lost_rows(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "data").mkdir()
    (seed / "watchlist.json").write_text("{}\n", encoding="utf-8")   # tracked in the real repo
    (seed / "data/confluence_ledger.csv").write_text("date,ticker\n2026-12-01,OLD\n", encoding="utf-8")
    (seed / "data/confluence_state.json").write_text(json.dumps({"alerted": {"OLD": "2026-12-01"}}, indent=1) + "\n",
                                                    encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    git(seed, "push", "-q", "origin", "HEAD:main")

    script = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"][0]["run"]
    names = ["daily", "uk-rns", "options", "catalysts", "fast-watch"]
    procs = []
    for n in names:
        c = tmp_path / n
        git(tmp_path, "clone", "-q", str(origin), str(c))
        with open(c / "data/confluence_ledger.csv", "a", encoding="utf-8", newline="\n") as f:
            f.write(f"2026-12-07,{n.upper()}\n")                       # every scanner appends to the same file
        st = json.loads((c / "data/confluence_state.json").read_text(encoding="utf-8"))
        st["alerted"][n] = "2026-12-07"
        (c / "data/confluence_state.json").write_text(json.dumps(st, indent=1) + "\n", encoding="utf-8")
        (c / f"data/{n}_state.json").write_text("{}\n", encoding="utf-8")   # and its own file
        env = {**os.environ, "MSG": f"{n}: run [skip ci]", "MERGE3": str(ACTION / "merge3.py"),
               "GITHUB_REF_NAME": "main", "PYTHON": sys.executable}
        procs.append(subprocess.Popen([BASH, "-c", script], cwd=c, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True))
    outs = [p.communicate(timeout=240)[0] for p in procs]
    assert [p.returncode for p in procs] == [0] * 5, "\n---\n".join(outs)

    final = tmp_path / "final"
    git(tmp_path, "clone", "-q", str(origin), str(final))
    rows = (final / "data/confluence_ledger.csv").read_text(encoding="utf-8").splitlines()
    assert rows[:2] == ["date,ticker", "2026-12-01,OLD"] and sorted(rows[2:]) == sorted(
        f"2026-12-07,{n.upper()}" for n in names)
    alerted = json.loads((final / "data/confluence_state.json").read_text(encoding="utf-8"))["alerted"]
    assert set(alerted) == {"OLD", *names}
    assert all((final / f"data/{n}_state.json").exists() for n in names)
    log = git(final, "log", "--format=%s")
    assert sorted(log.split("\n")[:5]) == sorted(f"{n}: run [skip ci]" for n in names)
    assert sum("retrying" in o for o in outs) >= 1                      # the race really happened


# ---------------------------------------------------------------- scorecard-updated CSV rows

from scanner import csvlog  # noqa: E402

HEAD = "date,ticker,type,alerted\n"
SC = ",".join(csvlog.SCORE_COLS)


def scored(line, ret5):
    vals = {c: "" for c in csvlog.SCORE_COLS}
    vals.update(price_0d="10.0", price_5d=str(10 * (1 + ret5 / 100)), ret_5d_pct=str(ret5))
    return line + "," + ",".join(vals[c] for c in csvlog.SCORE_COLS)


def test_csv_merge_takes_scorecard_values_without_duplicating_rows():
    base = HEAD + "2026-12-07,AAA,OPTIONS_SWEEP,True\n"
    remote = base + "2026-12-08,BBB,OPTIONS_SWEEP,True\n"                       # another scanner appended
    ours = HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,OPTIONS_SWEEP,True", 4.5) + "\n"
    out = merge3.merge_text("data/options_ledger.csv", base, remote, ours)
    header, rows = csvlog.parse(out)
    assert header == ["date", "ticker", "type", "alerted"] + csvlog.SCORE_COLS
    assert [(r["ticker"], r["ret_5d_pct"]) for r in rows] == [("AAA", "4.5"), ("BBB", "")]


def test_csv_merge_appends_new_rows_onto_a_scored_remote():
    base = HEAD + "2026-12-07,AAA,OPTIONS_SWEEP,True\n"
    remote = HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,OPTIONS_SWEEP,True", -2.0) + "\n"
    ours = base + "2026-12-08,CCC,OPTIONS_SWEEP,True\n"                          # appended by an older checkout
    _, rows = csvlog.parse(merge3.merge_text("data/options_ledger.csv", base, remote, ours))
    assert [(r["ticker"], r["ret_5d_pct"]) for r in rows] == [("AAA", "-2.0"), ("CCC", "")]


def test_csv_merge_never_overwrites_a_filled_scorecard_cell_and_respects_deletes():
    base = HEAD + "2026-12-07,AAA,X,True\n2026-12-07,OLPX,X,True\n"
    remote = HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,X,True", 1.0) + "\n"   # OLPX pruned
    ours = HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,X,True", 9.9) + "\n" + \
        scored("2026-12-07,OLPX,X,True", 3.0) + "\n"
    _, rows = csvlog.parse(merge3.merge_text("data/x_ledger.csv", base, remote, ours))
    assert [(r["ticker"], r["ret_5d_pct"]) for r in rows] == [("AAA", "1.0")]


@pytest.mark.parametrize("case", range(3))
def test_merge3_csv_matches_scanner_csvlog(case):
    base = HEAD + "2026-12-07,AAA,X,True\n"
    remote = [base + "2026-12-08,BBB,X,True\n",
              HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,X,True", 2.0) + "\n",
              base][case]
    ours = [HEAD.rstrip("\n") + "," + SC + "\n" + scored("2026-12-07,AAA,X,True", 4.0) + "\n",
            base + "2026-12-09,DDD,X,True\n",
            base + "2026-12-09,DDD,X,True\n"][case]
    assert merge3.merge_csv(base, remote, ours) == csvlog.merge_rows(base, remote, ours)


def test_merge3_keeps_csv_text_unchanged_when_ours_matches_base():
    base = HEAD + "2026-12-07,AAA,X,True\n"
    remote = base + "2026-12-08,BBB,X,True\n"
    assert merge3.merge_text("data/a.csv", base, remote, base) == remote
