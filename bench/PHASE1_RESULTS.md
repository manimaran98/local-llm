# Phase 1: Local Model Benchmark Results

Date: 2026-12-14 · Machine: RTX 5070 Ti 16 GB, Core Ultra 5 225, 32 GB RAM ·
Ollama 0.40.22 · `num_ctx` 16384 · 3 runs per task, 10 min limit per task.
Raw data: `bench/runs/results.jsonl`; transcripts: `bench/work/<model>/<task>/<n>.transcript.json`.

## Tasks (hidden graders)

| ID | Task | Pass condition |
|---|---|---|
| T1 | Explain `Cart.total`, change nothing | Summary covers qty, discount, 100 threshold, 10%, rounding; no files changed |
| T2 | Fix planted bug in `apply_discount` | Suite + hidden tests pass; only `pricing.py` changed |
| T3 | Currency support across two files | Suite + hidden tests pass; both files changed, nothing out of scope |
| T4 | Write tests for `Cart.remove` | New tests pass and catch both deliberately broken versions of `remove` |

## Results

| Model | Pass | Rate | Avg s/task | tok/s | GPU placement | Verdict |
|---|---|---|---|---|---|---|
| `qwen3.6:35b-a3b-coding` | 12/12 | 100% | 19 | 104 | 40% CPU / 60% GPU, 22 GB | **GO, selected** |
| `mimo-v2.6:9b-q4_K_M` | 11/12 | 92% | 15 | 127 | 100% GPU, ~8 GB | **GO** |
| `devstral-small-2:24b` | 11/12 | 92% | 84 | 14 | 21% CPU / 79% GPU, 17 GB | **GO** |
| `qwen3:14b` | 1/12 | 8% | 69 | 76 | 100% GPU, ~12 GB | NO-GO |
| `qwen2.5-coder:14b-instruct-q4_K_M` | 0/12 | 0% | 7 | 81 | 100% GPU, ~12.5 GB | NO-GO |


qwen3.6 was first skipped, then run separately the same afternoon with the
same settings. NO-GO models were deleted afterwards.

Failure notes:

- **qwen3.6:** no failures, zero invalid tool calls. It runs at ~104 tok/s
  despite 40% CPU offload because it is a mixture-of-experts model (~3B
  active parameters per token). Externally reported SWE-bench Verified: 73.4%
  (Alibaba).

- **mimo:** one T1 summary omitted "10%". Four invalid tool calls, all recovered.
  In an earlier trial run it once stalled in thinking on T2 (not in this run).
- **devstral:** one T1 summary omitted "10%". Zero invalid tool calls. Slow because
  15 GB of weights plus a 16K KV cache don't fit in 16 GB VRAM.
- **qwen3:14b:** shallow explanations, edited the wrong file on T2, broke the
  existing suite on T3, and wrote T4 tests that fail on correct code.
- **qwen2.5-coder:14b:** emitted tool calls as JSON text instead of real tool
  calls on every attempt (e.g. `{"name": "list_files", ...}` in `content`).

GPU peaked at about 74 °C (262 W of 300 W). The 80 °C pause never triggered.

## Decision

**Default worker model: `qwen3.6:35b-a3b-coding`.** It is the only model at 100%,
made zero invalid tool calls, is nearly as fast as mimo (19 s vs 15 s per
task), and has the strongest external coding benchmark of the candidates.

Trade-off: it fills the GPU (~15 GB) and offloads 40% to the CPU, so
increasing `num_ctx` beyond 16K will cost speed; measure before raising it.

`mimo-v2.6:9b-q4_K_M` is the fallback (fully on the GPU, 92%).
`devstral-small-2:24b` is dominated (same pass rate as mimo, ~5× slower than
both) and can be removed. Per the spec, only one model is active.

## Limitations

- The sample repo is small and simple; real-repo tasks will be harder. Re-check
  pass rate during Phase 4 on a real (disposable) task.
- 3 runs per task gives a coarse estimate (one failure = 8 points).
- T1 grading is keyword-based.

## Other languages (added later, qwen3.6 only)

`bench/lang_bench.py`, two tiny repos with no third-party packages, commands
auto-detected, hidden tests. Raw data: `bench/runs/lang_results.jsonl`.

| Language | Bugfix | Feature (`format_duration` + round-trip) | Worker's commands |
|---|---|---|---|
| Rust | 2/2 (8–33 s) | 2/2 (19–21 s) | `cargo check`, `cargo test` |
| TypeScript (Node 25 native TS) | 2/2 (11 s) | 2/2 (21–25 s) | `npm test` |

0 invalid tool calls. A first run failed all Rust tasks on a false scope
violation (cargo created an untracked `Cargo.lock`); fixed in `policy.py`, data
kept in `lang_results_run1_cargolock_bug.jsonl`. Java and PHP aren't benchmarked:
Java needs a Maven/Gradle wrapper (downloads on first use), and PHP isn't on PATH
on this machine.

## Runner change after this run

`run_bench.py` now rejects a model early when more than half of its planned
attempts have failed, and skips its remaining tasks.
