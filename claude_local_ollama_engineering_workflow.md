# Claude-Led Local Ollama Engineering Workflow

## Purpose

Build a local-first software engineering workflow in which **Claude Code
is the technical lead** and a **local model served by Ollama is the
implementation worker**.

Claude owns requirements, architecture, planning, task decomposition,
technical decisions, and final review. The local worker performs bounded
implementation tasks, investigates assigned issues, writes tests, and
reports its work.

The system must run on this Windows 11 workstation:

-   GPU: NVIDIA GeForce RTX 5070 Ti, 16 GB VRAM
-   CPU: Intel Core Ultra 5 225
-   RAM: 32 GB DDR5
-   Runtime: Ollama for local inference
-   Primary IDE/workflow: VS Code and Claude Code
-   Cloud policy: Claude is intentionally cloud-hosted; **all delegated
    local-model inference and local worker execution must stay on this
    machine**. Do not send project source code to any additional cloud
    model or service.

## Core operating principle

> Claude decides what should be built and why. The local worker
> implements only the approved task. Claude reviews the result before it
> is accepted.

Do not create a peer-to-peer arrangement where both models independently
make architecture decisions or edit the same files without coordination.

## Target architecture

``` text
Developer
   |
   v
Claude Code (Technical Lead)
   |  requirements, architecture, task breakdown,
   |  acceptance criteria, review and approval
   |
   v
Local delegation interface (MCP server/tool)
   |
   v
Local coding worker / agent
   |
   +---- Ollama local API ----> Local model on RTX 5070 Ti
   |
   +---- Scoped workspace tools
   |       - read/search project files
   |       - edit assigned files
   |       - run approved commands and tests
   |       - inspect Git diff/status
   |
   v
Task report + changed-file list + test output
   |
   v
Claude reviews implementation and Git diff
   |
   +---- accept
   |
   +---- request corrections from local worker
   |
   +---- ask developer for approval when required
```

The MCP layer is the delegation boundary. Claude Code should call
explicit tools exposed by the local MCP server. The MCP server should
invoke a local agent/runtime that talks to Ollama. Do not assume that
Ollama by itself is an autonomous coding agent; inference, tool
execution, and workspace permissions are separate responsibilities.

## Responsibilities

### Claude Code --- technical lead

Claude must:

1.  Clarify requirements and identify missing information before
    implementation.
2.  Inspect the repository and understand existing conventions before
    proposing changes.
3.  Produce or update the design and implementation plan.
4.  Define task boundaries, affected files/modules, dependencies, and
    acceptance criteria.
5.  Delegate small, independently verifiable tasks to the local worker.
6.  Review the worker's report, test output, and Git diff.
7.  Reject changes that violate requirements, architecture, security, or
    existing conventions.
8.  Request targeted corrections when appropriate.
9.  Ask the developer before high-impact or destructive actions.
10. Provide a final summary of decisions, changes, tests, risks, and
    remaining work.

Claude remains accountable for architecture and acceptance. It must not
blindly trust a worker's claim that tests passed; it should inspect the
evidence and, where practical, independently verify critical results.

### Local Ollama worker --- implementation engineer

The local worker must:

1.  Follow the task specification exactly.
2.  Read relevant code and project instructions before editing.
3.  Reuse existing patterns and dependencies unless the task explicitly
    authorizes a change.
4.  Make the smallest coherent change that satisfies the acceptance
    criteria.
5.  Add or update tests for changed behavior.
6.  Run only relevant, permitted tests and commands.
7.  Never change architecture, public contracts, dependencies, database
    schema, or unrelated files without explicit task authorization.
8.  Report uncertainty, blockers, assumptions, and failed tests
    honestly.
9.  Return a list of changed files and a concise explanation of each
    change.
10. Never claim success without command output or other verifiable
    evidence.

The local worker is not authorized to approve its own work or redefine
the task.

## Task contract

Every delegated task should include the following fields. Use JSON or an
equivalent structured format internally.

