import json
import subprocess
import threading
from pathlib import Path

import pytest
from ollama import ChatResponse, Message

from worker.tasks import TaskError, TaskManager


def call(name, **args):
    return Message.ToolCall(function=Message.ToolCall.Function(name=name, arguments=args))


def reply(*calls, content=""):
    return ChatResponse(model="fake", message=Message(role="assistant", content=content, tool_calls=list(calls) or None))


class FakeClient:
    """Plays back scripted replies; an item may be a callable run before replying."""

    def __init__(self, *script):
        self.script, self.calls = list(script), 0

    def chat(self, **kw):
        self.calls += 1
        item = self.script.pop(0)
        r = item() if callable(item) else item
        return iter([r]) if kw.get("stream") else r  # the agent streams: one chunk per scripted reply


def git(cwd, *a):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "src").mkdir(parents=True)
    (r / "src" / "a.py").write_text("X = 1\n")
    (r / "tests").mkdir()
    (r / "tests" / "test_a.py").write_text("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n"
                                           "from src.a import X\ndef test_x():\n    assert X == 2\n")
    (r / "README.md").write_text("hi\n")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def contract(repo, tid="T-1", **kw):
    c = {"task_id": tid, "objective": "make X 2", "repository_root": str(repo),
         "allowed_paths": ["src/*"], "acceptance_criteria": ["tests pass"], "permitted_commands": ["pytest"]}
    c.update(kw)
    return c


def mgr(tmp_path, client, **kw):
    return TaskManager(state_dir=tmp_path / "state", model="fake", client=client, **kw)


def test_happy_path_runs_in_worktree_and_reports_evidence(tmp_path, repo):
    fc = FakeClient(reply(call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2")),
                    reply(call("run_tests")),
                    reply(call("finish", summary="set X to 2", files_changed=["src/a.py"])))
    m = mgr(tmp_path, fc)
    sub = m.submit(contract(repo))
    m.wait(30)
    res = m.result("T-1")
    assert res["status"] == "finished", res
    assert res["changed_files"] == ["src/a.py"] and res["scope_violations"] == []
    run = res["test_runs"][0]
    assert run["exit_code"] == 0 and run["timed_out"] is False and run["duration_s"] > 0
    assert {k: run["tests"][k] for k in ("passed", "failed", "source")} == {"passed": 1, "failed": 0, "source": "junit"}
    full = Path(run["run_dir"], "stdout.txt").read_text(encoding="utf-8")
    assert "1 passed" in full and full.endswith(run["stdout_tail"])
    assert res["changes"] == {"created": [], "modified": ["src/a.py"], "deleted": []}
    saved = json.loads((tmp_path / "state" / "tasks" / "T-1" / "task.json").read_text(encoding="utf-8"))
    assert "stdout" not in saved["test_runs"][0]  # full output lives in runs/<n>/, not task.json
    assert (repo / "src" / "a.py").read_text() == "X = 1\n"  # developer's checkout untouched
    assert "+X = 2" in m.diff("T-1")["diff"]
    assert sub["branch"] == "worker/T-1"
    assert "status=finished" in (tmp_path / "state/tasks/T-1/log.txt").read_text()
    assert json.loads((tmp_path / "state/tasks/T-1/transcript.json").read_text())


def test_out_of_scope_change_rejected_by_post_check(tmp_path, repo):
    holder = {}

    def sneaky():  # simulates e.g. a test command writing outside allowed_paths
        Path(holder["wt"], "README.md").write_text("changed\n")
        return reply(call("finish", summary="done"))

    m = mgr(tmp_path, FakeClient(sneaky))
    holder["wt"] = m.submit(contract(repo))["worktree"]
    m.wait(30)
    res = m.result("T-1")
    assert res["status"] == "rejected_out_of_scope"
    assert res["scope_violations"] == ["README.md"]


def test_policy_rejection_counted_and_file_untouched(tmp_path, repo):
    fc = FakeClient(reply(call("write_file", path="../escape.py", content="x")),
                    reply(call("write_file", path="README.md", content="x")),
                    reply(call("finish", summary="gave up")))
    m = mgr(tmp_path, fc)
    m.submit(contract(repo))
    m.wait(30)
    res = m.result("T-1")
    assert res["metrics"]["policy_rejections"] == 2
    assert res["changed_files"] == [] and not (repo.parent / "escape.py").exists()


def test_cancel_stops_before_next_model_call(tmp_path, repo):
    gate = threading.Event()

    def slow():
        gate.wait(10)
        return reply(call("list_files"))

    fc = FakeClient(slow, reply(call("finish", summary="should not get here")))
    m = mgr(tmp_path, fc)
    m.submit(contract(repo))
    assert m.status("T-1")["status"] == "running"
    assert m.cancel("T-1")["status"] == "cancelling"
    gate.set()
    m.wait(30)
    assert m.result("T-1")["status"] == "cancelled"
    assert fc.calls == 1


def test_one_task_at_a_time(tmp_path, repo):
    gate = threading.Event()
    m = mgr(tmp_path, FakeClient(lambda: (gate.wait(10), reply(call("finish", summary="x")))[1]))
    m.submit(contract(repo))
    with pytest.raises(TaskError, match="one task at a time"):
        m.submit(contract(repo, tid="T-2"))
    gate.set()
    m.wait(30)


def test_model_error_becomes_error_status(tmp_path, repo):
    def boom():
        raise ConnectionError("ollama down")

    m = mgr(tmp_path, FakeClient(boom))
    m.submit(contract(repo))
    m.wait(30)
    res = m.result("T-1")
    assert res["status"] == "error" and "ollama down" in str(res["report"])


def test_pytest_not_permitted(tmp_path, repo):
    fc = FakeClient(reply(call("run_tests")), reply(call("finish", summary="x")))
    m = mgr(tmp_path, fc)
    m.submit(contract(repo, permitted_commands=[]))
    m.wait(30)
    res = m.result("T-1")
    assert res["test_runs"] == [] and res["metrics"]["bad_tool_calls"] == 1  # tool not offered


@pytest.mark.parametrize("change,match", [
    ({"task_id": "../evil"}, "invalid task_id"),
    ({"permitted_commands": ["powershell"]}, "unsupported permitted_commands"),
    ({"repository_root": "relative/path"}, "absolute path"),
    ({"allowed_paths": "src/*"}, "list of strings"),
])
def test_contract_validation(tmp_path, repo, change, match):
    with pytest.raises(TaskError, match=match):
        mgr(tmp_path, FakeClient()).submit(contract(repo, **change))


def test_missing_fields_and_dirty_repo_rejected(tmp_path, repo):
    m = mgr(tmp_path, FakeClient())
    with pytest.raises(TaskError, match="missing fields"):
        m.submit({"task_id": "x"})
    (repo / "README.md").write_text("dirty\n")
    with pytest.raises(TaskError, match="not clean"):
        m.submit(contract(repo))


def test_interrupted_task_recovered_on_restart(tmp_path):
    d = tmp_path / "state" / "tasks" / "T-9"
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps({"task_id": "T-9", "status": "running"}))
    m = mgr(tmp_path, FakeClient())
    assert m.status("T-9")["status"] == "interrupted"


