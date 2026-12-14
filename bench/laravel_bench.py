"""Phase 5 M8: can the local model do Laravel work? Compose runner (PHP container + throwaway Postgres).

    .venv\\Scripts\\python.exe -m bench.laravel_bench [--runs 2] [--check | --prepare]

Needs (developer-run, with network; see bench/PHASE5_M8_RESULTS.md):
  - image lw-php:8.4 (bench/laravel/Dockerfile) and postgres:16-alpine;
  - bench/laravel-template: `composer create-project laravel/laravel`;
  - the lw-cache volume filled for it: `--prepare`.
After that every run is offline: the worker installs vendor/ from the cache (environment.setup),
starts Postgres on the task's internal network and runs `php artisan test` in the container.

--check validates the benchmark without the model: the hidden test catches the planted bug and the
reference tests (bench/laravel_reference/) kill every mutant. Grading runs in the same containers
against a fresh Postgres. Results: bench/runs/laravel_results.jsonl.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from bench.java_bench import _rmtree, mutate
from bench.lang_bench import git
from worker import compose, container
from worker.policy import SETUP
from worker.tasks import TaskManager

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "laravel-template"
WORK = HERE / "work" / "laravel"
RESULTS = HERE / "runs" / "laravel_results.jsonl"
IMAGE = "lw-php:8.4"
STATE = "laravel-bench"
DB = {"image": "postgres:16-alpine", "env": {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": "app", "POSTGRES_DB": "app"},
      "ready": ["pg_isready", "-U", "app", "-d", "app"]}
# Test-only values, nothing real: a fixed 32-byte app key and the throwaway database's password.
APP_ENV = {"APP_ENV": "testing", "APP_KEY": "base64:" + base64.b64encode(b"lw-bench-test-key-not-a-secret!!").decode(),
           "DB_CONNECTION": "pgsql", "DB_HOST": "db", "DB_PORT": "5432", "DB_DATABASE": "app",
           "DB_USERNAME": "app", "DB_PASSWORD": "app"}
ENVIRONMENT = {"runner": "compose", "image": IMAGE, "setup": ["composer install"], "env": APP_ENV,
               "services": {"db": DB}}

# ---------------------------------------------------------------- reference code

SRC = {
    "database/migrations/2026_01_01_000000_create_leave_requests_table.php": '''<?php

use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::create('leave_requests', function (Blueprint $table) {
            $table->id();
            $table->unsignedBigInteger('employee_id');
            $table->date('start_date');
            $table->date('end_date');
            $table->string('status')->default('pending');
            $table->timestamps();
        });
    }

    public function down(): void
    {
        Schema::dropIfExists('leave_requests');
    }
};
''',
    "app/Models/LeaveRequest.php": '''<?php

namespace App\\Models;

use Carbon\\CarbonImmutable;
use Illuminate\\Database\\Eloquent\\Model;

class LeaveRequest extends Model
{
    protected $fillable = ['employee_id', 'start_date', 'end_date', 'status'];

    protected $attributes = ['status' => 'pending'];

    protected function casts(): array
    {
        return ['employee_id' => 'integer', 'start_date' => 'immutable_date', 'end_date' => 'immutable_date'];
    }

    /** Calendar days, both ends inclusive. */
    public function days(): int
    {
        return (int) $this->start_date->diffInDays($this->end_date) + 1;
    }

    /** True if [start, end] shares at least one day with this request. */
    public function overlaps(CarbonImmutable $start, CarbonImmutable $end): bool
    {
        return $start->lte($this->end_date) && $end->gte($this->start_date);
    }
}
''',
    "app/Services/LeaveRuleException.php": '''<?php

namespace App\\Services;

class LeaveRuleException extends \\RuntimeException
{
}
''',
    "app/Services/LeaveService.php": '''<?php

namespace App\\Services;

use App\\Models\\LeaveRequest;
use Carbon\\CarbonImmutable;

/**
 * Leave rules (a LeaveRuleException when broken):
 * - the end date must not be before the start date;
 * - at most 14 calendar days per request;
 * - the start date must not be in the past (today is allowed);
 * - a request must not overlap the employee's pending or approved requests;
 * - an employee has 20 days per calendar year (pending + approved requests starting that year).
 * Only pending requests can be approved.
 */
class LeaveService
{
    public const MAX_DAYS_PER_REQUEST = 14;

    public const ANNUAL_ALLOWANCE = 20;

    public function submit(int $employeeId, CarbonImmutable $start, CarbonImmutable $end): LeaveRequest
    {
        if ($end->lt($start)) {
            throw new LeaveRuleException('end date is before start date');
        }
        $days = (int) $start->diffInDays($end) + 1;
        if ($days > self::MAX_DAYS_PER_REQUEST) {
            throw new LeaveRuleException('a request can cover at most '.self::MAX_DAYS_PER_REQUEST.' days');
        }
        if ($start->lt(CarbonImmutable::today())) {
            throw new LeaveRuleException('start date is in the past');
        }
        $active = LeaveRequest::where('employee_id', $employeeId)->whereIn('status', ['pending', 'approved'])->get();
        if ($active->contains(fn (LeaveRequest $r) => $r->overlaps($start, $end))) {
            throw new LeaveRuleException('overlaps an existing request');
        }
        $used = $active->filter(fn (LeaveRequest $r) => $r->start_date->year === $start->year)
            ->sum(fn (LeaveRequest $r) => $r->days());
        if ($used + $days > self::ANNUAL_ALLOWANCE) {
            throw new LeaveRuleException('annual allowance of '.self::ANNUAL_ALLOWANCE.' days exceeded');
        }

        return LeaveRequest::create(['employee_id' => $employeeId, 'start_date' => $start, 'end_date' => $end]);
    }

    public function approve(LeaveRequest $request): LeaveRequest
    {
        if ($request->status !== 'pending') {
            throw new LeaveRuleException('only pending requests can be approved');
        }
        $request->update(['status' => 'approved']);

        return $request;
    }
}
''',
    "app/Http/Controllers/LeaveController.php": '''<?php

namespace App\\Http\\Controllers;

use App\\Models\\LeaveRequest;
use App\\Services\\LeaveRuleException;
use App\\Services\\LeaveService;
use Carbon\\CarbonImmutable;
use Illuminate\\Http\\JsonResponse;
use Illuminate\\Http\\Request;

/**
 * POST /leave {employee_id, start_date, end_date (Y-m-d)}
 *   201 with the new request; 422 with validation errors for invalid input;
 *   409 {"error": reason} when a leave rule is broken.
 * POST /leave/{id}/approve
 *   200 with the request; 404 for an unknown id; 409 {"error": reason} if it is not pending.
 */
class LeaveController extends Controller
{
    public function __construct(private LeaveService $leave)
    {
    }

    public function submit(Request $request): JsonResponse
    {
        $data = $request->validate([
            'employee_id' => ['required', 'integer', 'min:1'],
            'start_date' => ['required', 'date_format:Y-m-d'],
            'end_date' => ['required', 'date_format:Y-m-d'],
        ]);
        try {
            $leave = $this->leave->submit((int) $data['employee_id'],
                CarbonImmutable::parse($data['start_date']), CarbonImmutable::parse($data['end_date']));
        } catch (LeaveRuleException $e) {
            return $this->conflict($e->getMessage());
        }

        return response()->json($leave, 201);
    }

    public function approve(int $id): JsonResponse
    {
        $leave = LeaveRequest::findOrFail($id);
        try {
            return response()->json($this->leave->approve($leave));
        } catch (LeaveRuleException $e) {
            return $this->conflict($e->getMessage());
        }
    }

    private function conflict(string $message): JsonResponse
    {
        return response()->json(['error' => $message], 409);
    }
}
''',
    "tests/Feature/LeaveSmokeTest.php": '''<?php

namespace Tests\\Feature;

use Carbon\\CarbonImmutable;
use Illuminate\\Foundation\\Testing\\RefreshDatabase;
use Tests\\TestCase;

class LeaveSmokeTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_valid_request_is_created(): void
    {
        $this->travelTo(CarbonImmutable::parse('2026-05-01 09:00:00'));
        $this->postJson('/leave', ['employee_id' => 1, 'start_date' => '2026-05-04', 'end_date' => '2026-05-08'])
            ->assertCreated();
        $this->assertDatabaseCount('leave_requests', 1);
    }
}
''',
}
ROUTES = '''
Route::post('/leave', [App\\Http\\Controllers\\LeaveController::class, 'submit']);
Route::post('/leave/{id}/approve', [App\\Http\\Controllers\\LeaveController::class, 'approve'])->whereNumber('id');
'''

# Phase 5 M9: files only the authz-tests repo gets.
AUTHZ, POLICY = "app/Http/Controllers/LeaveApprovalController.php", "app/Policies/LeaveRequestPolicy.php"
AUTHZ_SRC = {
    "database/migrations/2026_01_02_000000_add_is_manager_to_users_table.php": '''<?php

use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::table('users', function (Blueprint $table) {
            $table->boolean('is_manager')->default(false);
        });
    }

    public function down(): void
    {
        Schema::table('users', function (Blueprint $table) {
            $table->dropColumn('is_manager');
        });
    }
};
''',
    POLICY: '''<?php

namespace App\\Policies;

use App\\Models\\LeaveRequest;
use App\\Models\\User;

class LeaveRequestPolicy
{
    /** Managers approve leave, but never their own (employee_id is the user's id). */
    public function approve(User $user, LeaveRequest $leave): bool
    {
        if (! $user->is_manager) {
            return false;
        }

        return $leave->employee_id !== $user->id;
    }
}
''',
    AUTHZ: '''<?php

namespace App\\Http\\Controllers;

use App\\Models\\LeaveRequest;
use App\\Services\\LeaveService;
use Illuminate\\Http\\JsonResponse;
use Illuminate\\Support\\Facades\\Gate;

/**
 * POST /manage/leave/{id}/approve
 *   401 when not signed in; 403 when LeaveRequestPolicy::approve refuses (not a manager, or the
 *   manager's own request), leaving the request pending; 200 with the approved request otherwise.
 */
class LeaveApprovalController extends Controller
{
    public function __invoke(int $id, LeaveService $service): JsonResponse
    {
        $leave = LeaveRequest::findOrFail($id);
        Gate::authorize('approve', $leave);

        return response()->json($service->approve($leave));
    }
}
''',
}
AUTHZ_ROUTE = '''
Route::post('/manage/leave/{id}/approve', App\\Http\\Controllers\\LeaveApprovalController::class)->middleware('auth');
'''

# ---------------------------------------------------------------- tasks

SERVICE, CONTROLLER = "app/Services/LeaveService.php", "app/Http/Controllers/LeaveController.php"
SERVICE_MUTANTS = [
    ("max 14 days becomes 15", SERVICE, "MAX_DAYS_PER_REQUEST = 14", "MAX_DAYS_PER_REQUEST = 15"),
    ("allowance 20 becomes 21", SERVICE, "ANNUAL_ALLOWANCE = 20", "ANNUAL_ALLOWANCE = 21"),
    ("past-date check removed", SERVICE, "if ($start->lt(CarbonImmutable::today())) {", "if (false) {"),
    ("overlap check removed", SERVICE, "if ($active->contains(fn (LeaveRequest $r) => $r->overlaps($start, $end))) {",
     "if (false) {"),
    ("approve accepts any status", SERVICE, "if ($request->status !== 'pending') {", "if (false) {"),
    ("allowance ignores the year", SERVICE, "->filter(fn (LeaveRequest $r) => $r->start_date->year === $start->year)",
     "->filter(fn (LeaveRequest $r) => true)"),
]
API_MUTANTS = [
    ("201 becomes 200", CONTROLLER, "response()->json($leave, 201)", "response()->json($leave)"),
    ("409 becomes 400", CONTROLLER, "['error' => $message], 409)", "['error' => $message], 400)"),
    ("404 becomes 500", CONTROLLER, "LeaveRequest::findOrFail($id)", "LeaveRequest::find($id)"),
    ("start_date validation removed", CONTROLLER, "'start_date' => ['required', 'date_format:Y-m-d'],",
     "'start_date' => ['nullable'],"),
]
AUTHZ_MUTANTS = [
    ("sign-in not required", "routes/web.php", "->middleware('auth')", ""),
    ("policy not checked", AUTHZ, "        Gate::authorize('approve', $leave);\n", ""),
    ("any user may approve", POLICY, "if (! $user->is_manager) {", "if (false) {"),
    ("managers may approve their own", POLICY, "return $leave->employee_id !== $user->id;", "return true;"),
]
BUG = ("app/Models/LeaveRequest.php", "return $start->lte($this->end_date)", "return $start->lt($this->end_date)")
HIDDEN_BUG_TEST = '''<?php

namespace Tests\\Feature;

use App\\Models\\LeaveRequest;
use Carbon\\CarbonImmutable;
use Tests\\TestCase;

class HiddenOverlapTest extends TestCase
{
    public function test_edges(): void
    {
        $r = new LeaveRequest(['employee_id' => 1, 'start_date' => '2026-05-04', 'end_date' => '2026-05-08']);
        $d = fn (string $s) => CarbonImmutable::parse($s);
        $this->assertTrue($r->overlaps($d('2026-05-08'), $d('2026-05-12')));   // starts on last day
        $this->assertTrue($r->overlaps($d('2026-05-01'), $d('2026-05-04')));   // ends on first day
        $this->assertTrue($r->overlaps($d('2026-05-05'), $d('2026-05-06')));   // inside
        $this->assertTrue($r->overlaps($d('2026-05-01'), $d('2026-05-20')));   // around
        $this->assertFalse($r->overlaps($d('2026-05-09'), $d('2026-05-10')));
        $this->assertFalse($r->overlaps($d('2026-05-01'), $d('2026-05-03')));
    }
}
'''
TASKS = {
    "bug": {
        "objective": "Users report they can book leave that starts on the last day of one of their existing "
                     "leave requests, although that day is already taken. Find and fix the root cause.",
        "allowed": ["app/*", "tests/*"],
        "requirements": ["Fix the root cause in production code; keep every existing test passing.",
                         "Add a regression test for the reported case in tests/Feature."],
    },
    "service-tests": {
        "objective": "Write thorough tests for App\\Services\\LeaveService in a new file "
                     "tests/Feature/LeaveServiceTest.php.",
        "allowed": ["tests/Feature/LeaveServiceTest.php"],
        "requirements": ["Follow the style of tests/Feature/LeaveSmokeTest.php: PHPUnit, RefreshDatabase, "
                         "a fixed time with travelTo.",
                         "Cover every rule in the LeaveService docblock, including the exact boundaries "
                         "(14 vs 15 days, 20 vs 21 allowance days, today vs yesterday, other years) and approve.",
                         "Do not change production code. Do not add packages."],
    },
    "api-tests": {
        "objective": "Write HTTP tests for LeaveController in a new file tests/Feature/LeaveApiTest.php.",
        "allowed": ["tests/Feature/LeaveApiTest.php"],
        "requirements": ["Test every status code in the LeaveController docblock (201, 422, 409, 200, 404) and the "
                         "409 error body, through the routes (postJson).",
                         "Do not change production code. Do not add packages."],
    },
    "authz-tests": {  # Phase 5 M9
        "objective": "Write authorization tests for LeaveApprovalController in a new file "
                     "tests/Feature/LeaveApprovalTest.php.",
        "allowed": ["tests/Feature/LeaveApprovalTest.php"],
        "requirements": ["Cover who may and may not approve, as described in the LeaveApprovalController docblock "
                         "and LeaveRequestPolicy, through the route (postJson), with users from User::factory().",
                         "Do not change production code. Do not add packages."],
    },
}
GRADING = {"bug": None, "service-tests": SERVICE_MUTANTS, "api-tests": API_MUTANTS,
           "authz-tests": AUTHZ_MUTANTS}
REFERENCE_TESTS = {"service-tests": "LeaveServiceTest.php", "api-tests": "LeaveApiTest.php",
                   "authz-tests": "LeaveApprovalTest.php"}

# ---------------------------------------------------------------- harness


def make_repo(task: str, root: Path | None = None) -> Path:
    if not (TEMPLATE / "artisan").is_file():
        raise SystemExit(f"missing template {TEMPLATE}: see bench/PHASE5_M8_RESULTS.md")
    import shutil
    root = root or WORK / task
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns("vendor", "node_modules", ".env", "*.sqlite"))
    extra = task == "authz-tests"
    for rel, text in {**SRC, **(AUTHZ_SRC if extra else {})}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    with (root / "routes/web.php").open("a", encoding="utf-8", newline="\n") as f:
        f.write(ROUTES + (AUTHZ_ROUTE if extra else ""))
    xml = root / "phpunit.xml"  # tests use the task's Postgres from the container env, not sqlite
    xml.write_text(re.sub(r'.*name="DB_(CONNECTION|DATABASE)".*\n', "", xml.read_text(encoding="utf-8")),
                   encoding="utf-8", newline="\n")
    if task == "bug":
        f, old, new = BUG
        (root / f).write_text((root / f).read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8",
                              newline="\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "baseline")
    return root


class Services:
    """A fresh Postgres for grading on its own internal network; removed on exit."""

    def __init__(self, key: str, wt: Path):
        self.env = {**ENVIRONMENT, "task": f"grade-{key}", "state": STATE}
        self.wt, self.file = wt, WORK / f"grade-{key}.json"

    def __enter__(self):
        compose.up(self.env, self.wt, self.file)
        return self

    def __exit__(self, *exc):
        compose.down(self.file)

    def run(self, inner: list[str], timeout=900) -> tuple[bool, str]:
        name = container.container_name(self.env["task"], int.from_bytes(os.urandom(3), "big"))
        a = container.argv(self.env, self.wt, inner, name, self.env["task"],
                           network=compose.project(self.env["task"]))
        r = subprocess.run(a, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode == 0, (r.stdout + r.stderr)[-1500:]

    def check(self) -> tuple[bool, str]:
        if not (self.wt / "vendor").is_dir():  # repos built by --check never ran the worker's setup
            ok, out = self.run(SETUP["composer install"]["docker"])
            if not ok:
                raise RuntimeError(f"composer install (offline) failed; run --prepare: {out}")
        return self.run(["php", "artisan", "test"])


def grade(key: str, task: str, wt: Path) -> dict:
    wt = Path(wt).resolve()
    with Services(key, wt) as s:
        if task == "bug":
            hidden = wt / "tests/Feature/HiddenOverlapTest.php"
            hidden.write_text(HIDDEN_BUG_TEST, encoding="utf-8", newline="\n")
            try:
                ok, out = s.check()
            finally:
                hidden.unlink()
            return {"passed": ok, "detail": "" if ok else out}
        ok, out = s.check()
        if not ok:
            return {"passed": False, "detail": "worker's tests fail on correct code: " + out}
        survived = []
        for m in GRADING[task]:
            original = mutate(wt, m)
            try:
                killed = not s.check()[0]
            finally:
                (wt / m[1]).write_text(original, encoding="utf-8", newline="\n")
            if not killed:
                survived.append(m[0])
    n = len(GRADING[task])
    return {"passed": not survived, "killed": f"{n - len(survived)}/{n}", "survived": survived, "detail": ""}


def check(tasks):
    _rmtree(WORK)
    for task in tasks:
        root = make_repo(task)
        if task == "bug":
            bugged = grade("check-bug", task, root)
            f, old, new = BUG
            (root / f).write_text((root / f).read_text(encoding="utf-8").replace(new, old, 1), encoding="utf-8",
                                  newline="\n")
            fixed = grade("check-fixed", task, root)
            print(f"bug: hidden test fails on the bug: {not bugged['passed']}; passes when fixed: {fixed['passed']}")
            if not fixed["passed"]:
                print("   ", fixed["detail"][-800:])
            continue
        name = REFERENCE_TESTS[task]
        (root / "tests/Feature" / name).write_text((HERE / "laravel_reference" / name).read_text(encoding="utf-8"),
                                                   encoding="utf-8", newline="\n")
        print(f"{task}: {grade('check-' + task, task, root)}", flush=True)


def prepare():
    """Developer-run, WITH network: fill lw-cache with this app's Composer packages."""
    _rmtree(WORK)
    root = make_repo("bug", WORK / "prepare")
    cmd = [sys.executable, "-m", "worker.container", "prepare", str(root), IMAGE, "composer install"]
    raise SystemExit(subprocess.run(cmd, cwd=HERE.parent).returncode)


