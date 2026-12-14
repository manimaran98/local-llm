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
| `worker/tests/` | 46 unit tests (fake model client, real cargo/npm runs) |
| `worker/cleanup.py` | Safe task cleanup (unlinks dependency junctions first) |
| `bench/` | Phase 1 benchmark (Python) + `lang_bench.py` (Rust, TypeScript) and results |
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

Check that everything works (expect `50 passed`):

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
| Context length | env `WORKER_NUM_CTX` | `32768` (16K overflowed on a real PHP repo; 32K measured at the same speed) |
| Task time limit | `TaskManager(time_limit=)` | 600 s |
| Max model steps | `agent.run_task(max_steps=)` | 40 |
| Command allowlist | `policy.COMMANDS` | see *Languages and check commands* |
| PHP executable | env `WORKER_PHP` (e.g. Herd/Laragon `php.exe`) | `php` on PATH |
| Always-restricted paths | `policy.ALWAYS_RESTRICTED` | `.git`; at any depth: `.env*`, `auth.json`, `id_rsa*`, `id_ed25519*`, `application-prod*.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks` |
| Extra env vars for check commands | env `WORKER_ENV_PASSTHROUGH` (comma-separated names) | none; only `policy.ENV_ALLOW` toolchain vars pass |
| Ollama URL | `agent.OLLAMA_URL` | `http://127.0.0.1:11434` |

To switch to the fallback model, set `WORKER_MODEL` to `mimo-v2.6:9b-q4_K_M` in
`.mcp.json` and restart Claude Code.

## Languages and check commands

If a contract leaves out `permitted_commands`, they're auto-detected from the
repo, keeping only commands that can run on this machine.

| Command | Detected by | Runs | Tested here |
|---|---|---|---|
| `pytest` | pytest.ini / pyproject.toml / setup.cfg / conftest.py | venv Python | ✅ benchmark 12/12 |
| `cargo check`, `cargo test` | Cargo.toml | cargo (shared `CARGO_TARGET_DIR` per repo under `.worker/cargo-target/`) | ✅ 4/4 |
| `npm test`, `npm run lint` | package.json scripts | npm (`CI=1`, so no watch mode) | ✅ 4/4 (TypeScript) |
| `tsc` | tsconfig.json | `npx --no-install tsc --noEmit` | ⚠ not yet |
| `maven test` / `gradle test` | mvnw.cmd / gradlew.bat in repo | the project's wrapper | ✅ Spring Boot benchmark 10/12 (bench/PHASE5_M3_RESULTS.md) |
| `php artisan test` | artisan | `WORKER_PHP`, or a PHP image with the compose runner | ✅ Laravel benchmark 6/8, compose runner only (bench/PHASE5_REPORT.md) |
| `pest` | vendor/bin/pest | same | ⚠ not yet |

Gitignored `node_modules` and `vendor` in the repo root are **linked**
(junctions) into each task worktree so tests run without reinstalling. The
worker can't read or write through them, but tests can. Monorepos with nested
`node_modules` aren't linked yet.

**Targeted runs.** The model's `run_tests` takes `select` (comma-separated test
names: letters, digits, `_ . $ # *`) and, for Maven/Gradle multi-module builds,
`module` (must be a detected module):

| Command | `select` becomes | `module` becomes |
|---|---|---|
| `maven test` | `-Dtest=A,B#m -Dsurefire.failIfNoSpecifiedTests=false` | `-pl <m> -am` |
| `gradle test` | `--tests A --tests B.m` | `:<m>:test` |
| `pytest` | `-k "a or b"` | — |
| `cargo test` | `-- a b` | — |
| `pest`, `php artisan test` | `--filter "a\|b"` | — |

Filtered runs show `select`/`module` in `test_runs`; verification always runs
the full suite without them.

**Framework hints.** When the worktree is a Spring Boot or Laravel project, a
short block (about 10 lines) is added to the model's system prompt. For Spring it
gives Spring Boot 3 or 4 test imports (`@MockitoBean`, not `@MockBean`, on
Boot 4) and says never to touch the build file; for Laravel it covers
Pest/PHPUnit style, `RefreshDatabase` and fakes. Other stacks get nothing,
which keeps the 32K context free.

A newly created `Cargo.lock` is tolerated by the scope check; a modified,
tracked one is a violation (dependency change).