``` json
{
  "task_id": "TASK-001",
  "objective": "A single measurable implementation objective",
  "repository_root": "Absolute path to the approved workspace",
  "context": "Relevant architecture and existing behavior",
  "allowed_paths": ["src/Feature/**", "tests/Feature/**"],
  "restricted_paths": ["secrets/**", ".env", "infra/production/**"],
  "requirements": [
    "Requirement one",
    "Requirement two"
  ],
  "acceptance_criteria": [
    "Observable condition one",
    "Relevant automated tests pass"
  ],
  "constraints": [
    "Preserve existing API contracts",
    "Do not add dependencies without approval"
  ],
  "permitted_commands": [
    "Project-specific build and test commands"
  ],
  "requires_human_approval": [
    "Dependency changes",
    "Database migrations",
    "Destructive operations"
  ],
  "expected_report": [
    "Summary",
    "Files changed",
    "Commands executed and results",
    "Tests and evidence",
    "Risks and unresolved issues"
  ]
}
```

Never pass secrets, access tokens, passwords, private keys, or
production credentials in task context.

## Required MCP tool design

Implement a small, auditable local MCP server. Prefer narrow tools over
a general unrestricted shell.

Suggested tools:

| Tool | Purpose |
|---|---|
| `submit_task` | Submit a bounded implementation task to the local worker; returns a task ID |
| `get_task_status` | Read task state and progress |
| `get_task_result` | Retrieve the worker report and test evidence |
| `cancel_task` | Stop a running task |
| `get_workspace_diff` | Return the Git diff for the task's worktree |

Use the asynchronous task-ID pattern above. Local inference on this
hardware can run for minutes per task. Async calls allow progress
checks and cancellation, and avoid Claude Code's stdio idle timeout and
auto-backgrounding of long tool calls (see Phase 0 report). Persist task
state on disk, because on Windows Claude Code kills the server process
tree on shutdown.

The worker processes **one task at a time**. `submit_task` must reject
a new task while another is running.

The MCP server must:

-   Use the **stdio transport** (Claude Code launches it as a local
    subprocess). This opens no network port. Only use an HTTP transport
    if a separately reviewed requirement needs it, and then bind to
    `127.0.0.1` only.
-   Use the official, currently supported MCP SDK and Claude Code
    configuration format. Verify current documentation before
    implementation; do not invent configuration keys.
-   Validate every path against the approved repository root and
    allowed-path list.
-   Prevent path traversal and escapes via symlinks **and Windows
    junctions/reparse points** (resolve the real path before checking).
-   Avoid exposing arbitrary unrestricted shell execution.
-   Use an explicit command allowlist and working directory.
-   Apply command timeouts and capture exit codes/stdout/stderr.
-   Keep task logs locally and avoid logging secrets.
-   Return structured errors instead of silently swallowing failures.
-   Never expose the Ollama API or MCP server to the public internet.
-   Make cancellation and failure states explicit.

## Execution trust boundary

The command allowlist limits **which commands** run, not **what code**
they run. The worker writes test and source files and then runs them via
allowed commands (`pytest`, `npm test`, etc.), so an allowed test
command can execute arbitrary worker-written code with the developer's
user permissions.

Choose one level explicitly and record it in the setup guide:

1.  **Trusted local worker (v1 default):** run each task in its own Git
    worktree under the developer's account. Accept that worker-written
    code runs with user permissions. Keep secrets, `.env` files and
    credentials out of the worktree.
2.  **Isolated worker:** run task execution inside Windows Sandbox, a
    container or a separate low-privilege account with no network access
    and no access to the user profile.

Moving from level 1 to level 2 is a hardening step, not a v1
requirement, but the chosen level must be stated, not implied.

## Scope enforcement

Do not rely on the worker's prompt to keep it inside `allowed_paths`.
Enforce scope after every task, in the MCP server:

1.  Run `git status --porcelain` and `git diff --name-only` in the task
    worktree (include untracked files).
2.  If any changed or new file falls outside `allowed_paths`, or inside
    `restricted_paths`, mark the task `rejected_out_of_scope` and report
    the offending paths. Do not present the diff as acceptable.
3.  Claude decides whether to discard the worktree or request a
    correction.

This post-check is the primary guard; in-process path validation is a
second layer.

## Workspace and Git safety

Each delegated task runs in its own Git worktree on a task-specific
branch. The worker never edits the developer's main checkout.

Before a task:

1.  Check `git status`.
2.  Record the current branch and baseline commit.
3.  Confirm the working tree is clean, or ask the developer how to
    handle existing changes.