def test_correction_continues_in_same_worktree(tmp_path, repo):
    fc = FakeClient(reply(call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2")),
                    reply(call("finish", summary="first")),
                    reply(call("read_file", path="src/a.py")),
                    reply(call("write_file", path="tests/test_more.py", content="def test_y():\n    pass\n")),
                    reply(call("finish", summary="fixed")))
    m = mgr(tmp_path, fc)
    first = m.submit(contract(repo))
    m.wait(30)
    second = m.submit(contract(repo, tid="T-2", allowed_paths=["tests/*"], continue_task="T-1"))
    m.wait(30)
    assert second["worktree"] == first["worktree"] and second["branch"] == "worker/T-1"
    res = m.result("T-2")
    assert res["status"] == "finished" and res["scope_violations"] == []  # src/a.py allowed via T-1
    assert sorted(res["changed_files"]) == ["src/a.py", "tests/test_more.py"]
    transcript = (tmp_path / "state/tasks/T-2/transcript.json").read_text()
    assert "X = 2" in transcript  # the correction saw the first task's change
    diff = m.diff("T-2")["diff"]
    assert "+X = 2" in diff and "test_more.py" in diff


def test_correction_validation(tmp_path, repo):
    m = mgr(tmp_path, FakeClient())
    with pytest.raises(TaskError, match="unknown task"):
        m.submit(contract(repo, tid="T-2", continue_task="nope"))


def test_diff_paging(tmp_path, repo):
    m = mgr(tmp_path, FakeClient(reply(call("write_file", path="src/big.py", content="y = 1\n" * 500)),
                                 reply(call("finish", summary="x"))))
    m.submit(contract(repo))
    m.wait(30)
    p1 = m.diff("T-1", max_chars=1000)
    assert len(p1["diff"]) == 1000 and p1["next_offset"] == 1000
    p2 = m.diff("T-1", offset=p1["next_offset"], max_chars=10**6)
    assert p2["next_offset"] is None and p1["diff"] + p2["diff"] == m.diff("T-1", max_chars=10**6)["diff"]


def test_corrupt_task_json_does_not_block_startup(tmp_path):
    bad = tmp_path / "state" / "tasks" / "bad"
    bad.mkdir(parents=True)
    (bad / "task.json").write_text("{half written")
    m = mgr(tmp_path, FakeClient())  # must not raise
    with pytest.raises(TaskError, match="corrupt"):
        m.result("bad")
