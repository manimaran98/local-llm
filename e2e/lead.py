"""Lead-side MCP client used until local-worker is approved in Claude Code.

    .venv\\Scripts\\python.exe e2e\\lead.py CONTRACT.json

Starts the real stdio server, submits the task, polls until it ends, then
prints the result and full diff and saves them to e2e/runs/<task_id>.json.
The server must stay alive while the task runs, so this is one process.
"""

import json
import sys
from pathlib import Path

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
PARAMS = StdioServerParameters(command=str(ROOT / ".venv/Scripts/python.exe"),
                               args=[str(ROOT / "worker/server.py")])


def j(res):
    if res.is_error:
        raise SystemExit(f"MCP error: {res.content[0].text}")
    return json.loads(res.content[0].text)


async def main(contract):
    async with Client(PARAMS, read_timeout_seconds=120) as c:
        tid = contract["task_id"]
        print("submitted:", j(await c.call_tool("submit_task", contract)), flush=True)
        while (s := j(await c.call_tool("get_task_status", {"task_id": tid})))["status"] == "running":
            await anyio.sleep(3)
        result = j(await c.call_tool("get_task_result", {"task_id": tid}))
        diff, offset = "", 0
        while offset is not None:
            page = j(await c.call_tool("get_workspace_diff", {"task_id": tid, "offset": offset}))
            diff, offset = diff + page["diff"], page["next_offset"]
    runs = ROOT / "e2e" / "runs"
    runs.mkdir(exist_ok=True)
    (runs / f"{tid}.json").write_text(json.dumps({"contract": contract, "result": result, "diff": diff},
                                                 indent=1), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("status", "changed_files", "scope_violations", "metrics")}, indent=1))
    print("report:", json.dumps(result["report"], indent=1))
    for t in result["test_runs"][-1:]:
        print(f"last test run exit={t['exit_code']}\n{t['stdout_tail'][-1200:]}")
    print("=== DIFF ===\n" + diff)


if __name__ == "__main__":
    anyio.run(main, json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
