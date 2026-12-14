# Local Worker: Claude-led coding with a local Ollama model

Claude Code is the technical lead. A local model (`qwen3.6:35b-a3b-coding` on
Ollama) does bounded implementation tasks in isolated Git worktrees. Claude
reviews every result. Source code never leaves this machine except to Claude
itself.

- Spec: [claude_local_ollama_engineering_workflow.md](claude_local_ollama_engineering_workflow.md)
- Phase reports: [Phase 0](phase0_compatibility_report.md) · [Phase 1](bench/PHASE1_RESULTS.md) ·
  [Phase 2](PHASE2_REPORT.md) · [Phase 3](PHASE3_REPORT.md) · [Phase 4](PHASE4_REPORT.md)

## Architecture and data flow

```text
Claude Code ──stdio (MCP)──> worker/server.py        5 tools, no network port
                                │
                                v
                          worker/tasks.py         validate contract, one task at a time,
                                │                 branch worker/<id> + worktree,
                                │                 state in .worker/tasks/<id>/
                                v
                          worker/agent.py ──HTTP──> Ollama 127.0.0.1:11434 ──> qwen3.6 (GPU+CPU)
                                │                 tool loop: list/read/search/write/replace/run_tests/finish
                                v
                          worker/policy.py        path containment, restricted paths,
                                                  pytest-only allowlist, post-task scope check
```

A task's life: `submit_task` → worktree created from HEAD → model works →
`git status` scope check → `finished` / `rejected_out_of_scope` / … →
Claude reads `get_task_result` + `get_workspace_diff` → Claude verifies
independently → accept, or `submit_task` with `continue_task` for a correction.
The worker never commits.

| Path | What |
|---|---|
| `worker/` | `server.py` (MCP), `tasks.py` (task manager), `agent.py` (model loop), `policy.py` (safety) |
| `worker/tests/` | 32 unit tests (fake model client) |
| `bench/` | Phase 1 benchmark: sample repo, tasks, graders, runner, results |
| `e2e/` | Phase 4: throwaway `notes` repo, contracts, lead client, hidden checks |
| `.worker/tasks/<id>/` | Per task: `task.json`, `log.txt`, `transcript.json`, `worktree/` (git-ignored) |
| `.mcp.json` | Registers `local-worker` with Claude Code (project scope) |

## Install (from scratch)

Prerequisites: Windows 11, Git, Python 3.11+, Ollama ≥ 0.40, Claude Code.

```bash
cd D:\local-llm
```

```bash
python -m venv .venv
```

```bash
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

```bash
ollama pull qwen3.6:35b-a3b-coding
```

Optional fallback model (fully on GPU, 92% in the benchmark):

```bash
ollama pull mimo-v2.6:9b-q4_K_M
```

Check that everything works (expect `36 passed`):

```bash
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider worker\tests bench\test_graders.py
```

## Start and connect

1. Make sure Ollama is running (`ollama list` responds).
2. Run `claude` in `D:\local-llm`. The first time, **approve `local-worker`**
   when asked. Check with `claude mcp get local-worker`; the status should be
   connected, not "Pending approval".
3. Optional, to use the worker from other projects (user scope):
   ```bash
   claude mcp add --scope user --transport stdio --env WORKER_MODEL=qwen3.6:35b-a3b-coding local-worker -- D:\local-llm\.venv\Scripts\python.exe D:\local-llm\worker\server.py
   ```

Without Claude Code (scripts/CI), `e2e/lead.py CONTRACT.json` drives the same
server and saves the result and diff to `e2e/runs/`.

## Configuration

| Setting | Where | Default |
|---|---|---|
| Model | env `WORKER_MODEL` (in `.mcp.json`) | `qwen3.6:35b-a3b-coding` |
| Context length | env `WORKER_NUM_CTX` | `16384`. Higher pushes more of qwen3.6 onto the CPU; measure first |
| Task time limit | `TaskManager(time_limit=)` | 600 s |
| Max model steps | `agent.run_task(max_steps=)` | 40 |
| Command allowlist | `policy.COMMANDS` | `pytest` only |
| Always-restricted paths | `policy.ALWAYS_RESTRICTED` | `.git`, `.env*`, `*.pem`, `*.key` |
| Ollama URL | `agent.OLLAMA_URL` | `http://127.0.0.1:11434` |

To switch to the fallback model, set `WORKER_MODEL` to `mimo-v2.6:9b-q4_K_M` in
`.mcp.json` and restart Claude Code.

## MCP tools

