# Phase 3: MCP Integration Report

Date: 2026-12-14. MCP SDK `mcp` 2.3.0 (installed in `.venv` at the developer's
request). Worker model: `qwen3.6:35b-a3b-coding`.

## What changed

| File | Purpose |
|---|---|
| `worker/server.py` | **New.** stdio MCP server `local-worker` with 5 tools. Task errors go back to Claude as MCP tool errors; crash details stay server-side. Logs at WARNING level to stderr (stdout is the protocol). |
| `worker/tests/test_server.py` | **New.** Full flow over MCP (in-memory), error mapping, and a real stdio launch. |
| `.mcp.json` | **New.** Project-scoped registration of `local-worker`. |

## Tools

| Tool | Does |
|---|---|
| `submit_task` | Validates the contract, creates branch `worker/<id>` + worktree, starts the worker, returns immediately |
| `get_task_status` | Status + live progress (steps, tool calls, tokens) |
| `get_task_result` | Report, changed files, scope violations, metrics, test output tails |
| `cancel_task` | Stops before the worker's next model call |
| `get_workspace_diff` | Diff vs base commit incl. new files, paged (`offset`, `next_offset`; max 60k chars per page, under Claude Code's 25k-token MCP output limit) |

## Evidence

| Check | Result |
|---|---|
| `pytest worker\tests bench\test_graders.py` | 34 passed |
| `claude mcp get local-worker` | Found, project scope, stdio. Status **Pending approval** |
| Live stdio run, unauthorized command (`powershell`) | Rejected with `unsupported permitted_commands` |
| Live stdio run, real task ("reject empty item names in `Cart.add`, add test") | `finished` in 32.6 s, 0 bad tool calls, tests exit 0, 2 files changed in scope, main checkout clean |
| Network locality during the live run | Server connected only to `127.0.0.1:11434` (Ollama) and local loopback sockets |

Corrections work as a follow-up task: Claude reviews the diff, then submits a
new task (new `task_id`) describing the fix.

## How to use

1. **Approve the server (developer):** start `claude` in `D:\local-llm` and
   accept `local-worker` when asked. Claude can't approve it for you.
2. To use it from **other projects**, register it at user scope (optional):
   ```bash
   claude mcp add --scope user --transport stdio --env WORKER_MODEL=qwen3.6:35b-a3b-coding local-worker -- D:\local-llm\.venv\Scripts\python.exe D:\local-llm\worker\server.py
   ```
3. Disable: `claude mcp remove local-worker -s project` (or delete `.mcp.json`).

## Security and privacy

Unchanged from Phase 2: local inference only, scoped paths, `pytest` only,
execution trust level 1, nothing committed by the worker. The MCP server opens no
network port (stdio).

## Remaining risks / next

- Phase 4 needs a **disposable real project** and a decision on how its tests
  run (the worker currently uses its own venv's Python and pytest).
- Task worktrees and branches accumulate under `.worker/tasks/`; clean up
  periodically (developer action).
