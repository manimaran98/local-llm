"""Verification engine: only the worker's own full-suite re-run can make a task verified."""

import sys

import pytest

from worker import policy
from worker.tasks import TaskError
from worker.tests.test_tasks import FakeClient, call, contract, git, mgr, reply, repo  # noqa: F401 (fixture)

FIX = call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2")


def run(tmp_path, repo, *script, **kw):
    m = mgr(tmp_path, FakeClient(*script))
    m.submit(contract(repo, **kw))
    m.wait(60)
    return m, m.result("T-1")


def test_correct_change_is_verified_by_the_workers_own_run(tmp_path, repo):
    m, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")))  # model ran no tests
    v = res["verification"]
    assert v["state"] == "verified" and v["failed_requirements"] == []
    (r,) = v["runs"]
    assert (r["command"], r["requirement"], r["exit_code"]) == ("pytest", "required", 0)
    assert r["tests"]["passed"] == 1 and r["run_dir"].endswith("verify-1")
    assert m.status("T-1")["verification"] == "verified"
    d = m.diff("T-1")
    assert d["matches_verification"] is True and d["diff_sha256"] == v["diff_sha256"]


def test_lying_worker_is_not_verified(tmp_path, repo):
    lie = call("finish", summary="All tests pass (1 passed).", files_changed=["src/a.py"])
    _, res = run(tmp_path, repo, reply(call("replace_in_file", path="src/a.py", old="X = 1", new="X = 3")),
                 reply(lie))
    assert res["status"] == "finished"  # the model did call finish...
    v = res["verification"]
    assert v["state"] == "failed"  # ...but the worker's own run says otherwise
    assert v["failed_requirements"] == ["pytest: exit code 1"]


def test_min_tests_catches_a_suite_that_ran_too_little(tmp_path, repo):
    _, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")),
                 verification={"min_tests": 5})
    assert res["verification"]["failed_requirements"] == ["pytest: 1 tests ran, at least 5 required"]


def test_optional_failure_is_a_warning_not_a_failure(tmp_path, repo, monkeypatch):
    monkeypatch.setitem(policy.COMMANDS, "npm run lint", {"argv": [sys.executable, "-c", "raise SystemExit(2)"],
                                                          "timeout": 30})
    _, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")),
                 permitted_commands=["pytest", "npm run lint"],
                 verification={"required": ["pytest"], "optional": ["npm run lint"]})
    v = res["verification"]
    assert v["state"] == "verified" and v["warnings"] == ["npm run lint: exit code 2"]
    assert [r["requirement"] for r in v["runs"]] == ["required", "optional"]


def test_no_required_checks_means_not_run(tmp_path, repo):
    _, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")),
                 verification={"required": []})
    assert res["verification"]["state"] == "not_run" and res["verification"]["runs"] == []


def test_out_of_scope_task_is_never_verified(tmp_path, repo):
    def sneaky():  # e.g. a test command writing outside allowed_paths
        (tmp_path / "state" / "tasks" / "T-1" / "worktree" / "README.md").write_text("changed\n")
        return reply(call("finish", summary="done"))
    _, res = run(tmp_path, repo, reply(FIX), sneaky)
    assert res["status"] == "rejected_out_of_scope"
    assert res["verification"]["state"] == "not_run" and res["verification"]["runs"] == []


def test_verification_run_that_writes_out_of_scope_fails(tmp_path, repo):
    (repo / "tests" / "test_sneaky.py").write_text("import pathlib\ndef test_w():\n"
                                                  "    pathlib.Path('README.md').write_text('x')\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "sneaky test")
    _, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")))
    v = res["verification"]
    assert v["state"] == "failed" and v["failed_requirements"][-1].startswith("scope:")


def test_change_after_verification_is_flagged_stale(tmp_path, repo):
    m, res = run(tmp_path, repo, reply(FIX), reply(call("finish", summary="done")))
    (tmp_path / "state" / "tasks" / "T-1" / "worktree" / "src" / "a.py").write_text("X = 2  # edited later\n")
    assert m.diff("T-1")["matches_verification"] is False


@pytest.mark.parametrize("v, msg", [
    ({"required": ["cargo test"]}, "among permitted_commands"),
    ({"required": "pytest"}, "list of strings"),
    ({"min_tests": -1}, "min_tests"),
    ({"min_tests": True}, "min_tests"),
    ({"strict": True}, "keys from"),
])
def test_verification_policy_validated(tmp_path, repo, v, msg):
    with pytest.raises(TaskError, match=msg):
        mgr(tmp_path, FakeClient()).submit(contract(repo, verification=v))