## MCP tools

| Tool | Arguments | Returns |
|---|---|---|
| `submit_task` | `task_id`, `objective`, `repository_root` (absolute, repo top level, **clean** tree), `allowed_paths` (fnmatch globs), `acceptance_criteria`; optional `context`, `requirements`, `constraints`, `restricted_paths`, `permitted_commands` (`["pytest"]` default, `[]` none), `continue_task`, `verification` (see below) | `task_id`, `status`, `branch`, `worktree` |
| `inspect_project` | `repository_root` | read-only description for writing a contract: detected commands (and whether each can run on the host or in docker), Java build (Maven/Gradle, Java and Spring Boot versions, modules, test-scoped libraries, test profile names), Laravel (PHP/Laravel versions, Pest or PHPUnit, Sail, the DB `phpunit.xml` forces), compose files with services and images. Runs no project code; never reads secret files |
| `get_task_status` | `task_id` | status + live progress |
| `get_task_result` | `task_id` | `report` (the model's `summary`, `files_changed`, `uncovered`: what it says it did not cover or verify), `changes` (created/modified/deleted), `changed_files`, `scope_violations`, `generated_files`, `metrics`, `test_runs`: per run `command`, `exit_code`, `timed_out`, `duration_s`, `tests` (`passed`/`failed`/`errors`/`skipped`/`total`, first 20 `failures`, `source`: junit, summary or none), `run_dir` (full `stdout.txt`/`stderr.txt` + reports in `.worker/tasks/<id>/runs/<n>/`), output tails |
| `cancel_task` | `task_id` | `cancelling`: stops the model reply (the stream is closed, so Ollama stops generating) or the check command in progress, killing its process tree, within about a second; cancelled verification stays `not_run` |
| `get_workspace_diff` | `task_id`, `offset`, `max_chars` (≤60k) | `diff` page, `total_chars`, `next_offset` |

Statuses: `running`, `finished`, `rejected_out_of_scope`, `cancelled`,
`timeout`, `step_limit`, `no_tool_calls`, `error`, `interrupted`.

## Verification

After the model calls `finish` (and the scope check passes), the worker itself
re-runs every **required** check as a full suite on the final worktree. Only
that sets `verification.state` to `verified`; what the model says in `finish`
is never read. Contract field (all optional):

```json
"verification": {"required": ["pytest"], "optional": ["npm run lint"], "min_tests": 1}
```

- Default: every permitted command is required, `min_tests` 1.
- A required check fails on a non-zero exit, a timeout, a missing tool, or
  fewer parsed tests than `min_tests`. Optional failures are warnings.
- Files a verification run changes outside `allowed_paths` fail verification.
- `{"required": []}` skips it: state `not_run`, never `verified`.
- `get_workspace_diff` returns `diff_sha256` and `matches_verification`;
  `false` means the worktree changed after verification (e.g. a
  `continue_task` on top of it).
- `verified` means the suite passed, not that the change is right. Review the
  diff and the evidence.

## Mutation check: do the new tests catch anything?

Passing tests can still test nothing. After a task has ended, break the code on
purpose and see whether its tests notice:

```powershell
.venv\Scripts\python.exe -m worker.mutate TASK_ID mutants.json
```

```json
[{"label": "max 14 becomes 15", "file": "src/main/java/A.java", "old": "MAX = 14", "new": "MAX = 15"}]
```

You choose the mutants; `old` must occur exactly once. The check runs in a
disposable worktree with the task's own runner (setup steps and services
included), so neither the task's worktree nor your checkout is touched. The tests
must pass there first. Each mutant ends as `killed` (a test failed), `survived` (a
gap in the tests), `invalid` (the command failed but no test did, usually a
compile error) or `timeout`. Only `killed` counts. The result is also saved in
`.worker/tasks/<id>/mutations.json`. It can't run while a worker task is running,
and the worker's model can't call it.

In Python, a mutant that breaks an import makes every test fail, so it shows as
`killed`; check `failed_tests` when a result looks too easy.

## Docker runner (optional, per task)

`"environment": {"runner": "docker", "image": "eclipse-temurin:21-jdk", "cpus": 2, "memory": "4g"}`
runs every check command (the model's and verification's) in a throwaway
container on the task worktree instead of on the host:

