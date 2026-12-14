"""Phase 5 M9: worker.mutate."""

import json
import subprocess

import pytest

from worker.mutate import mutate
from worker.tasks import TaskError, _try_lock, _unlock
from worker.tests.test_commands import node_repo  # noqa: F401 (fixture)
from worker.tests.test_tasks import FakeClient, call, contract, git, mgr, reply, repo  # noqa: F401 (fixture)

CODE = "LIMIT = 2\n\ndef ok(n):\n    if n > LIMIT:\n        return False\n    return bool(n)\n"
TEST = ("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\nfrom src.b import ok\n"
        "def test_limit():\n    assert ok(2) and not ok(3)\n")


def M(label, old, new, file="src/b.py"):
    return {"label": label, "file": file, "old": old, "new": new}


@pytest.fixture
def done(tmp_path, repo):
    """A finished task that fixed src/a.py and added src/b.py with a test."""
    m = mgr(tmp_path, FakeClient(
        reply(call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2"),
              call("write_file", path="src/b.py", content=CODE),
              call("write_file", path="tests/test_b.py", content=TEST)),
        reply(call("finish", summary="done"))))
    m.submit(contract(repo, allowed_paths=["src/*", "tests/*"]))
    m.wait(60)
    assert m.result("T-1")["verification"]["state"] == "verified"
    return m


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts}


def test_outcomes_and_nothing_else_is_touched(tmp_path, repo, done):
    wt = tmp_path / "state/tasks/T-1/worktree"
    before = tree(repo), tree(wt)
    out = mutate(done, "T-1", [M("limit 3", "LIMIT = 2", "LIMIT = 3"),
                               M("zero allowed", "return bool(n)", "return True"),
                               M("multi-line", "LIMIT:\n        return False", "LIMIT:\n        return True")])
    assert [x["outcome"] for x in out["mutants"]] == ["killed", "survived", "killed"]
    assert (out["killed"], out["total"], out["matches_verification"]) == (2, 3, True)
    assert out["baseline"]["passed"] == 2 and out["mutants"][0]["failed_tests"] == ["tests.test_b.test_limit"]
    assert (tree(repo), tree(wt)) == before
    d = tmp_path / "state/tasks/T-1"
    assert not (d / "mutate-worktree").exists() and json.loads((d / "mutations.json").read_text())["killed"] == 2
    assert "mutate" not in subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout
    _unlock(_try_lock(done._lock_path))  # released


def test_failure_without_a_failing_test_is_invalid_not_killed(done):
    out = mutate(done, "T-1", [M("exits", "LIMIT = 2", "import os; os._exit(3)")])
    assert out["mutants"][0]["outcome"] == "invalid" and out["killed"] == 0


@pytest.mark.parametrize("mutants, msg", [
    ([], "non-empty"),
    ([{"file": "src/b.py"}], "exactly the string keys"),
    ([M("same", "LIMIT", "LIMIT")], "changes nothing"),
    ([M("gone", "NOPE", "x")], "found 0 times"),
    ([M("twice", "return", "x")], "found 2 times"),
    ([M("out", "a", "b", file="../../task.json")], "'out'"),
    ([M("secret", "a", "b", file=".env")], "'secret'"),
])
def test_bad_mutants_refused(done, mutants, msg):
    with pytest.raises(TaskError, match=msg):
        mutate(done, "T-1", mutants)


def test_tests_must_pass_first_and_no_run_beside_a_worker_task(tmp_path, done):
    held = _try_lock(done._lock_path)
    try:
        with pytest.raises(TaskError, match="worker task is running"):
            mutate(done, "T-1", [M("l", "LIMIT = 2", "LIMIT = 3")])
    finally:
        _unlock(held)
    (tmp_path / "state/tasks/T-1/worktree/src/a.py").write_text("X = 1\n")
    with pytest.raises(TaskError, match="must pass before mutating"):
        mutate(done, "T-1", [M("l", "LIMIT = 2", "LIMIT = 3")])


def test_linked_node_modules_are_used_and_survive(tmp_path, node_repo):
    real = node_repo / "node_modules/pkg/index.js"
    (node_repo / "test_x.py").write_text("import pathlib\n\ndef test_x():\n    assert 1 == 1\n"
                                         "    assert pathlib.Path('node_modules/pkg/index.js').exists()\n")
    git(node_repo, "add", "-A")
    git(node_repo, "commit", "-qm", "t")
    m = mgr(tmp_path, FakeClient(reply(call("finish", summary="done"))))
    m.submit(contract(node_repo, verification={"required": []}))
    m.wait(30)
    assert mutate(m, "T-1", [M("m", "1 == 1", "1 == 2", file="test_x.py")])["killed"] == 1
    assert real.read_text() == "REAL DEPENDENCY"
    assert not (tmp_path / "state/tasks/T-1/mutate-worktree").exists()
