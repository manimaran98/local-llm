# Phase 5 M8: Laravel benchmark (compose runner)

`bench/laravel_bench.py` runs Laravel tasks through the real TaskManager with
`{"runner": "compose"}`:
- a PHP container (`lw-php:8.4`) on the task worktree;
- `vendor/` installed **offline** from the `lw-cache` volume (`environment.setup:
  ["composer install"]`);
- a throwaway `postgres:16-alpine` on the task's internal network.

Grading uses the same containers and a fresh database, with checks the worker
never sees.

| Task | What the model does | Graded by |
|---|---|---|
| `bug` | fix an off-by-one in `LeaveRequest::overlaps` | hidden test |
| `service-tests` | write `tests/Feature/LeaveServiceTest.php` | 6 planted mutants in `LeaveService` |
| `api-tests` | write `tests/Feature/LeaveApiTest.php` | 4 planted mutants in `LeaveController` |

## Setup (developer-run, with network, once)

```powershell
cd D:\local-llm
docker pull postgres:16-alpine                      # already present here
docker build -t lw-php:8.4 bench/laravel            # pulls php:8.4-cli-alpine and composer:2
docker run --rm -e COMPOSER_ALLOW_SUPERUSER=1 -v D:\local-llm\bench\laravel-template:/app -w /app `
  lw-php:8.4 composer create-project laravel/laravel . --prefer-dist --no-interaction
.venv\Scripts\python.exe -m bench.laravel_bench --prepare   # fills lw-cache (composer install online)
```

`bench/laravel-template/` is gitignored. After setup, everything runs offline:

```powershell
.venv\Scripts\python.exe -m bench.laravel_bench --check     # benchmark self-test, no model
.venv\Scripts\python.exe -m bench.laravel_bench --runs 2
```

## Results

Run 2026-12-14, `qwen3.6:35b-a3b-coding`, Laravel 13.17, PHP 8.4.28, PHPUnit 12.

`--check`: the hidden test fails on the planted bug and passes when fixed; the
reference tests kill 6/6 and 4/4 mutants.

**5/6 passed.** Every passing run was also `verified` by the worker's engine.

| Task | Run 1 | Run 2 |
|---|---|---|
| `bug` | PASS, 101 s | PASS, 70 s |
| `service-tests` | PASS, 6/6, 199 s | **FAIL** `no_tool_calls`, 285 s |
| `api-tests` | PASS, 4/4, 75 s | PASS, 4/4, 57 s |

Times are the model loop only. Offline `composer install` adds to each task
(74 s in the last run), plus verification.

The failure: the model's last test runs were green (33 passed), but it kept
answering in text instead of calling `finish`, so the task ended with
`no_tool_calls` and verification did not run. Graded by hand afterwards, its
leftover tests kill 6/6. It still counts as a failure. The limit counted
text-only turns over the whole task; since this run it counts consecutive ones
(`agent.py`). The benchmark has not been re-run with that change.

No containers or networks were left after the run. Two runs per task on one
small sample app: an indication, not a success rate for real projects.
