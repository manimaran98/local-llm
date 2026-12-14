import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from worker import server
from worker.tasks import TaskManager
from worker.tests.test_tasks import FakeClient, call, contract, reply, repo  # noqa: F401 (fixture)

SERVER = Path(server.__file__)


def run(coro_fn):
    return anyio.run(coro_fn)


def data(res):
    assert not res.is_error, res.content[0].text
    return json.loads(res.content[0].text)


def test_full_flow_over_mcp(tmp_path, repo, monkeypatch):
    fc = FakeClient(reply(call("replace_in_file", path="src/a.py", old="X = 1", new="X = 2")),
                    reply(call("run_tests")),
                    reply(call("finish", summary="X is 2", files_changed=["src/a.py"])))
    monkeypatch.setattr(server, "manager", TaskManager(state_dir=tmp_path / "s", model="fake", client=fc))

    async def go():
        async with Client(server.mcp) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {"submit_task", "get_task_status", "get_task_result", "cancel_task", "get_workspace_diff",
                             "inspect_project"}
            info = data(await c.call_tool("inspect_project", {"repository_root": str(repo)}))
            assert info["java"] is None and "pytest" in info["commands"]["supported"]
            sub = data(await c.call_tool("submit_task", contract(repo)))
            assert sub["status"] == "running"
            for _ in range(200):
                if data(await c.call_tool("get_task_status", {"task_id": "T-1"}))["status"] != "running":
                    break
                await anyio.sleep(0.05)
            res = data(await c.call_tool("get_task_result", {"task_id": "T-1"}))
            assert res["status"] == "finished" and res["test_runs"][0]["exit_code"] == 0
            diff = data(await c.call_tool("get_workspace_diff", {"task_id": "T-1"}))
            assert "+X = 2" in diff["diff"]

    run(go)


def test_errors_come_back_as_mcp_errors(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(server, "manager", TaskManager(state_dir=tmp_path / "s", model="fake", client=FakeClient()))

    async def go():
        async with Client(server.mcp) as c:
            bad = await c.call_tool("submit_task", contract(repo, permitted_commands=["powershell"]))
            assert bad.is_error and "unsupported permitted_commands" in bad.content[0].text
            unknown = await c.call_tool("get_task_status", {"task_id": "nope"})
            assert unknown.is_error and "unknown task" in unknown.content[0].text
            evil = await c.call_tool("get_task_status", {"task_id": "../x"})
            assert evil.is_error and "invalid task_id" in evil.content[0].text

    run(go)


def test_real_stdio_server_starts_and_lists_tools():
    """Launches the server exactly as Claude Code will (python path + script path)."""
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], cwd=str(Path.home()))

    async def go():
        async with Client(params, read_timeout_seconds=60) as c:
            return {t.name for t in (await c.list_tools()).tools}

    assert "submit_task" in run(go)
