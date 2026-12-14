# Phase 5 M3: Java (Spring Boot) capability gate

Question: can the local model (`qwen3.6:35b-a3b-coding`) do useful Spring Boot
work in host mode, before Docker/Compose support for Java is built?

## Setup (developer runs these; they download from start.spring.io, Maven Central and Gradle)

PowerShell, from `D:\local-llm\bench`:

```powershell
New-Item -ItemType Directory -Force java-templates | Out-Null
$q = "language=java&javaVersion=21&groupId=com.example&artifactId=leave&name=leave&packageName=com.example.leave&dependencies=web,data-jpa,h2,validation"
curl.exe -fsSL "https://start.spring.io/starter.zip?type=maven-project&baseDir=maven&$q"  -o java-templates\maven.zip
curl.exe -fsSL "https://start.spring.io/starter.zip?type=gradle-project&baseDir=gradle&$q" -o java-templates\gradle.zip
Expand-Archive -Force java-templates\maven.zip  java-templates
Expand-Archive -Force java-templates\gradle.zip java-templates
cd java-templates\maven;  .\mvnw.cmd -B test       # downloads Maven + dependencies into ~\.m2
cd ..\gradle;             .\gradlew.bat test       # downloads Gradle + dependencies into ~\.gradle
```

Both builds should end green (the generated `contextLoads` test). Templates
are gitignored.

## Benchmark

`bench/java_bench.py`: one small domain (leave requests: entity, JPA repository,
service with 5 business rules and an injected `Clock`, REST controller with
201/400/422/200/404), copied onto each template. Three tasks per build system:

| Task | Worker may edit | Graded by (never shown to the worker) |
|---|---|---|
| `bug`: overlap off-by-one reported by users | main + test package | hidden edge-case test passes; full suite passes |
| `unit-tests`: `LeaveServiceTest` (JUnit 5 + Mockito) | that file only | passes on correct code **and** kills all 6 service mutants |
| `controller-tests`: `LeaveControllerTest` (MockMvc) | that file only | passes on correct code **and** kills all 4 controller mutants |

Steps:

1. `python -m bench.java_bench --check`: validates the benchmark itself. The
   reference code builds, the hidden test catches the planted bug, and the
   reference tests in `bench/java_reference/` kill every mutant.
2. `python -m bench.java_bench --runs 2`: 3 tasks × 2 builds × 2 runs = 12
   runs, all through the real TaskManager with the verification engine on.

**Gate:** if fewer than about 2/3 of the runs pass, rethink Java delegation
(for example, only service-level unit tests) before building M5/M6.

## Results (2026-12-14)

Spring Boot 4.2.0, Java 21 (Temurin), Maven wrapper, Gradle 9.9.4.
`qwen3.6:35b-a3b-coding`, `num_ctx` 32768, 40 steps, 20 min limit. Raw data:
`bench/runs/java_results.jsonl`.

**`--check` (benchmark validity):** on both builds the hidden test fails on the
planted bug and passes when it's fixed. The reference tests pass on correct
code and kill 6/6 service and 4/4 controller mutants. No mutant breaks
compilation, so a compile error can't count as a kill.

| Build | Task | Run 1 | Run 2 |
|---|---|---|---|
| Maven | bug | PASS, 62 s | PASS, 38 s |
| Maven | unit-tests | PASS, 6/6 killed, 73 s | PASS, 6/6 killed, 139 s |
| Maven | controller-tests | FAIL: `no_tool_calls` after 549 s | PASS, 4/4 killed, 332 s |
| Gradle | bug | PASS, 51 s | PASS, 44 s |
| Gradle | unit-tests | PASS, 6/6 killed, 81 s | FAIL: `step_limit` (397 s) |
| Gradle | controller-tests | PASS, 4/4 killed, 115 s | PASS, 4/4 killed, 69 s |

**10/12 (83%): GO.** Zero invalid tool calls in all 12 runs. Every run that
finished was `verified` by the engine and passed the hidden grading; no
"verified but wrong" result occurred.

### Failures

- **Maven controller-tests run 1:** used `@MockBean` (Spring Boot 3; removed in
  Boot 4). It tried to edit `pom.xml`, which policy blocked as intended, then
  wrongly concluded the pom had "typos", and stopped calling tools. The other
  three controller runs found `@MockitoBean` on their own. Cause: the model's
  framework knowledge lags behind Boot 4. Fix planned in M7: a short Spring
  block in the prompt when Boot ≥ 4 is detected.
- **Gradle unit-tests run 2:** reached a green run (21 tests) on its 40th step
  and never called `finish`. Graded anyway, its tests kill 5/6 (they miss
  "allowance counts only the same year"), so it was a genuine fail. Possible
  fix (M4): warn the model when 2 steps remain.

### Defect found in M2 and fixed

The Gradle verification runs took ~1.2 s and parsed no counts: Gradle marked
`test` UP-TO-DATE and **ran nothing**, yet the result showed `verified` (with a
"no test counts" warning). Fix: `gradle test` now passes `--rerun`. All five
Gradle verifications were re-run with the fix and still came out `verified`,
this time with real runs (5.5–6.7 s; 3, 22 and 7 tests).

### Observations

- Java runs take longer than Python ones (38–549 s; each build is 5–7 s plus
  JVM start), but they are well within the 20 min limit.
- The test-writing tasks, the main use case, killed every mutant in 6 of 8 runs.
- Gradle leaves a daemon running after the first build. It is reused across
  runs and is not a leak per task, but it outlives the worker. Revisit in M4
  or M5 (`--no-daemon` costs about 10–15 s per run).

## Decision

Java delegation is viable for bugfixes, service unit tests and controller
tests on a single-module Spring Boot project in host mode. Proceed with M4.
Build the Spring prompt notes (M7) before relying on controller tests on
Boot 4.
