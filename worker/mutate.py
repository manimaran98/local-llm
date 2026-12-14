"""Mutation check: do a task's tests notice when the code is broken on purpose? Lead-side.

    .venv\\Scripts\\python.exe -m worker.mutate TASK_ID mutants.json [--command "maven test"]

mutants.json: [{"label": "max 14 becomes 15", "file": "src/A.java", "old": "MAX = 14", "new": "MAX = 15"}]
`old` must occur exactly once. Nothing is generated: you pick the mutants that matter.

Runs in a disposable worktree (the task's base commit + its changes) with the task's own runner, so
the task's worktree and your checkout are never touched. The tests must pass there first. Per mutant:
  killed    tests failed, as they should
  survived  everything still passed: a gap in the tests
  invalid   the command failed but no test did (usually: doesn't compile). Proves nothing.
  timeout   the run hit the command's time limit; judge it yourself
Only `killed` counts. Exit code 0 only if every mutant was killed. Result: tasks/<id>/mutations.json.
"""

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

from worker import compose, container
from worker.policy import PolicyError, atomic_write, resolve_path, run_command
from worker.tasks import TaskError, TaskManager, _git, _try_lock, _unlock
from worker.verify import TEST_COMMANDS

KEYS = {"label", "file", "old", "new"}


def _load_mutants(data) -> list[dict]:
    if not isinstance(data, list) or not data:
        raise TaskError("mutants must be a non-empty list")
    for m in data:
        if not isinstance(m, dict) or set(m) != KEYS or not all(isinstance(v, str) for v in m.values()):
            raise TaskError(f"each mutant needs exactly the string keys {sorted(KEYS)}: {m}")
        if not m["old"] or m["old"] == m["new"]:
            raise TaskError(f"mutant changes nothing: {m['label']}")
    return data


def _mutated(wt: Path, m: dict, restricted) -> tuple[Path, bytes, bytes]:
    """(file, original bytes, mutated bytes); line endings are the file's own."""
    try:
        p = resolve_path(wt, m["file"], [], restricted)
        src = p.read_bytes()
    except (PolicyError, OSError) as e:
        raise TaskError(f"mutant {m['label']!r}: {e}") from e
    eol = "\r\n" if b"\r\n" in src else "\n"
    old, new = (m[k].replace("\r\n", "\n").replace("\n", eol).encode() for k in ("old", "new"))
    if src.count(old) != 1:
        raise TaskError(f"mutant {m['label']!r}: old text found {src.count(old)} times in {m['file']}, must be 1")
    return p, src, src.replace(old, new)


def _copy_changes(task_wt: Path, base: str, wt: Path, restricted) -> None:
    """Make `wt` (at the task's base commit) equal to the task's worktree. New files are already
    intent-to-add (TaskManager._diff_text), so `git diff` lists them."""
    out = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base], cwd=task_wt, check=True,
                         capture_output=True).stdout.decode("utf-8")
    for rel in filter(None, out.split("\0")):
        dst = wt / rel
        if (task_wt / rel).is_file():
            src = resolve_path(task_wt, rel, [], restricted)  # a link must not pull in outside files
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        else:
            dst.unlink(missing_ok=True)


def _outcome(r: dict) -> str:
    t = r["tests"]
    if r["timed_out"]:
        return "timeout"
    if r["exit_code"] == 0:
        return "survived"
    return "killed" if t.get("failed", 0) + t.get("errors", 0) else "invalid"


