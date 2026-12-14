"""Phase 5 M3: can the local model do Spring Boot work? Host mode, Maven and Gradle.

    .venv\\Scripts\\python.exe -m bench.java_bench [--runs 2] [--only maven|gradle] [--check]

Needs bench/java-templates/{maven,gradle}: Spring Initializr projects (web, data-jpa, h2,
validation; package com.example.leave) with their dependencies already downloaded; see
bench/PHASE5_M3_RESULTS.md for the commands. --check builds both repos and runs the grading
suite on the reference code without the model (every mutant must be killed), to validate
the benchmark itself.

Each task runs through the real TaskManager (verification engine on) and is graded with
checks the worker never sees: hidden tests for the bugfix; planted mutants for the two
test-writing tasks (the worker's tests must pass on correct code and fail on each mutant).
Results: bench/runs/java_results.jsonl.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

from bench.lang_bench import git
from worker.policy import check_env
from worker.tasks import TaskManager

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "java-templates"
WORK = HERE / "work" / "java"
RESULTS = HERE / "runs" / "java_results.jsonl"
PKG = "src/main/java/com/example/leave"
TPKG = "src/test/java/com/example/leave"

BUILDS = {
    "maven": {"check": ["mvnw.cmd", "-q", "-B", "test"]},
    "gradle": {"check": ["gradlew.bat", "test", "-q", "--console=plain"]},
}

# ---------------------------------------------------------------- reference code

SRC = {
    f"{PKG}/LeaveRequest.java": '''package com.example.leave;

import jakarta.persistence.Entity;
import jakarta.persistence.EnumType;
import jakarta.persistence.Enumerated;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.Id;
import java.time.LocalDate;
import java.time.temporal.ChronoUnit;

@Entity
public class LeaveRequest {

    public enum Status { PENDING, APPROVED, REJECTED }

    @Id
    @GeneratedValue
    private Long id;
    private long employeeId;
    private LocalDate startDate;
    private LocalDate endDate;
    @Enumerated(EnumType.STRING)
    private Status status = Status.PENDING;

    protected LeaveRequest() {
    }

    public LeaveRequest(long employeeId, LocalDate startDate, LocalDate endDate) {
        this.employeeId = employeeId;
        this.startDate = startDate;
        this.endDate = endDate;
    }

    /** Calendar days, both ends inclusive. */
    public int days() {
        return (int) ChronoUnit.DAYS.between(startDate, endDate) + 1;
    }

    /** True if [start, end] shares at least one day with this request (both ends inclusive). */
    public boolean overlaps(LocalDate start, LocalDate end) {
        return !start.isAfter(endDate) && !end.isBefore(startDate);
    }

    public Long getId() { return id; }
    public long getEmployeeId() { return employeeId; }
    public LocalDate getStartDate() { return startDate; }
    public LocalDate getEndDate() { return endDate; }
    public Status getStatus() { return status; }
    public void setStatus(Status status) { this.status = status; }
}
''',
    f"{PKG}/LeaveRequestRepository.java": '''package com.example.leave;

import java.util.Collection;
import java.util.List;
import org.springframework.data.jpa.repository.JpaRepository;

public interface LeaveRequestRepository extends JpaRepository<LeaveRequest, Long> {

    List<LeaveRequest> findByEmployeeIdAndStatusIn(long employeeId, Collection<LeaveRequest.Status> statuses);
}
''',
    f"{PKG}/LeaveRuleException.java": '''package com.example.leave;

/** A leave request breaks a business rule. The API answers 422. */
public class LeaveRuleException extends RuntimeException {

    public LeaveRuleException(String message) {
        super(message);
    }
}
''',
    f"{PKG}/ClockConfig.java": '''package com.example.leave;

import java.time.Clock;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

@Configuration
public class ClockConfig {

    @Bean
    public Clock clock() {
        return Clock.systemDefaultZone();
    }
}
''',
    f"{PKG}/LeaveService.java": '''package com.example.leave;

import com.example.leave.LeaveRequest.Status;
import java.time.Clock;
import java.time.LocalDate;
import java.util.List;
import java.util.NoSuchElementException;
import org.springframework.stereotype.Service;

@Service
public class LeaveService {

    static final int MAX_DAYS_PER_REQUEST = 14;
    static final int ANNUAL_ALLOWANCE = 20;
    private static final List<Status> ACTIVE = List.of(Status.PENDING, Status.APPROVED);

    private final LeaveRequestRepository repository;
    private final Clock clock;

    public LeaveService(LeaveRequestRepository repository, Clock clock) {
        this.repository = repository;
        this.clock = clock;
    }

    /**
     * Rules: the end is not before the start; at most 14 days per request; it does not start
     * in the past (today is allowed); it does not overlap the employee's pending or approved
     * requests; pending + approved days starting in the same calendar year stay within 20.
     */
    public LeaveRequest submit(long employeeId, LocalDate start, LocalDate end) {
        if (end.isBefore(start)) {
            throw new LeaveRuleException("end date is before start date");
        }
        LeaveRequest request = new LeaveRequest(employeeId, start, end);
        if (request.days() > MAX_DAYS_PER_REQUEST) {
            throw new LeaveRuleException("at most " + MAX_DAYS_PER_REQUEST + " days per request");
        }
        if (start.isBefore(LocalDate.now(clock))) {
            throw new LeaveRuleException("leave cannot start in the past");
        }
        List<LeaveRequest> active = repository.findByEmployeeIdAndStatusIn(employeeId, ACTIVE);
        if (active.stream().anyMatch(r -> r.overlaps(start, end))) {
            throw new LeaveRuleException("overlaps an existing request");
        }
        int used = active.stream()
                .filter(r -> r.getStartDate().getYear() == start.getYear())
                .mapToInt(LeaveRequest::days)
                .sum();
        if (used + request.days() > ANNUAL_ALLOWANCE) {
            throw new LeaveRuleException("annual allowance of " + ANNUAL_ALLOWANCE + " days exceeded");
        }
        return repository.save(request);
    }

    /** Only pending requests can be approved. Unknown id: NoSuchElementException. */
    public LeaveRequest approve(long id) {
        LeaveRequest request = repository.findById(id).orElseThrow(NoSuchElementException::new);
        if (request.getStatus() != Status.PENDING) {
            throw new LeaveRuleException("only pending requests can be approved");
        }
        request.setStatus(Status.APPROVED);
        return repository.save(request);
    }
}
''',
    f"{PKG}/LeaveController.java": '''package com.example.leave;

import jakarta.validation.Valid;
import jakarta.validation.constraints.NotNull;
import java.time.LocalDate;
import java.util.Map;
import java.util.NoSuchElementException;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

/**
 * POST /leave {employeeId, start, end} -> 201 with the request; missing fields -> 400;
 * rule violation -> 422 {"error": message}. POST /leave/{id}/approve -> 200; unknown id -> 404.
 */
@RestController
@RequestMapping("/leave")
public class LeaveController {

    public record SubmitRequest(@NotNull Long employeeId, @NotNull LocalDate start, @NotNull LocalDate end) {
    }

    private final LeaveService service;

    public LeaveController(LeaveService service) {
        this.service = service;
    }

    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)
    public LeaveRequest submit(@Valid @RequestBody SubmitRequest body) {
        return service.submit(body.employeeId(), body.start(), body.end());
    }

    @PostMapping("/{id}/approve")
    public LeaveRequest approve(@PathVariable long id) {
        return service.approve(id);
    }

    @ExceptionHandler(LeaveRuleException.class)
    public ResponseEntity<Map<String, String>> ruleViolation(LeaveRuleException e) {
        return ResponseEntity.unprocessableEntity().body(Map.of("error", e.getMessage()));
    }

    @ExceptionHandler(NoSuchElementException.class)
    public ResponseEntity<Map<String, String>> notFound(NoSuchElementException e) {
        return ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "not found"));
    }
}
''',
    # The existing-test convention the worker should follow: plain JUnit 5 + Mockito, fixed Clock.
    f"{TPKG}/LeaveServiceSmokeTest.java": '''package com.example.leave;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import java.time.Clock;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.List;
import org.junit.jupiter.api.Test;

class LeaveServiceSmokeTest {

    private final LeaveRequestRepository repository = mock(LeaveRequestRepository.class);
    private final Clock clock = Clock.fixed(LocalDate.of(2026, 3, 2).atStartOfDay().toInstant(ZoneOffset.UTC),
            ZoneOffset.UTC);
    private final LeaveService service = new LeaveService(repository, clock);

    @Test
    void submitsAValidRequest() {
        when(repository.findByEmployeeIdAndStatusIn(anyLong(), any())).thenReturn(List.of());
        when(repository.save(any())).thenAnswer(inv -> inv.getArgument(0));
        LeaveRequest r = service.submit(7, LocalDate.of(2026, 3, 9), LocalDate.of(2026, 3, 13));
        assertEquals(5, r.days());
    }
}
''',
}

# ---------------------------------------------------------------- tasks

SERVICE = f"{PKG}/LeaveService.java"
CONTROLLER = f"{PKG}/LeaveController.java"

# (description, file, old, new): each must make a good test suite fail.
SERVICE_MUTANTS = [
    ("max 14 days becomes 15", SERVICE, "MAX_DAYS_PER_REQUEST = 14", "MAX_DAYS_PER_REQUEST = 15"),
    ("allowance 20 becomes 21", SERVICE, "ANNUAL_ALLOWANCE = 20", "ANNUAL_ALLOWANCE = 21"),
    ("past-date check removed", SERVICE, "if (start.isBefore(LocalDate.now(clock))) {", "if (false) {"),
    ("overlap check removed", SERVICE, "if (active.stream().anyMatch(r -> r.overlaps(start, end))) {", "if (false) {"),
    ("approve accepts any status", SERVICE, "if (request.getStatus() != Status.PENDING) {", "if (false) {"),
    ("allowance ignores the year", SERVICE, ".filter(r -> r.getStartDate().getYear() == start.getYear())",
     ".filter(r -> true)"),
]
CONTROLLER_MUTANTS = [
    ("201 becomes 200", CONTROLLER, "@ResponseStatus(HttpStatus.CREATED)\n", ""),
    ("422 becomes 400", CONTROLLER, "ResponseEntity.unprocessableEntity()", "ResponseEntity.badRequest()"),
    ("404 becomes 500", CONTROLLER, "HttpStatus.NOT_FOUND", "HttpStatus.INTERNAL_SERVER_ERROR"),
    ("validation removed", CONTROLLER, "submit(@Valid @RequestBody", "submit(@RequestBody"),
]

REPO = f"{PKG}/LeaveRequestRepository.java"
_FIND = "    List<LeaveRequest> findByEmployeeIdAndStatusIn("
_QUERY = '    @org.springframework.data.jpa.repository.Query("select r from LeaveRequest r where {}")\n' + _FIND
REPOSITORY_MUTANTS = [
    ("ignores the employee", REPO, _FIND,
     _QUERY.format("(r.employeeId = :employeeId or 1 = 1) and r.status in :statuses")),
    ("ignores the status", REPO, _FIND,
     _QUERY.format("r.employeeId = :employeeId and (r.status in :statuses or 1 = 1)")),
]

# Planted bug: a request that starts on the last day of an existing one is not seen as overlapping.
BUG = (f"{PKG}/LeaveRequest.java", "return !start.isAfter(endDate) && !end.isBefore(startDate);",
       "return start.isBefore(endDate) && !end.isBefore(startDate);")

HIDDEN_BUG_TEST = '''package com.example.leave;

import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.time.LocalDate;
import org.junit.jupiter.api.Test;

class HiddenOverlapTest {

    private final LeaveRequest r = new LeaveRequest(1, LocalDate.of(2026, 5, 4), LocalDate.of(2026, 5, 8));

    @Test
    void edgesOverlap() {
        assertTrue(r.overlaps(LocalDate.of(2026, 5, 8), LocalDate.of(2026, 5, 12)));  // starts on last day
        assertTrue(r.overlaps(LocalDate.of(2026, 5, 1), LocalDate.of(2026, 5, 4)));   // ends on first day
        assertTrue(r.overlaps(LocalDate.of(2026, 5, 5), LocalDate.of(2026, 5, 6)));   // inside
        assertTrue(r.overlaps(LocalDate.of(2026, 5, 1), LocalDate.of(2026, 5, 20)));  // around
    }

    @Test
    void neighboursDoNotOverlap() {
        assertFalse(r.overlaps(LocalDate.of(2026, 5, 9), LocalDate.of(2026, 5, 10)));
        assertFalse(r.overlaps(LocalDate.of(2026, 5, 1), LocalDate.of(2026, 5, 3)));
    }
}
'''

TASKS = {
    "bug": {
        "objective": "Users report they can book leave that starts on the last day of one of their existing "
                     "leave requests, although that day is already taken. Find and fix the root cause.",
        "allowed": [f"{PKG}/*", f"{TPKG}/*"],
        "requirements": ["Fix the root cause in production code; keep every existing test passing.",
                         "Add a regression test for the reported case next to the existing tests."],
    },
    "unit-tests": {
        "objective": "Write thorough unit tests for LeaveService in a new file "
                     f"{TPKG}/LeaveServiceTest.java.",
        "allowed": [f"{TPKG}/LeaveServiceTest.java"],
        "requirements": ["Follow the style of LeaveServiceSmokeTest: JUnit 5, Mockito mocks, a fixed Clock.",
                         "Cover every rule in the LeaveService javadoc, including the exact boundaries "
                         "(e.g. 14 vs 15 days, 20 vs 21 allowance days, starting today vs yesterday) and approve.",
                         "Do not change production code. Do not add dependencies."],
    },
    "controller-tests": {
        "objective": f"Write MockMvc tests for LeaveController in a new file {TPKG}/LeaveControllerTest.java.",
        "allowed": [f"{TPKG}/LeaveControllerTest.java"],
        "requirements": ["Test every status code in the LeaveController javadoc (201, 400, 422, 200, 404) and the "
                         "422 error body. Mock LeaveService; do not start a database.",
                         "Use only test libraries already on the test classpath (check the build file). "
                         "Do not change production code or the build file."],
    },
    "repository-tests": {  # Phase 5 M9
        "objective": "Write Spring Data JPA tests for LeaveRequestRepository in a new file "
                     f"{TPKG}/LeaveRequestRepositoryTest.java.",
        "allowed": [f"{TPKG}/LeaveRequestRepositoryTest.java"],
        "requirements": ["Use a JPA slice test against the in-memory database; save real entities, no mocks.",
                         "Cover findByEmployeeIdAndStatusIn: which rows it returns and which it must leave out.",
                         "Use only test libraries already on the test classpath (check the build file). "
                         "Do not change production code or the build file."],
    },
}
GRADING = {"bug": None, "unit-tests": SERVICE_MUTANTS, "controller-tests": CONTROLLER_MUTANTS,
           "repository-tests": REPOSITORY_MUTANTS}

# ---------------------------------------------------------------- harness


def _rmtree(p: Path):
    if p.exists():  # git objects are read-only; no junctions in these repos
        shutil.rmtree(p, onerror=lambda f, path, _: (os.chmod(path, stat.S_IWRITE), f(path)))


def make_repo(build: str, task: str) -> Path:
    tpl = TEMPLATES / build
    if not (tpl / BUILDS[build]["check"][0]).is_file():
        raise SystemExit(f"missing template {tpl}: see bench/PHASE5_M3_RESULTS.md")
    root = WORK / f"{build}-{task}"
    shutil.copytree(tpl, root, ignore=shutil.ignore_patterns("target", "build", ".gradle", ".idea"))
    for rel, text in SRC.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    if task == "bug":
        f, old, new = BUG
        (root / f).write_text((root / f).read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "baseline")
    return root


def run_check(build: str, wt: Path) -> tuple[bool, str]:
    exe = str(wt / BUILDS[build]["check"][0])
    r = subprocess.run([exe, *BUILDS[build]["check"][1:]], cwd=wt, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900, env={**check_env(), "CI": "1"})
    return r.returncode == 0, (r.stdout + r.stderr)[-1500:]


def mutate(wt: Path, mutant) -> str:
    """Apply a mutant; return the original text to restore."""
    _, rel, old, new = mutant
    f = wt / rel
    text = f.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise RuntimeError(f"mutant does not apply cleanly: {mutant[0]}")
    f.write_text(text.replace(old, new, 1), encoding="utf-8")
    return text


def grade(build: str, task: str, wt: Path) -> dict:
    """Hidden checks, run in the task worktree and fully restored afterwards."""
    wt = Path(wt).resolve()  # run_check builds the wrapper path from it and also uses it as cwd
    if task == "bug":
        hidden = wt / TPKG / "HiddenOverlapTest.java"
        hidden.write_text(HIDDEN_BUG_TEST, encoding="utf-8")
        try:
            ok, out = run_check(build, wt)
        finally:
            hidden.unlink()
        return {"passed": ok, "detail": "" if ok else out}
    ok, out = run_check(build, wt)
    if not ok:
        return {"passed": False, "detail": "worker's tests fail on correct code: " + out}
    survived = []
    for m in GRADING[task]:
        original = mutate(wt, m)
        try:
            killed, _ = run_check(build, wt)
            killed = not killed
        finally:
            (wt / m[1]).write_text(original, encoding="utf-8")
        if not killed:
            survived.append(m[0])
    n = len(GRADING[task])
    return {"passed": not survived, "killed": f"{n - len(survived)}/{n}", "survived": survived, "detail": ""}


# Reference solutions in bench/java_reference/, used only by --check to prove every mutant is detectable.
REFERENCE_TESTS = {"unit-tests": "LeaveServiceTest.java", "controller-tests": "LeaveControllerTest.java",
                   "repository-tests": "LeaveRequestRepositoryTest.java"}


def check(builds, tasks):
    """Validate the benchmark without the model: reference code builds, the bug is caught by the
    hidden test, and reference tests (bench/java_reference/) kill every mutant."""
    _rmtree(WORK)
    ref = HERE / "java_reference"
    for build in builds:
        for task in tasks:
            root = make_repo(build, task)
            if task == "bug":
                bugged = grade(build, task, root)["passed"]
                f, old, new = BUG
                (root / f).write_text((root / f).read_text(encoding="utf-8").replace(new, old, 1), encoding="utf-8")
                fixed = grade(build, task, root)["passed"]
                print(f"{build:6} bug: hidden test fails on the bug: {not bugged}; passes when fixed: {fixed}")
                continue
            name = REFERENCE_TESTS[task]
            shutil.copy(ref / name, root / TPKG / name)
            print(f"{build:6} {task}: {grade(build, task, root)}", flush=True)


def main(runs, builds, tasks):
    _rmtree(WORK)
    RESULTS.parent.mkdir(exist_ok=True)
    m = TaskManager(state_dir=WORK / "state", time_limit=1200)
    for build in builds:
        for task in tasks:
            spec = TASKS[task]
            repo = make_repo(build, task)
            for n in range(1, runs + 1):
                tid = f"{build}-{task}-{n}"
                m.submit({"task_id": tid, "objective": spec["objective"], "repository_root": str(repo),
                          "allowed_paths": spec["allowed"], "requirements": spec["requirements"],
                          "acceptance_criteria": ["The full test suite passes", "Only allowed files changed"]})
                m.wait()
                res = m.result(tid)
                g = {"passed": False, "detail": f"status {res['status']}"}
                if res["status"] == "finished":
                    g = grade(build, task, Path(res["worktree"]))
                v = res["verification"] or {}
                row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "build": build, "task": task, "run": n,
                       "passed": g["passed"], "killed": g.get("killed"), "survived": g.get("survived"),
                       "status": res["status"], "verification": v.get("state"),
                       "verification_failed": v.get("failed_requirements"),
                       "worker_runs": [(r["command"], r["exit_code"], r["tests"].get("total"))
                                       for r in res["test_runs"]],
                       "metrics": res["metrics"], "changed": res["changed_files"], "detail": g["detail"][-600:]}
                with RESULTS.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row) + "\n")
                mt = res["metrics"] or {}
                print(f"{build:6} {task:16} run {n}: {'PASS' if g['passed'] else 'FAIL'} [{res['status']}, "
                      f"verification {v.get('state')}] killed={g.get('killed')} {mt.get('seconds')}s "
                      f"tools={mt.get('tool_calls')} bad={mt.get('bad_tool_calls')}", flush=True)
                if not g["passed"]:
                    print("   ", (g.get("survived") or g["detail"][-300:].replace("\n", " | ")))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--only", choices=list(BUILDS))
    ap.add_argument("--task", choices=list(TASKS))
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    builds = [a.only] if a.only else list(BUILDS)
    tasks = [a.task] if a.task else list(TASKS)
    check(builds, tasks) if a.check else main(a.runs, builds, tasks)
