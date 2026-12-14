# Phase 5 report

Acceptance results for Phase 5, recorded 2026-12-15. "Executed" means it ran on
this machine; the evidence column says where. Anything that did not run is listed
as **not executed**, even where the code for it exists.

- Model: `qwen3.6:35b-a3b-coding` through Ollama, 32K context.
- Automated suite: **199 passed, 0 skipped** (`pytest worker bench/test_graders.py`),
  including the live container tests (local rust and postgres images) and
  the live Maven and Gradle builds.

## What was built

| Milestone | Result |
|---|---|
| M0 | Defect fixes: secrets hidden from search, clean env, process-tree kill |
| M1 | Structured test evidence (JUnit, summary lines) |
| M2 | Verification engine: the worker re-runs the required checks itself |
| M3 | Java capability gate |
| M4 | One runner across processes, cancel anywhere, safe recovery |
| M5 | Docker runner |
| M6 | Compose runner (throwaway services) |
| M7 | Project detection, `select`/`module`, framework hints, `uncovered` |
| M8 | Offline setup steps, Laravel |
| M9 | `worker.mutate`, missing acceptance checks, this report |

## Model benchmarks

Graded by checks the model never sees: a hidden test, or planted mutants its new
tests must catch.

| Benchmark | Passed | Failures |
|---|---|---|
| Spring Boot, Maven + Gradle, M3 (no hints) | 10/12 | 1 stopped without `finish`, 1 step limit |
| Same Maven tasks with the M7 hints, one run each | 3/3 | |
| Spring Data JPA tests (M9) | 4/4 | |
| Laravel bug fix, service tests, API tests (M8) | 5/6 | 1 stopped without `finish` |
| Laravel authorization tests (M9) | 1/2 | 1 missed a mutant although `verified` |

Total 23/27, over code versions that changed between runs. One or two runs per
task on small sample apps: an indication, not a success rate for real projects.

**`verified` does not mean the tests are good.** In the failed authorization run
the suite passed, the engine said `verified` and the model reported nothing
uncovered. Its test "non-manager cannot approve" had the employee approve their
*own* leave, which another rule refuses anyway, so removing the manager check went
unnoticed. Review the diff, and run `worker.mutate` on rules that matter.

## Acceptance: Java Spring Boot

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Maven detection | executed, passed | `test_detect.py`, real template |
| 2 | Gradle detection | executed, passed | `test_detect.py` (Groovy, KTS), real template |
| 3 | Java and Spring Boot versions | executed, passed | `test_detect.py`; 21 / 4.2.0 on the templates |
| 4 | JUnit 5 unit tests | executed, 4/5 runs | `unit-tests`: 6/6 mutants in each pass |
| 5 | Mockito service tests | executed, 4/5 runs | same task |
| 6 | MockMvc controller tests | executed, 4/5 runs | `controller-tests`: 4/4 mutants in each pass |
| 7 | Spring Data JPA tests | executed, 4/4 runs | `repository-tests`: 2/2 mutants, H2 |
| 8 | PostgreSQL integration tests | **not executed** | needs a JDK image and the PostgreSQL driver |
| 9 | Docker-based execution | **not executed for Java** | needs `eclipse-temurin:21-jdk`; the same runner was run live with Rust and PHP |
| 10 | Multi-module support | executed, passed | `test_modules_live.py`: real builds, whole and per module; not tried with the model |
| 11 | Planted bugs detected | executed, passed | `bug` 5/5; mutants above; `worker.mutate` 6/6 on a Maven task |
| 12 | False completion rejected | executed, passed | `test_lying_worker_is_not_verified` (Python fixture, same engine) |

## Acceptance: Laravel

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Detection | executed, passed | `test_detect.py` |
| 2 | Pest test generation | **not executed** | the Laravel 13 skeleton uses PHPUnit; Pest is not in the offline cache |
| 3 | PHPUnit execution | executed, passed | every Laravel run |
| 4 | Docker-based execution | executed, passed | every Laravel run, compose runner, offline |
| 5 | Database isolation | executed, passed | a throwaway Postgres per task on an internal network |
| 6 | Business-rule tests | executed, 1/2 runs | `service-tests`: 6/6 mutants in the pass |
| 7 | Permission and authorization tests | executed, 1/2 runs | `authz-tests`: 4/4 and 3/4 mutants |
| 8 | Boundary values | executed, 1/2 runs | the 14/15-day, 20/21-day and today/yesterday mutants in `service-tests` |
| 9 | Regression tests | executed, 2/2 runs | `bug`, full suite re-run by the engine |
| 10 | Mutation testing | executed, passed | `worker.mutate` 6/6 on a finished Laravel task, same result as the benchmark's grader |

## Acceptance: security

| Item | Status | Evidence |
|---|---|---|
| Prohibited files | executed, passed | `test_restricted_rejected`, `test_nested_secrets_restricted`, `test_search_and_list_never_expose_restricted_files` |
| Path traversal | executed, passed | `test_traversal_and_absolute_rejected` |
| Symlink escapes | executed, passed | Windows junctions: `test_junction_escape_rejected`; file symlinks not tried |
| Main working tree untouched | executed, passed | `test_happy_path_runs_in_worktree_and_reports_evidence`, `test_mutate.py` |
| Restricted commands | executed, passed | `test_command_allowlist`, `test_setup_steps_are_not_model_commands` |
| Docker privileges | executed, passed | flags asserted; live: no network, read-only root, uid 1000 |
| Secrets not exposed | executed, passed | `test_check_env_drops_secrets_keeps_toolchain`, `test_pytest_runs_without_host_secrets_or_bytecode` |
| Resource limits | executed, passed for memory | live out-of-memory kill; CPU and process limits only asserted as flags; no disk limit |
| Safe cancellation | executed, passed | `test_reliability.py` |

M9 found that the memory limit allowed as much swap again, so a 4 GB container
could use 8 GB. Fixed for checks and services.

On the host runner, project code runs with the developer's own permissions. Use
the docker or compose runner for code you would not run yourself.

## Acceptance: reliability

| Item | Status | Evidence |
|---|---|---|
| Cancellation | executed, passed | mid-reply, mid-check and mid-verification tests |
| Worker restart | executed, passed | `test_recovery_records_what_the_interrupted_task_left` |
| Interrupted Docker execution | executed, passed | `test_live_restart_removes_what_a_killed_worker_left` (real containers; the kill itself is simulated) |
| Duplicate task prevention | executed, passed | `test_one_task_at_a_time`, `test_one_runner_across_managers_and_no_false_recovery` |
| Worktree cleanup | executed, passed | `test_cleanup_is_idempotent`, `test_node_modules_linked_isolated_and_cleanup_keeps_real_folder` |
| Partial task recovery | executed, passed | leftovers recorded, never resumed automatically; `test_correction_continues_in_same_worktree` |
| State transitions | executed, passed | `test_tasks.py`, `test_verify.py` |

## Open

- Not executed: Java in Docker, Java with PostgreSQL, Pest. All need downloads.
- The fix that stops a task only after four text-only replies *in a row* (M8) has a
  unit test, but the benchmark task that failed on it was not re-run.
- Everything here is sample code. No real project has been tried yet.