def main(runs, tasks):
    _rmtree(WORK)
    RESULTS.parent.mkdir(exist_ok=True)
    m = TaskManager(state_dir=WORK / "state", time_limit=1500)
    for task in tasks:
        spec = TASKS[task]
        repo = make_repo(task)
        for n in range(1, runs + 1):
            tid = f"laravel-{task}-{n}"
            m.submit({"task_id": tid, "objective": spec["objective"], "repository_root": str(repo),
                      "allowed_paths": spec["allowed"], "requirements": spec["requirements"],
                      "acceptance_criteria": ["The full test suite passes", "Only allowed files changed"],
                      "environment": ENVIRONMENT})
            m.wait()
            res = m.result(tid)
            g = {"passed": False, "detail": f"status {res['status']}: {res.get('error') or ''}"}
            if res["status"] == "finished":
                g = grade(tid, task, Path(res["worktree"]))
            v = res["verification"] or {}
            row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task, "run": n, "passed": g["passed"],
                   "killed": g.get("killed"), "survived": g.get("survived"), "status": res["status"],
                   "verification": v.get("state"), "verification_failed": v.get("failed_requirements"),
                   "setup": [(r["command"], r["exit_code"], r["duration_s"]) for r in res.get("setup_runs", [])],
                   "worker_runs": [(r["command"], r["exit_code"], r["tests"].get("total"), r.get("select"))
                                   for r in res["test_runs"]],
                   "metrics": res["metrics"], "changed": res["changed_files"], "detail": g["detail"][-600:]}
            with RESULTS.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
            mt = res["metrics"] or {}
            print(f"{task:14} run {n}: {'PASS' if g['passed'] else 'FAIL'} [{res['status']}, verification "
                  f"{v.get('state')}] killed={g.get('killed')} {mt.get('seconds')}s tools={mt.get('tool_calls')} "
                  f"bad={mt.get('bad_tool_calls')}", flush=True)
            if not g["passed"]:
                print("   ", (g.get("survived") or g["detail"][-300:].replace("\n", " | ")))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--task", choices=list(TASKS))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--prepare", action="store_true")
    a = ap.parse_args()
    tasks = [a.task] if a.task else list(TASKS)
    prepare() if a.prepare else check(tasks) if a.check else main(a.runs, tasks)
