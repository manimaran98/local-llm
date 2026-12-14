"""Multi-language check commands, dependency links and safe cleanup."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from worker import policy
from worker.policy import PolicyError, detect_commands, run_command
from worker.tasks import TaskError, TaskManager, _is_junction
from worker.tests.test_tasks import FakeClient, call, git, reply


def test_detect_commands(tmp_path):
    (tmp_path / "Cargo.toml").write_text("")
    (tmp_path / "mvnw.cmd").write_text("")
    (tmp_path / "artisan").write_text("")
    (tmp_path / "tsconfig.json").write_text("{}")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest", "lint": "eslint ."}}))
    assert detect_commands(tmp_path) == ["cargo check", "cargo test", "maven test", "php artisan test",
                                         "npm test", "npm run lint", "tsc"]


def test_paths_only_for_path_commands(tmp_path):
    with pytest.raises(PolicyError, match="does not take paths"):
        run_command(tmp_path, "cargo test", ["src/lib.rs"], [])


def test_missing_program_is_reported_not_crashed(tmp_path, monkeypatch):
    monkeypatch.setitem(policy.COMMANDS, "pest", {"argv": ["no-such-php-xyz", "vendor/bin/pest"], "timeout": 5})
    r = run_command(tmp_path, "pest", [], [])
    assert r["exit_code"] is None and "not found" in r["stderr"]


def test_wrapper_must_exist_in_repo(tmp_path):
    assert run_command(tmp_path, "maven test", [], [])["exit_code"] is None  # no mvnw.cmd


@pytest.mark.skipif(not shutil.which("cargo"), reason="cargo not installed")
def test_real_cargo_test(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n')
    (tmp_path / "src" / "lib.rs").write_text("pub fn two() -> i32 { 2 }\n#[test]\nfn t() { assert_eq!(two(), 2); }\n")
    r = run_command(tmp_path, "cargo test", [], [], env={"CARGO_TARGET_DIR": str(tmp_path / "target-shared")})
    assert r["exit_code"] == 0, r["stderr"]
    assert (tmp_path / "target-shared").is_dir()


@pytest.mark.skipif(not shutil.which("npm.cmd"), reason="npm not installed")
def test_real_npm_test_runs_with_ci(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"name": "t", "scripts": {"test": "node -e \"process.exit(process.env.CI==='1'?0:3)\""}}))
    assert run_command(tmp_path, "npm test", [], [])["exit_code"] == 0


# ---------- dependency links + safe cleanup ----------

@pytest.fixture
def node_repo(tmp_path):
    r = tmp_path / "web"
    (r / "src").mkdir(parents=True)
    (r / "src" / "a.js").write_text("module.exports = 1\n")
    (r / ".gitignore").write_text("node_modules/\n")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    (r / "node_modules" / "pkg").mkdir(parents=True)
    (r / "node_modules" / "pkg" / "index.js").write_text("REAL DEPENDENCY")
    return r


def contract(repo, **kw):
    c = {"task_id": "N-1", "objective": "x", "repository_root": str(repo),
         "allowed_paths": ["src/*"], "acceptance_criteria": ["x"], "permitted_commands": []}
    c.update(kw)
    return c


def test_node_modules_linked_isolated_and_cleanup_keeps_real_folder(tmp_path, node_repo):
    fc = FakeClient(reply(call("read_file", path="node_modules/pkg/index.js")),
                    reply(call("finish", summary="done")))
    m = TaskManager(state_dir=tmp_path / "s", model="fake", client=fc)
    wt = m.submit(contract(node_repo))["worktree"]
    m.wait(30)
    res = m.result("N-1")
    assert (tmp_path / "s/tasks/N-1/worktree/node_modules/pkg/index.js").read_text() == "REAL DEPENDENCY"
    assert res["metrics"]["policy_rejections"] == 1  # worker can't read through the link
    assert res["scope_violations"] == [] and res["changed_files"] == []  # link is gitignored
    out = m.cleanup("N-1", delete_branch=True)
    assert out["unlinked"] == ["node_modules"]
    assert (node_repo / "node_modules/pkg/index.js").read_text() == "REAL DEPENDENCY"  # survived
    assert not (tmp_path / "s/tasks/N-1/worktree").exists()
    assert "worker/N-1" not in subprocess.run(["git", "branch"], cwd=node_repo, capture_output=True, text=True).stdout
    assert wt


def test_not_linked_when_not_gitignored(tmp_path, node_repo):
    (node_repo / "node_modules").rename(node_repo.parent / "nm")
    (node_repo / ".gitignore").write_text("")
    git(node_repo, "add", "-A")
    git(node_repo, "commit", "-qm", "unignore")
    (node_repo.parent / "nm").rename(node_repo / "node_modules")  # untracked, not ignored
    git(node_repo, "add", "-A")
    git(node_repo, "commit", "-qm", "commit deps like some repos do")
    m = TaskManager(state_dir=tmp_path / "s", model="fake", client=FakeClient(reply(call("finish", summary="x"))))
    m.submit(contract(node_repo))
    m.wait(30)
    assert m.result("N-1")["status"] == "finished"
    nm = tmp_path / "s/tasks/N-1/worktree/node_modules"
    assert nm.is_dir() and not _is_junction(nm)  # regular checkout of tracked files, no link
    assert m.result("N-1")["scope_violations"] == []


def test_explicit_unrunnable_command_rejected_and_autodetect_filters(tmp_path, node_repo, monkeypatch):
    monkeypatch.setitem(policy.COMMANDS, "pest", {"argv": ["no-such-php-xyz"], "timeout": 5})
    m = TaskManager(state_dir=tmp_path / "s", model="fake", client=FakeClient(reply(call("finish", summary="x"))))
    with pytest.raises(TaskError, match="not runnable here"):
        m.submit(contract(node_repo, permitted_commands=["pest"]))
    c = contract(node_repo)
    del c["permitted_commands"]
    m.submit(c)
    m.wait(30)
    assert m.result("N-1")["permitted_commands"] == []  # nothing detectable in this repo


def test_tool_written_junit_reports_count_only_when_fresh(tmp_path, tmp_path_factory, monkeypatch):
    stale = tmp_path / "target" / "surefire-reports" / "TEST-Old.xml"
    stale.parent.mkdir(parents=True)
    stale.write_text('<testsuite><testcase name="old"><failure message="stale"/></testcase></testsuite>')
    os.utime(stale, (1, 1))  # written by an earlier run
    script = ("import pathlib; p = pathlib.Path('mod/target/surefire-reports'); p.mkdir(parents=True)\n"
              "(p / 'TEST-New.xml').write_text('<testsuite><testcase classname=\"a.B\" name=\"ok\"/>"
              "<testcase classname=\"a.B\" name=\"bad\"><failure message=\"boom\"/></testcase></testsuite>')\n")
    monkeypatch.setitem(policy.COMMANDS, "fake maven", {
        "argv": [sys.executable, "-c", script], "timeout": 30,
        "junit_globs": ["**/target/surefire-reports/TEST-*.xml"]})
    r = run_command(tmp_path, "fake maven", [], [], run_dir=tmp_path_factory.mktemp("runs"))
    t = r["tests"]
    assert (t["source"], t["passed"], t["failed"]) == ("junit", 1, 1)
    assert t["failures"] == [{"name": "a.B.bad", "message": "boom"}]
    assert r["argv"][0] == sys.executable and r["cwd"] == str(tmp_path)


def test_report_written_just_before_the_run_is_not_counted(tmp_path, tmp_path_factory, monkeypatch):
    """Back-to-back runs: the previous run's report is seconds old. A run that writes no report
    (e.g. a select matching nothing) must not count it (M7: a 1 s window did)."""
    prev = tmp_path / "target" / "surefire-reports" / "TEST-Prev.xml"
    prev.parent.mkdir(parents=True)
    prev.write_text('<testsuite><testcase name="prev"/></testsuite>')  # mtime: just now
    monkeypatch.setitem(policy.COMMANDS, "fake maven", {
        "argv": [sys.executable, "-c", "pass"], "timeout": 30,
        "junit_globs": ["**/target/surefire-reports/TEST-*.xml"]})
    r = run_command(tmp_path, "fake maven", [], [], run_dir=tmp_path_factory.mktemp("runs"))
    assert r["tests"]["source"] == "none"