def mutate(mgr: TaskManager, task_id: str, mutants, command: str | None = None, log=lambda s: None) -> dict:
    mutants = _load_mutants(mutants)
    t = mgr._load(task_id)
    c, task_wt, repo = t["contract"], Path(t["worktree"]), Path(t["repository_root"])
    if not task_wt.is_dir():
        raise TaskError(f"worktree of {task_id} no longer exists")
    restricted = c.get("restricted_paths", [])
    tests = [n for n in c["permitted_commands"] if n in TEST_COMMANDS]
    command = command or (tests[0] if tests else None)
    if command not in tests:
        raise TaskError(f"command must be one of the task's test commands: {tests}")
    held = _try_lock(mgr._lock_path)  # no worker task meanwhile: its startup sweep removes our containers
    if not held:
        raise TaskError("a worker task is running; try again when it has ended")
    d = mgr._dir(task_id)
    wt, runs, cfile = d / "mutate-worktree", d / "mutate-runs", d / "mutate-compose.json"
    runner = t.get("runner")
    if runner:
        runner = {**runner, "task": f"{task_id}-mutate"}
        if runner["runner"] == "compose":
            runner["network"] = compose.project(runner["task"])

    def clean():  # also clears what a killed run left
        compose.down(cfile)
        mgr._remove_worktree(repo, wt)
        shutil.rmtree(runs, ignore_errors=True)  # old reports must never be read as new ones

    def run(name, n):
        return run_command(wt, name, [], restricted, env=t.get("env"), run_dir=runs / str(n), runner=runner)

    try:
        clean()
        sha = hashlib.sha256(mgr._diff_text(t).encode()).hexdigest()
        _git(repo, "worktree", "add", "--detach", str(wt), t["base_commit"])
        _copy_changes(task_wt, t["base_commit"], wt, restricted)
        for m in mutants:  # reject a bad list before spending minutes on runs
            _mutated(wt, m, restricted)
        if runner:
            container.ensure_cache(runner["image"])
            if runner["runner"] == "compose":
                compose.up(runner, wt, cfile, restricted)
            for name in runner.get("setup", []):
                r = run(name, f"setup-{name.replace(' ', '-')}")
                if r["exit_code"] != 0:
                    raise TaskError(f"setup {name!r} failed: {(r['stderr'] or r['stdout'])[-800:]}")
        else:
            mgr._link_deps(repo, wt)
        base = run(command, 0)
        if base["exit_code"] != 0 or not base["tests"].get("total"):
            raise TaskError(f"the tests must pass before mutating: exit {base['exit_code']}, tests {base['tests']}: "
                            f"{(base['stdout'] + base['stderr'])[-800:]}")
        log(f"baseline: {base['tests']['passed']} passed")
        rows = []
        for n, m in enumerate(mutants, 1):
            p, src, bad = _mutated(wt, m, restricted)
            p.write_bytes(bad)
            try:
                r = run(command, n)
            finally:
                p.write_bytes(src)
            rows.append({"label": m["label"], "file": m["file"], "outcome": _outcome(r), "exit_code": r["exit_code"],
                         "duration_s": r["duration_s"],
                         "failed_tests": [f["name"] for f in r["tests"].get("failures", [])]})
            log(f"  {rows[-1]['outcome']:9} {m['label']}")
    finally:
        try:
            clean()
        finally:
            _unlock(held)
    killed = sum(r["outcome"] == "killed" for r in rows)
    out = {"task_id": task_id, "command": command, "baseline": base["tests"], "killed": killed, "total": len(rows),
           "diff_sha256": sha, "matches_verification": sha == (t.get("verification") or {}).get("diff_sha256"),
           "mutants": rows}
    atomic_write(d / "mutations.json", json.dumps(out, indent=1))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Check that a task's tests notice deliberately broken code.")
    ap.add_argument("task_id")
    ap.add_argument("mutants", help="JSON file")
    ap.add_argument("--command", help="default: the task's first test command")
    a = ap.parse_args()
    try:
        res = mutate(TaskManager(), a.task_id, json.loads(Path(a.mutants).read_text(encoding="utf-8")), a.command,
                     lambda s: print(s, flush=True))
    except (TaskError, PolicyError, ValueError) as e:
        raise SystemExit(f"error: {e}")
    print(f"killed {res['killed']}/{res['total']}")
    raise SystemExit(0 if res["killed"] == res["total"] else 1)
