# Phase 4: End-to-End Engineering Test

Date: 2026-12-14. Worker: `qwen3.6:35b-a3b-coding` via the `local-worker` MCP
server (stdio). Target: disposable project `e2e/notes` (notes CLI, own Git repo,
baseline commit `ceac889`).

**How Claude drove it:** `local-worker` is registered but still **pending your
approval** in Claude Code, so Claude acted as lead through `e2e/lead.py`, an
MCP client that launches the same stdio server with the same tools. Claude
calling the tools natively is the one step left to verify after you approve.

## The 8 steps

| # | Step | Result |
|---|---|---|
| 1 | Claude inspects the project | Conventions noted: argparse CLI, `main(argv, out)` test pattern, JSON store |
| 2 | Claude writes contract + acceptance criteria | `e2e/contracts/E2E-001.json`: tag filtering (`notes list --tag`), 4 allowed paths, 6 requirements |
| 3 | Claude delegates | `submit_task` → branch `worker/E2E-001`, own worktree |
| 4 | Worker edits only allowed files | 4 files, 0 scope violations, 0 policy rejections |
| 5 | Worker runs approved tests, returns evidence | 46.7 s, 16 tool calls, 0 bad, pytest exit 0 (9 passed) |
| 6 | Claude inspects diff and output | Correct, but 3 issues: requirement 4 (plain `list` on empty store) **untested**, `--tag` had no help text, ambiguous variable `l` |
| 7 | Claude delegates a correction | `E2E-002` with `continue_task=E2E-001` → 14.4 s, 0 bad calls, exactly the 3 fixes, nothing else |
| 8 | Developer reviews and approves | **Pending.** Branch `worker/E2E-001`, uncommitted, in `.worker/tasks/E2E-001/worktree` |

## Independent verification by Claude

The worker reported "All 5 tests pass", but it had only run `tests/test_cli.py`.
Claude didn't rely on that claim:

- Full suite in the worktree: **10 passed**.
- Claude's hidden acceptance checks (`e2e/lead_checks_e2e001.py`, never shown to
  the worker): **5 passed**. They cover the no-match message on an empty store,
  the tag echoed as typed, JSON format and tag case unchanged, multi-tag notes,
  and `--help` in a real process.
- Developer checkout: `main` clean at `ceac889`.

## Defect found and fixed in the system

Corrections couldn't build on the worker's previous changes, because each task
got a fresh worktree from HEAD. Added `continue_task` to `submit_task`: the
correction reuses the earlier task's worktree, `allowed_paths` are unioned with
the earlier task's, and the diff stays cumulative. 2 new tests; suite is now 36
passed.

## Cost check (spec requirement)

| | Delegated (this run) | Claude directly (estimate) |
|---|---|---|
| Claude output tokens | ~2.5k (2 contracts + hidden checks + review notes) | ~2k (≈70 lines code + tests) |
| Claude input tokens | ~8k (2 diffs + reports) | ~4k (read 4 files) |
| Wall clock | ~61 s worker + review | ~1–2 min |
| Quality | Correct after 1 correction; review caught a missing test | Probably correct first time |

Claude-side token counts are estimates; the harness doesn't expose exact
per-step usage.

**Finding:** on a task this small, delegation **does not save Claude usage**.
Writing the contract and reviewing cost about the same as writing the code. It
pays off when implementation output is large compared with the contract and
review: multi-file features, bulk test writing, mechanical refactors and
repetitive edits. Delegate those; let Claude do small edits directly.

## Extended run: 3 more realistic tasks (developer request)

Each task started from the clean baseline on its own branch. Claude wrote the
hidden checks **before** seeing any worker output.

| Task | Type | Worker time | Tool calls (bad) | Claude's independent verification | Corrections |
|---|---|---|---|---|---|
| E2E-003 | Multi-file feature: `edit` + `search` (store, CLI, tests) | 51.3 s | 15 (0) | Full suite 28 passed; hidden checks 6/6 (partial updates, failed update leaves note unchanged, search order/case, exact CLI output and exit codes, format unchanged) | None |
| E2E-004 | Bulk tests: 32 edge-case tests, no source changes | 60.8 s | 16 (0) | Full suite 37 passed; **mutation check 8/8 killed** (id reuse, empty title, delete not persisted, ordering, tag aliasing, tag separator, blank line before body, exit code) | None |
| E2E-005 | Refactor `main()` into handlers + dispatch dict | 14.5 s | 6 (0) | Behaviour identical on 17 scripted commands (incl. errors and `--help`); structure checked via AST; full suite 5 passed | None |

All tasks: 0 scope violations, 0 policy rejections, developer checkout untouched.

**Pattern found:** the worker sometimes runs only the test file it touched and
reports that as success (E2E-001: "5 pass" of 10; E2E-005: "2/2" of 5). The
claims were true but incomplete. Fix: the worker prompt now requires the last run
before `finish` to be the full suite, quoted in the summary. Claude still
verifies independently.

### Cost check, extended

| Task | Claude writes if delegated | Claude writes if doing it directly (estimate) | Verdict |
|---|---|---|---|
| E2E-003 feature | ~0.6k contract + ~1.2k hidden checks | ~2.5k (≈150 lines code + tests) | Modest saving |
| E2E-004 bulk tests | ~0.5k contract + ~1k mutation script (reusable) | ~5k (≈400 lines of tests) | **Clear saving** |
| E2E-005 refactor | ~0.5k contract + ~1k behaviour script | ~1k (≈60 lines) | No saving |

Claude-side numbers are estimates. The hidden checks are deliberate extra rigor
for this evaluation; routine use can rely on mutation/behaviour scripts, which
are cheaper than reading every line.

**Updated guidance:** delegate test-writing and multi-file features. Do small
refactors and small edits directly. Always verify independently. The worker's
summaries have been true but sometimes incomplete.

## Native Claude Code test (after developer approval)

`local-worker` approved by the developer; `claude mcp get local-worker` shows
**Connected**. A fresh headless Claude Code run in `D:\local-llm` (allowed only
the 5 worker tools + Read/Grep/Glob) delegated **NATIVE-001** ("add a `count`
command with a test"): it called `submit_task`, polled `get_task_status`, then
`get_task_result` and `get_workspace_diff`, reviewed the diff and accepted it.
Worker: `finished` in ~35 s, 2 files, 0 scope violations, tests exit 0. The lead
session said plainly that it couldn't rerun the tests itself (no shell
permitted). Independent rerun: full suite 6 passed; `count` prints `0/1/2 notes`
with exit 0; developer checkout clean.

## Status

- E2E-001..005 worktrees and branches were removed in cleanup (developer
  request); diffs are kept in `e2e/runs/`. NATIVE-001 is still on
  `worker/NATIVE-001` for review.
- Open decision: how real projects' tests run (the worker uses its own venv's
  Python).