4.  Create a task-specific branch and worktree.
5.  Record allowed paths and permitted commands.

After a task:

1.  Inspect `git status` and the complete diff.
2.  Run the scope check (see *Scope enforcement*).
3.  Review generated files and dependency lockfiles.
4.  Run relevant tests.
5.  Keep the changes uncommitted until Claude review and developer
    approval, unless the developer explicitly authorizes commits.

Never reset, clean, force-push, delete branches, overwrite user changes,
or commit/push/deploy without explicit approval.

## Human approval gates

Require developer approval before:

-   Installing, removing, or upgrading dependencies.
-   Changing database schemas or running migrations against
    shared/non-test databases.
-   Modifying authentication, authorization, payment, encryption, or
    security-sensitive code.
-   Accessing production systems or credentials.
-   Deleting, moving, or bulk-modifying files.
-   Running destructive commands.
-   Committing, pushing, releasing, or deploying.
-   Expanding the worker's allowed paths or command permissions.

The worker may run ordinary local tests and builds when those commands
are in the approved allowlist.

## Model selection and Ollama configuration

Do not assume a model name, tag, quantization, context size, or VRAM
requirement from this document. Before choosing a model:

1.  Check the current Ollama version and official model library.
2.  Identify models that support reliable tool calling and coding tasks.
3.  Verify the exact Ollama tag and its download size.
4.  Check the model's quantization and context-length requirements.
5.  Prefer a model that fits in 16 GB VRAM with room for KV cache and
    runtime overhead.
6.  Benchmark on this actual machine using representative repository
    tasks.
7.  Compare correctness, tool-call reliability, latency, tokens/second,
    and memory use.
8.  Keep only the best practical model initially; add a second model
    only if it has a distinct measurable benefit.

Start with a moderate context window (for example, 8K or 16K) and
increase only after measuring memory use and quality. Do not assume the
advertised maximum context is practical on this hardware.

Verify GPU placement with `ollama ps` while a model is loaded and
inspect NVIDIA usage with `nvidia-smi`. Record actual results. Avoid
claiming full GPU acceleration unless the runtime confirms it.

Ollama should remain local. Configure the worker to use the local Ollama
endpoint (normally `http://127.0.0.1:11434`) and verify that no
model-provider fallback or remote inference is enabled.

**Decision (2026-12-14):** the developer keeps Ollama exposed on the
LAN (Ollama app "expose" setting, `0.0.0.0`) so a laptop on the home
network can use it. Conditions:

-   Windows Firewall rules for `ollama.exe` allow the **Private profile
    and local subnet only**, never Public.
-   Ollama has no authentication, so anyone on that network can use the
    models. Never enable port forwarding or put it on the internet.
-   The worker still connects via `http://127.0.0.1:11434`.

## Implementation phases

### Phase 0 --- Discovery and compatibility

-   Inspect Windows version, PowerShell version, Git, Python/Node
    runtime if needed, Ollama version, and Claude Code version.
-   Check the current Claude Code MCP documentation and current MCP SDK
    documentation.
-   Check Ollama's current Windows installation and API documentation.
-   Confirm the intended repository path and whether Claude Code already
    has project instructions.
-   Confirm the workflow's own folder (`D:\local-llm`) and the target
    project are Git repositories; worktrees and scope checks depend on
    it. Initialising one requires developer approval.
-   Do not change the machine or install packages until the proposed
    plan is presented.

**Deliverable:** compatibility report and implementation plan.

### Phase 1 --- Local model benchmark

-   Select one current coding-capable model that supports tool use.
-   Pull the exact verified Ollama tag.
-   Run representative tasks: explain a function, fix a small bug,
    modify two related files, and write/run a unit test.
-   Measure latency, token throughput, VRAM, RAM, tool-call success, and
    correctness.
-   Choose the default model based on results, not marketing claims.

**Go/no-go bar (agree with the developer before benchmarking):**

-   Run each representative task at least 3 times per candidate model.
-   A model passes if it completes at least 80% of runs with all
    acceptance criteria met, no out-of-scope edits, and valid tool calls
    throughout, within an agreed time limit per task.
-   If no model that fits in 16 GB VRAM passes, stop and report. Options
    then are narrowing the task types delegated (e.g. tests only), a
    smaller context or different quantization, or abandoning delegation.
    Do not proceed to Phase 2 on a failing model.

