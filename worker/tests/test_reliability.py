"""Phase 5 M4: one runner across processes, cancel at any point, recovery, idempotent cleanup."""

import json
import sys
import threading
import time

import pytest
from ollama import ChatResponse, Message

from worker import agent, policy
from worker.tasks import TaskError, TaskManager
from worker.tests.test_tasks import FakeClient, call, contract, mgr, reply, repo  # noqa: F401 (fixture)

FIX = call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2")
SLEEP = {"argv": [sys.executable, "-c", "import time; time.sleep(60)"], "paths": True, "timeout": 120}


def wait_for(pred, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def task_json(tmp_path, tid="T-1"):
    return json.loads((tmp_path / "state" / "tasks" / tid / "task.json").read_text(encoding="utf-8"))


def test_one_runner_across_managers_and_no_false_recovery(tmp_path, repo):
    gate = threading.Event()

    def blocked():
        gate.wait(10)
        return reply(call("finish", summary="done"))

    m1 = mgr(tmp_path, FakeClient(blocked))
    m1.submit(contract(repo))
    m2 = mgr(tmp_path, FakeClient(reply(call("finish", summary="done"))))  # e.g. a second Claude Code session
    assert task_json(tmp_path)["status"] == "running"  # m2 did not mark m1's live task interrupted
    with pytest.raises(TaskError, match="another worker process"):
        m2.submit(contract(repo, tid="T-2"))
    gate.set()
    m1.wait(10)
    m2.submit(contract(repo, tid="T-2"))  # lock released when m1's task ended
    m2.wait(10)
    assert m2.result("T-2")["status"] == "finished"


def test_failed_submit_releases_the_lock(tmp_path, repo):
    m = mgr(tmp_path, FakeClient(reply(call("finish", summary="done"))))
    with pytest.raises(TaskError):
        m.submit(contract(repo, allowed_paths="src/*"))  # invalid contract
    m.submit(contract(repo))
    m.wait(10)


class EndlessStream:
    """Streams one content chunk every 50 ms until closed."""

    def __init__(self):
        self.closed = False

    def chat(self, **kw):
        def gen():
            try:
                while True:
                    time.sleep(0.05)
                    yield ChatResponse(model="fake", message=Message(role="assistant", content="thinking..."))
            finally:
                self.closed = True
        return gen()


def test_cancel_mid_reply_stops_the_stream(tmp_path, repo):
    client = EndlessStream()
    m = mgr(tmp_path, client)
    m.submit(contract(repo))
    time.sleep(0.3)
    start = time.monotonic()
    m.cancel("T-1")
    m.wait(5)
    assert time.monotonic() - start < 2
    assert m.result("T-1")["status"] == "cancelled" and client.closed  # closed stream = Ollama stops


def test_cancel_during_a_check_command_kills_it(tmp_path, repo, monkeypatch):
    monkeypatch.setitem(policy.COMMANDS, "pytest", SLEEP)
    m = mgr(tmp_path, FakeClient(reply(FIX), reply(call("run_tests"))))
    m.submit(contract(repo))
    assert wait_for(lambda: m._progress.get("T-1", {}).get("steps") == 2)
    time.sleep(0.5)  # inside run_tests now
    start = time.monotonic()
    m.cancel("T-1")
    m.wait(10)
    assert time.monotonic() - start < 5
    res = m.result("T-1")
    assert res["status"] == "cancelled" and res["verification"]["state"] == "not_run"
    assert task_json(tmp_path)["test_runs"][0]["cancelled"] is True


def test_cancel_during_verification_leaves_it_not_run(tmp_path, repo, monkeypatch):
    monkeypatch.setitem(policy.COMMANDS, "pytest", SLEEP)
    m = mgr(tmp_path, FakeClient(reply(FIX), reply(call("finish", summary="done"))))
    m.submit(contract(repo))
    assert wait_for(lambda: m._progress.get("T-1", {}).get("phase") == "verifying")
    time.sleep(0.5)
    m.cancel("T-1")
    m.wait(10)
    v = m.result("T-1")["verification"]
    assert v["state"] == "not_run" and v["warnings"] == ["cancelled during verification"]


def test_model_is_warned_two_steps_before_the_limit(tmp_path, repo):
    fc = FakeClient(*[reply(call("list_files")) for _ in range(5)])
    r = agent.run_task(contract(repo), "fake", repo, max_steps=5, client=fc)
    notes = [i for i, x in enumerate(r["transcript"]) if x.get("role") == "user" and "steps left" in x["content"]]
    assert r["status"] == "step_limit" and len(notes) == 1
    assert sum(1 for x in r["transcript"][notes[0]:] if x.get("role") == "assistant") == 2


def test_recovery_records_what_the_interrupted_task_left(tmp_path, repo):
    m = mgr(tmp_path, FakeClient(reply(FIX), reply(call("finish", summary="done"))))
    m.submit(contract(repo))
    m.wait(10)
    t = task_json(tmp_path)
    t["status"] = "running"  # as if the server was killed mid-task
    (tmp_path / "state" / "tasks" / "T-1" / "task.json").write_text(json.dumps(t), encoding="utf-8")
    TaskManager(state_dir=tmp_path / "state", model="fake", client=FakeClient())
    t = task_json(tmp_path)
    assert t["status"] == "interrupted" and t["worktree_changes_at_recovery"] == ["src/a.py"]


def test_cleanup_is_idempotent(tmp_path, repo):
    m = mgr(tmp_path, FakeClient(reply(call("finish", summary="done"))))
    m.submit(contract(repo))
    m.wait(10)
    assert m.cleanup("T-1", delete_branch=True)["branch_deleted"]
    m.cleanup("T-1", delete_branch=True)  # worktree and branch already gone: no error


def test_only_consecutive_text_replies_end_the_task(tmp_path, repo):
    text, work = reply(content="All tests pass."), reply(call("list_files"))
    m = mgr(tmp_path, FakeClient(text, text, work, text, text, reply(call("finish", summary="done"))))
    m.submit(contract(repo, verification={"required": []}))
    m.wait(10)
    r = m.result("T-1")
    assert r["status"] == "finished" and r["metrics"]["no_tool_turns"] == 4  # the total is still reported
    m.client = FakeClient(*[text] * 4)
    m.submit(contract(repo, tid="T-2"))
    m.wait(10)
    assert m.result("T-2")["status"] == "no_tool_calls"
