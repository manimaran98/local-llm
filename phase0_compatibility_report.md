# Phase 0: Compatibility Report

Date: 2026-12-14. Discovery only; nothing installed or changed.

Legend: **[V]** verified on this machine or in current official docs ·
**[S]** from a doc summary, re-check at implementation · **[A]** assumption.

## 1. Machine and runtimes

| Item | Result |
|---|---|
| OS | Windows 11 Pro 10.0.26300 [V] |
| PowerShell | 7.7.1 [V] |
| GPU | RTX 5070 Ti, 16,303 MiB, driver 621.40, ~1.3 GB in use at idle [V] |
| CPU / RAM | Core Ultra 5 225 / 31.6 GB [V] |
| Disk free | C: 451 GB, D: 459 GB [V] |
| Git | 2.53.0 [V] |
| Python | 3.11.9 (meets MCP SDK minimum of 3.11) [V] |
| uv | **not installed**; plain `venv` + `pip` is enough [V] |
| Node | 25.8.1 (not needed for v1) [V] |
| Docker | 29.8.2 (option for isolated execution later) [V] |
| Windows Sandbox | unknown, needs an admin check [A] |
| Claude Code | 2.1.346 [V] |
| Ollama | 0.40.22, API reachable on 127.0.0.1:11434 [V] |

## 2. Ollama state

**Security issue: Ollama is exposed to the network.** [V]

- The server log shows `OLLAMA_HOST:http://0.0.0.0:11434`, yet no
  `OLLAMA_HOST` env var is set (process, user or machine). The Ollama app
  itself is setting it, most likely its "expose to network" option
  (the setting's location is not confirmed) [A].
- It is listening on `:::11434` (all interfaces) and answered on the
  WSL virtual adapter's IP, not only on localhost.
- Windows Firewall has two **inbound Allow rules for `ollama.exe` on the
  Public profile**. On public Wi-Fi, other devices could use your
  models. Your current network (Wi-Fi 2) is set to Private, so these
  rules don't apply right now.
- This conflicts with the spec ("never expose the Ollama API").

**Fix (needs your approval, it changes machine settings):** turn off the
network-exposure option in the Ollama app's settings, restart Ollama,
confirm the listener is `127.0.0.1:11434`, and disable the two
inbound firewall rules.

Other settings [V]:

- `disable_ollama_cloud: true` in `~/.ollama/server.json`. Good.
- `OLLAMA_CONTEXT_LENGTH=32768` set by the app. The spec says to start at
  8K–16K, so the worker will pass `options.num_ctx` per request.
- `OLLAMA_KEEP_ALIVE=5m`, flash attention off.

Models already installed [V] (quantization/context not yet checked with
`ollama show`):

| Tag | Size | Fits 16 GB VRAM? |
|---|---|---|
| `gpt-oss:20b` | 13 GB | Yes, with limited room for KV cache |
| `devstral-small-2:latest` | 15 GB | Tight; KV cache may spill to CPU |
| `qwen3.6:27b` | 17 GB | **No**, partial CPU offload, expect slow |

All three are candidates for Phase 1, so no new downloads are needed to
start benchmarking.

## 3. Current documentation findings

### Claude Code MCP (code.claude.com/docs/en/mcp)

- Add a stdio server:
  `claude mcp add --transport stdio <name> -- <command> [args...]`,
  env with `--env KEY=value` [V]. Scopes `local` (default), `project`
  (writes `.mcp.json`), `user` [S].
- `.mcp.json`: `{"mcpServers": {"<name>": {"command", "args", "env"}}}` [V].
- `MAX_MCP_OUTPUT_TOKENS` default **25,000 tokens** [V].
  `get_workspace_diff` must truncate or page large diffs.
- `MCP_TOOL_TIMEOUT` unset means a very long limit (~28 h). Stdio idle
  timeout is 30 min, and calls auto-background after ~2 min [S]. The hard
  timeout is less of a constraint than the spec assumed, but the async
  `submit_task` / `get_task_status` design is still right for progress,
  cancellation and the 30-min idle limit.
- On Windows, Claude Code closes stdin and then kills the server's
  process tree after 300 ms [V]. The server must not count on graceful
  shutdown, so running tasks should be recorded on disk.

### MCP Python SDK

- Package `mcp` (`pip install "mcp[cli]"`), Python 3.11+ [V].
- The README now shows v2 style: `from mcp.server import MCPServer` [V].
  Pin the exact version at install and follow its docs; older tutorials
  use `FastMCP`.

### Ollama API

- `POST /api/chat` with `tools`; the response has
  `message.tool_calls[].function.{name, arguments}`, and `arguments` is
  already a JSON object [V].
- Tool results go back as `{"role": "tool", "tool_name": ..., "content": ...}`,
  with **no call ID**, so parallel tool calls must be matched by order [V].
- `stream` defaults to `true`; send `false` [V]. Use `options.num_ctx`
  and top-level `keep_alive` [V].
- Python client: package `ollama` [V].

## 4. Gaps to resolve before Phase 1

1. **Fix the Ollama network exposure** (above).
2. **`D:\local-llm` is not a Git repository.** Approve `git init` so the
   worker code itself has history.
3. **Target project:** which repository should the benchmark and the
   end-to-end test use? The spec needs a disposable, non-production repo.
   I suggest a small sample repo created inside `D:\local-llm`.
4. **Go/no-go bar:** confirm 3 runs per task and an 80% pass rate, plus a
   time limit per task (suggest 10 min).
5. **Execution trust level:** confirm level 1 (own worktree, trusted
   local worker) for v1.

### Decisions (approved 2026-12-14)

All five defaults were approved:

1. ~~Close Ollama exposure.~~ **Revised:** keep LAN exposure for laptop
   access, with the firewall restricted to Private profile + local
   subnet (the developer runs the admin command). See the spec's
   *Model selection and Ollama configuration* section.
2. `git init` on `D:\local-llm`: done.
3. Bench and end-to-end target: a throwaway sample repo under `bench\`.
4. Go/no-go bar: 3 runs per task, ≥80% pass rate, 10 min per task.
5. Execution trust level 1: a per-task Git worktree, with the worker
   trusted under the developer's account.

Note: models are stored in `D:\VM\ollama\models` (app setting).

## 5. Proposed plan (Phases 1–3)

Stack: Python 3.11 + `venv`, packages `mcp` and `ollama` only (plus
`pytest` for tests). No orchestration framework, database or queue.

```text
D:\local-llm\
  claude_local_ollama_engineering_workflow.md
  phase0_compatibility_report.md
  bench\            Phase 1: sample repo + benchmark tasks + results
  worker\
    policy.py       path/scope/command allowlist checks
    agent.py        Ollama tool-calling loop (read/search/edit/run)
    tasks.py        task state on disk, worktree setup, scope post-check
    server.py       MCP stdio server: submit/status/result/cancel/diff
    tests\          path traversal, junctions, allowlist, cancel, errors
  .mcp.json         project-scoped Claude Code registration
```

- **Phase 1:** build the sample repo and 4 benchmark tasks, then run all
  three installed models through a minimal tool loop at `num_ctx` 16K.
  Record pass rate, tool-call validity, time, tokens/s and VRAM
  (`ollama ps`, `nvidia-smi`).
- **Phase 2:** `policy.py`, `agent.py` and `tasks.py` with unit tests.
- **Phase 3:** `server.py` registered via `.mcp.json`. Test rejection
  of unauthorized paths and commands, and confirm no non-local traffic.

Risks: tool-calling reliability at this model size (the go/no-go bar
covers it), `qwen3.6:27b` speed with CPU offload, and MCP SDK v2 API
churn (pin versions).