- `docker run --rm`, `--network none`, read-only root filesystem (1 GB
  writable `/tmp`), `--cap-drop ALL`, `no-new-privileges`, user `1000:1000`,
  CPU / memory (no swap on top) / 2048-process limits, labelled with the task and state dir.
- Exactly three mounts, checked by a guard: the worktree (`/work`), the run's
  report folder (`/lw-report`), the shared cache volume `lw-cache` (`/cache`,
  `HOME`). Never the Docker socket or your checkout; no dependency junctions.
- Offline flags (`mvnw -o`, `gradlew --offline`, `cargo --offline`).
- Cancel and timeout `docker kill` the container. When no task is running,
  startup removes that state dir's leftover containers.

**The worker never downloads.** You pull the image and fill the cache once per
project, with network on:

```powershell
docker pull eclipse-temurin:21-jdk
.venv\Scripts\python.exe -m worker.container prepare D:\path\to\repo eclipse-temurin:21-jdk "maven test"
```

`prepare` runs that check once in the same container setup but with network,
so the wrapper, plugins and dependencies land in `lw-cache`. It runs the
project's tests and writes build output into that repo, like a normal build.

Limits: no disk quota (Docker Desktop can't enforce one per container); scripts
like `mvnw`/`gradlew` must have LF line endings (Spring Initializr's
`.gitattributes` does this). Docker Desktop's engine runs as root in its VM, so
the container boundary, not rootless Docker, is the isolation here.

## Compose runner: services for integration tests (optional, per task)

```json
"environment": {"runner": "compose", "image": "eclipse-temurin:21-jdk",
  "env": {"SPRING_DATASOURCE_URL": "jdbc:postgresql://db/app"},
  "services": {"db": {"image": "postgres:16-alpine",
                      "env": {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": "app"},
                      "mounts": [{"src": "db/init", "dst": "/docker-entrypoint-initdb.d"}],
                      "ready": ["pg_isready", "-U", "app"]}}}
```

The docker runner plus throwaway dependency services. The worker writes its
own compose file per task (`.worker/tasks/<id>/compose.json`) from the
contract; **the project's compose files are never used**, so nothing can
publish a port, read an `env_file` from your checkout, build, pull, or mount
the Docker socket.

- Services start (`up --wait`, healthcheck from `ready`) before the model runs,
  and `down -v` removes containers, network and volumes when the task ends,
  however it ends; recovery does the same for an interrupted task.
- One internal network per task (`lw-<id>`), shared only with that task's test
  containers: they reach services by name; nothing reaches the internet or
  the host. Service limits: 1 CPU, 1 GB, 512 processes, `no-new-privileges`.
- Service mounts: read-only folders inside the worktree only (no `..`, no
  absolute paths, no restricted paths).
- `env` values are passed to the test container. Use test-only credentials;
  never put real secrets in a contract.
- Service images must already be local (`docker pull` is yours). Database
  setup belongs in the init mounts or the tests themselves (`RefreshDatabase`).

### Setup steps (docker and compose runners)

`"setup": ["composer install"]` (or `"npm ci"`) installs dependencies into the
task worktree **offline, from the `lw-cache` volume**, after services start and
before the model runs. These run in the same locked-down container as the
checks, with `COMPOSER_HOME`/`npm_config_cache` on the cache volume and
`COMPOSER_DISABLE_NETWORK=1`. They are not model-callable. A failed step ends the
task with status `error` before any model call. `get_task_result` shows
`setup_runs`. Fill the cache once per project, with network, yourself:

```powershell
.venv\Scripts\python.exe -m worker.container prepare D:\path\to\repo lw-php:8.4 "composer install"
```

Laravel without PHP on the host works this way: `{"runner": "compose", "image":
"lw-php:8.4", "setup": ["composer install"], "env": {test-only APP_KEY,
DB_*}, "services": {"db": postgres}}`. Use bench/laravel/Dockerfile for the image,
and see bench/PHASE5_M8_RESULTS.md.

## Permissions and trust

- **Reads:** anything inside the task worktree except restricted paths; `search` and
  `list_files` skip restricted files and never read through junctions.
- **Writes:** only `allowed_paths`; enforced per call **and** by a `git status`
  check after the task.
- **Commands:** only the allowlisted check commands, no arguments except test
  file paths for pytest/pest/artisan; 120–600 s timeouts. `npm test`, the
  Maven/Gradle wrappers and test files run project-defined code. They get only
  toolchain env vars (`policy.ENV_ALLOW`), not your tokens; a timeout kills the
  whole process tree. Untracked build output outside `allowed_paths`
  (`__pycache__`, `target`, `build`, `.gradle`, new `Cargo.lock`) is reported as
  `generated_files`, not as a scope violation, and is left out of the diff.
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
- [ ] The repo's dependencies are installed in **your** checkout
      (`node_modules`, `vendor`, cargo/maven caches). Python repos: their
      packages must be in `D:\local-llm\.venv`.

After each task:
- [ ] `get_task_result`: status `finished`, `scope_violations` empty.
- [ ] Read `get_workspace_diff`.
- [ ] Run the **full** suite yourself; don't rely on the worker's summary.
- [ ] Accept (merge `worker/<id>` after committing in the worktree), correct
      (`continue_task`), or discard.

Cleanup (developer action, removes the task's work permanently):

> ⚠️ **Never use `git worktree remove` on a task worktree.** Worktrees may contain
> junctions to your real `node_modules` / `vendor`, and git follows them and
> **deletes the real folders** (verified on this machine). Use the cleanup
> script, which unlinks them first:

```bash
D:\local-llm\.venv\Scripts\python.exe -m worker.cleanup <task_id> --delete-branch
```

Leave out `--delete-branch` to keep the `worker/<id>` branch.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `local-worker` "Pending approval" | Approve it when starting `claude` in `D:\local-llm` |
| `working tree is not clean` | Commit or stash in the target repo first |
| `task ... is still running; one task at a time` | Wait, or `cancel_task` |
| `another worker process is running a task` | Another Claude Code session's worker holds `.worker/runner.lock`; one task at a time across all sessions. Wait for it, or cancel it from that session |
| Status `interrupted` | Claude Code stopped the server mid-task (detected at the next start, only when no other worker is running). `worktree_changes_at_recovery` lists what it left. Never resumed automatically: review the diff, then resubmit or `continue_task` |
| Status `no_tool_calls` | The model stopped calling tools (seen once with mimo). Resubmit, or check `transcript.json` |
| Status `error` with connection text | Ollama isn't running: start it, then `ollama list` |
| Very slow (< 20 tok/s) | Another model is loaded too: `ollama ps`, then `ollama stop <name>`. Or `WORKER_NUM_CTX` too high |
| Tests fail with `ModuleNotFoundError` in the worker but not for you | Python: the repo's packages aren't installed in `.venv`. Node/PHP: `node_modules`/`vendor` missing in your checkout, or not gitignored, so not linked |
| `not runnable here: [...]` on submit | The tool isn't installed/on PATH, or the repo has no `mvnw.cmd`/`gradlew.bat`. PHP: set `WORKER_PHP` |
| Status `step_limit` with many repeated `read_file` calls | Usually context overflow; see `transcript.json`. Split the task or put key code in `context` |
| `rejected_out_of_scope` | Something (often a test run) wrote outside `allowed_paths`; see `scope_violations` |

Logs: `.worker/tasks/<id>/log.txt` (events), `transcript.json` (full model
conversation), `task.json` (state and evidence).

## Known limitations

- Laravel was tested only in containers, not with a host PHP (`WORKER_PHP`); Pest and
  Java in Docker are untested. Java needs the project's wrapper.
- `inspect_project` reads Gradle files with regexes and compose files by
  indentation (no YAML library): it is a best effort, so check anything that matters.
- qwen3.6 fills the 16 GB GPU and runs about 40% on the CPU (~103 tok/s at the 32K default context).
- The worker sometimes summarises a partial test run as success; its prompt now
  requires the full suite, but always verify.
- Benchmarks and E2E tests used small Python repos; expect lower success rates
  on large or unfamiliar codebases.

## Disable or revoke

- **Disable for this project:** `claude mcp remove local-worker -s project`, or
  delete `.mcp.json`.
- **Disable at user scope** (if added): `claude mcp remove local-worker -s user`.
- **Stop all model use:** quit Ollama from the tray, or run `ollama stop qwen3.6:35b-a3b-coding`.
- **Remove access to a repo:** remove its task worktrees and `worker/*` branches
  with `python -m worker.cleanup` (never plain `git worktree remove`).