| Tool | Arguments | Returns |
|---|---|---|
| `submit_task` | `task_id`, `objective`, `repository_root` (absolute, repo top level, **clean** tree), `allowed_paths` (fnmatch globs), `acceptance_criteria`; optional `context`, `requirements`, `constraints`, `restricted_paths`, `permitted_commands` (`["pytest"]` default, `[]` none), `continue_task` | `task_id`, `status`, `branch`, `worktree` |
| `get_task_status` | `task_id` | status + live progress |
| `get_task_result` | `task_id` | `report`, `changed_files`, `scope_violations`, `metrics`, `test_runs` tails |
| `cancel_task` | `task_id` | `cancelling` (takes effect before the next model call) |
| `get_workspace_diff` | `task_id`, `offset`, `max_chars` (≤60k) | `diff` page, `total_chars`, `next_offset` |

Statuses: `running`, `finished`, `rejected_out_of_scope`, `cancelled`,
`timeout`, `step_limit`, `no_tool_calls`, `error`, `interrupted`.

## Permissions and trust

- **Reads:** anything inside the task worktree except restricted paths.
- **Writes:** only `allowed_paths`; enforced per call **and** by a `git status`
  check after the task.
- **Commands:** `pytest` only, run with this venv's Python, 120 s timeout.
- **Execution trust level 1:** tests the worker writes run with your Windows
  user permissions. Don't point it at repos containing secrets.
- **Network:** the worker talks only to Ollama on `127.0.0.1`.
- **Ollama on the LAN:** deliberately exposed for your laptop. Firewall rules
  must be Private profile + local subnet only. Never port-forward 11434.

## Operational checklist

Before delegating:
- [ ] Target repo committed and clean (`git status` empty).
- [ ] Task is big enough to be worth it: test writing and multi-file features,
      yes; small edits and refactors, Claude does them directly
      (see [Phase 4 cost check](PHASE4_REPORT.md)).
- [ ] The repo's tests run with this venv's Python (install the repo's packages
      into `.venv` if needed).

After each task:
- [ ] `get_task_result`: status `finished`, `scope_violations` empty.
- [ ] Read `get_workspace_diff`.
- [ ] Run the **full** suite yourself; don't rely on the worker's summary.
- [ ] Accept (merge `worker/<id>` after committing in the worktree), correct
      (`continue_task`), or discard.

Weekly cleanup (developer action, removes work permanently):

```bash
git -C <repo> worktree list
```

```bash
git -C <repo> worktree remove D:\local-llm\.worker\tasks\<id>\worktree
```

```bash
git -C <repo> branch -D worker/<id>
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `local-worker` "Pending approval" | Approve it when starting `claude` in `D:\local-llm` |
| `working tree is not clean` | Commit or stash in the target repo first |
| `task ... is still running; one task at a time` | Wait, or `cancel_task` |
| Status `interrupted` | Claude Code stopped the server mid-task. Resubmit with a new `task_id`; the old worktree remains for inspection |
| Status `no_tool_calls` | The model stopped calling tools (seen once with mimo). Resubmit, or check `transcript.json` |
| Status `error` with connection text | Ollama isn't running: start it, then `ollama list` |
| Very slow (< 20 tok/s) | Another model is loaded too: `ollama ps`, then `ollama stop <name>`. Or `WORKER_NUM_CTX` too high |
| Tests fail with `ModuleNotFoundError` in the worker but not for you | The repo's packages aren't installed in `.venv` |
| `rejected_out_of_scope` | Something (often a test run) wrote outside `allowed_paths`; see `scope_violations` |

Logs: `.worker/tasks/<id>/log.txt` (events), `transcript.json` (full model
conversation), `task.json` (state and evidence).

## Known limitations

- Cancel isn't instant; a model call already in progress finishes first.
- Only `pytest` is supported, and it runs with this venv's interpreter.
- qwen3.6 fills the 16 GB GPU and runs about 40% on the CPU (still ~104 tok/s).
- The worker sometimes summarises a partial test run as success; its prompt now
  requires the full suite, but always verify.
- Benchmarks and E2E tests used small Python repos; expect lower success rates
  on large or unfamiliar codebases.

## Disable or revoke

- **Disable for this project:** `claude mcp remove local-worker -s project`, or
  delete `.mcp.json`.
- **Disable at user scope** (if added): `claude mcp remove local-worker -s user`.
- **Stop all model use:** quit Ollama from the tray, or run `ollama stop qwen3.6:35b-a3b-coding`.
- **Remove access to a repo:** remove its worktrees and `worker/*` branches
  (cleanup commands above).
