# Phase 2: Local Worker Report

Date: 2026-12-14. Worker model: `qwen3.6:35b-a3b-coding` (fallback
`mimo-v2.6:9b-q4_K_M`), chosen in [bench/PHASE1_RESULTS.md](bench/PHASE1_RESULTS.md).

## What changed

| File | Purpose |
|---|---|
| `worker/policy.py` | Path containment (symlinks/junctions), always-restricted paths, command allowlist with timeout, post-task scope check |
| `worker/agent.py` | Ollama tool loop: default model/context from env, cancel signal, permitted commands per task, injectable client, progress callback, transcript |
| `worker/tasks.py` | **New.** `TaskManager`: contract validation, one task at a time, per-task branch + worktree, state/log/transcript on disk, scope post-check, status/result/cancel/paged diff, recovery of interrupted tasks |
| `worker/tests/test_tasks.py` | **New.** 11 tests using a fake model client |

## How a task runs

1. `submit(contract)` validates the contract. It must have the required fields,
   a safe `task_id` (`[A-Za-z0-9_-]`, max 64), `repository_root` at the repo top
   level, a **clean working tree**, and supported `permitted_commands`.
2. Creates branch `worker/<task_id>` from HEAD and a worktree at
   `.worker/tasks/<task_id>/worktree`. The developer's checkout is never edited.
3. The worker thread runs the model loop in the worktree.
4. When it ends: `git status` scope check. Any out-of-scope change becomes
   `rejected_out_of_scope`.
5. Writes `task.json`, `log.txt` and `transcript.json`. Nothing is committed.

Statuses: `running`, `finished`, `rejected_out_of_scope`, `cancelled`, `timeout`,
`step_limit`, `no_tool_calls`, `error`, `interrupted`.

## Commands and evidence

| Command | Result |
|---|---|
| `pytest worker\tests bench\test_graders.py` | 31 passed (exit 0) |
| Live smoke test: "Add `Cart.clear()` with a test", qwen3.6 | `finished` in 35.8 s, 10 tool calls, 0 bad, tests exit 0, changed `inventory/cart.py` + `tests/test_cart.py`, 0 scope violations, main checkout clean |

Unit tests cover: worktree isolation and evidence, out-of-scope post-check,
policy rejections (traversal, write outside allowed paths), cancellation, one
task at a time, model/connection errors, `pytest` not permitted, contract
validation (bad id, bad command, relative root, wrong types, missing fields,
dirty repo), interrupted-task recovery, diff paging. Plus the 13 policy tests
(including a real junction escape).

## Security and privacy

- Inference goes only to `http://127.0.0.1:11434`; no other network calls.
- The worker can read only inside its worktree and write only to `allowed_paths`.
  `.git`, `.env`, `*.pem`, `*.key` are always blocked.
- Only `pytest` can run. **Execution trust level 1:** tests the worker writes run
  with your user permissions (see the spec's *Execution trust boundary*).
- No secrets are passed or logged; logs and transcripts stay in `.worker/`.

## Known limits

- **Cancel** takes effect before the next model call; a call in progress
  finishes first (up to the 10-minute task limit).
- **pytest runs with the worker's own venv Python.** For a real project, that
  project's dependencies must be installed in the venv, or the command needs
  pointing at the project's interpreter. Decide this before Phase 4.
- Worktrees and `worker/*` branches are kept for review; removing them is a
  developer action (`git worktree remove`, `git branch -D`).
- Context is 16K; raising it pushes more of qwen3.6 onto the CPU.

## Next approval needed

Phase 3: expose `TaskManager` through a stdio MCP server (`worker/server.py`,
using the `mcp` package, which **you install**) and register it with Claude
Code via a project `.mcp.json`.