**Deliverable:** model choice, exact commands, benchmark results against
the go/no-go bar, and known limitations.

### Phase 2 --- Build the local worker

-   Select a maintained coding-agent/runtime that can use Ollama, or
    implement a minimal worker using the official Ollama API.
-   Add scoped filesystem operations, command allowlisting, timeouts,
    task logging, and Git diff reporting.
-   Keep the worker local and make its permissions explicit.
-   Add unit tests for path validation, command validation,
    cancellation, and error handling.

**Deliverable:** working local worker with documented setup and safety
controls.

### Phase 3 --- MCP integration with Claude Code

-   Expose the worker through the local MCP server.
-   Configure Claude Code using its current documented MCP configuration
    method.
-   Verify that Claude can submit a task, receive a task ID/result,
    inspect the diff, and request a correction.
-   Test that unauthorized paths and commands are rejected.
-   Test that Ollama inference remains local.

**Deliverable:** Claude can delegate a bounded task and review the
returned evidence.

### Phase 4 --- End-to-end engineering test

Use a small, non-production task in a disposable Git branch:

1.  Claude inspects the project.
2.  Claude writes a task contract and acceptance criteria.
3.  Claude delegates implementation.
4.  The local worker edits only allowed files.
5.  The worker runs approved tests and returns evidence.
6.  Claude inspects the diff and test output.
7.  Claude either accepts the work or delegates a specific correction.
8.  Developer reviews and approves the final changes.

**Cost check:** for each end-to-end task, record Claude tokens spent
(task contract + review + corrections) and wall-clock time, and compare
with Claude doing the same task directly. Delegation is only worth
keeping for task types where it saves Claude usage or developer time
without lowering quality.

**Deliverable:** demonstrated end-to-end workflow, test report, and the
cost comparison.

### Phase 5 --- Documentation and hardening

Document:

-   Architecture and data flow.
-   Installation and startup commands.
-   Model tag and benchmark results.
-   MCP tool schemas.
-   Workspace permissions, command allowlist and chosen execution trust
    level.
-   Troubleshooting.
-   Known model limitations.
-   How to disable the worker and revoke its access.

**Deliverable:** maintainable setup guide and operational checklist.

## Definition of done

The system is complete only when all of the following are true:

-   [ ] Claude Code remains the sole technical lead.
-   [ ] Claude can delegate a structured task to the local worker
    through MCP.
-   [ ] The local worker uses Ollama on this Windows machine.
-   [ ] No source code is sent to an additional cloud model/provider.
-   [ ] The worker can read and modify only its approved workspace
    scope.
-   [ ] Shell commands are restricted by an explicit allowlist.
-   [ ] Every task runs in its own worktree and out-of-scope changes
    are rejected by the post-task scope check.
-   [ ] The execution trust level is chosen and documented.
-   [ ] The chosen model passed the Phase 1 go/no-go bar.
-   [ ] The Phase 4 cost comparison shows delegation is worth keeping
    for at least one task type.
-   [ ] Task results include changed files, command output, exit codes,
    and test results.
-   [ ] Claude can inspect the Git diff and request corrections.
-   [ ] Destructive and high-impact actions require developer approval.
-   [ ] A disposable end-to-end test passes.
-   [ ] Setup, operation, and troubleshooting are documented.

## Instructions to Claude Code

Act as the senior software architect and technical lead for this
project.

Do not jump straight into implementation. First inspect the environment
and current official documentation, then present a phased plan with
concrete file structure, technology choices, risks, and commands.
Clearly distinguish verified facts from assumptions.

Prefer the simplest maintainable architecture. Do not introduce
unnecessary orchestration frameworks, databases, queues, or extra
agents. A single local worker is sufficient for the first version.

Do not install packages, modify global machine settings, delete models,
change existing projects, or execute destructive commands until the
developer approves the plan.

Implement one phase at a time. At the end of each phase, report:

-   What changed.
-   Files created or modified.
-   Commands executed and their exit codes.
-   Tests and evidence.
-   Security and privacy implications.
-   Remaining risks and the next approval needed.

Keep Claude as the decision-maker. The local Ollama worker is a
constrained implementer, not an independent architect.
