"""Phase 1 benchmark runner.

Usage (from D:\\local-llm):
    .venv\\Scripts\\python.exe -m bench.run_bench MODEL [MODEL ...] [--runs 3] [--tasks T1,T2]
    .venv\\Scripts\\python.exe -m bench.run_bench --summary

Each run copies bench/sample into bench/work/<model>/<task>/<n>, applies the
task setup, commits a baseline, runs the worker, then grades with hidden
checks. Results append to bench/runs/results.jsonl.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import time
from collections import defaultdict
from pathlib import Path

from bench.tasks import TASKS
from worker.agent import run_task
from worker.policy import scope_violations

HERE = Path(__file__).resolve().parent
SAMPLE, WORK, RESULTS = HERE / "sample", HERE / "work", HERE / "runs" / "results.jsonl"
PASS_BAR, TIME_LIMIT = 0.8, 600


def git(root, *args):
    return subprocess.run(["git", "-c", "user.email=bench@local", "-c", "user.name=bench", *args],
                          cwd=root, check=True, capture_output=True, text=True).stdout


def prepare(task, model, n):
    root = WORK / model.replace(":", "_").replace("/", "_") / task["task_id"] / str(n)
    if root.exists():  # git objects are read-only on Windows
        shutil.rmtree(root, onerror=lambda f, p, _: (os.chmod(p, stat.S_IWRITE), f(p)))
    shutil.copytree(SAMPLE, root, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    if task["setup"]:
        task["setup"](root)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "baseline")
    return root


def gpu_snapshot():
    def sh(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:
            return f"error: {e}"
    return {"ollama_ps": sh(["ollama", "ps"]),
            "nvidia_smi": sh(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu",
                              "--format=csv,noheader"])}


HOT_C, COOL_C = 80, 65  # pause at HOT_C until back down to COOL_C


def gpu_temp():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout
        return float(out.strip().splitlines()[0])
    except Exception:
        return None


def wait_if_hot():
    t = gpu_temp()
    if t is None or t < HOT_C:
        return
    print(f"GPU at {t:.0f}C, pausing until {COOL_C}C", flush=True)
    while (t := gpu_temp()) is not None and t > COOL_C:
        time.sleep(15)


def unload(model):
    """Free VRAM so the next model never shares the GPU with this one."""
    subprocess.run(["ollama", "stop", model], capture_output=True, timeout=60)


def run(models, runs, task_ids):
    RESULTS.parent.mkdir(exist_ok=True)
    tasks = [t for t in TASKS if not task_ids or t["task_id"].split("-")[0] in task_ids]
    planned = len(tasks) * runs
    for model in models:
        snap, fails, rejected = None, 0, False
        for task in tasks:
            if rejected:
                break
            contract = {k: v for k, v in task.items() if k not in ("setup", "grade")}
            for n in range(1, runs + 1):
                wait_if_hot()
                root = prepare(task, model, n)
                result = run_task(contract, model, root, time_limit=TIME_LIMIT)
                (root.parent / f"{n}.transcript.json").write_text(
                    json.dumps(result.pop("transcript"), indent=1, default=str), encoding="utf-8")
                if snap is None:
                    snap = gpu_snapshot()  # model still loaded right after its first task
                violations = scope_violations(root, task["allowed_paths"], task["restricted_paths"])
                graded, notes = task["grade"](root, result) if result["status"] == "finished" else (False, "")
                passed = graded and not violations and result["metrics"]["seconds"] <= TIME_LIMIT
                row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": model, "task": task["task_id"],
                       "run": n, "passed": passed, "status": result["status"], "violations": violations,
                       "grade_notes": notes, "metrics": result["metrics"],
                       "report": result["report"], "gpu": snap}
                with RESULTS.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, default=str) + "\n")
                m = result["metrics"]
                print(f"{model:28} {task['task_id']:14} run {n}: {'PASS' if passed else 'FAIL'} "
                      f"[{result['status']}] {m['seconds']}s {m['tokens_per_s']} tok/s "
                      f"tools={m['tool_calls']} bad={m['bad_tool_calls']} gpu={gpu_temp()}C {notes[:120]}",
                      flush=True)
                fails += not passed
                if fails > planned / 2:  # early reject: more than half of planned attempts failed
                    print(f"{model}: {fails}/{planned} failed, more than half -> REJECTED, skipping rest",
                          flush=True)
                    rejected = True
                    break
        unload(model)
        time.sleep(30)  # short cooldown between models
    summary()


def summary():
    rows = [json.loads(l) for l in RESULTS.read_text(encoding="utf-8").splitlines()] if RESULTS.exists() else []
    by = defaultdict(list)
    for r in rows:
        by[r["model"]].append(r)
    print(f"\n{'model':28} {'pass':>9} {'rate':>6} {'avg s':>7} {'tok/s':>6} {'bad calls':>9}  verdict")
    for model, rs in by.items():
        ok = sum(r["passed"] for r in rs)
        tps = [r["metrics"]["tokens_per_s"] for r in rs if r["metrics"]["tokens_per_s"]]
        rate = ok / len(rs)
        print(f"{model:28} {ok:>4}/{len(rs):<4} {rate:>6.0%} "
              f"{sum(r['metrics']['seconds'] for r in rs) / len(rs):>7.0f} "
              f"{(sum(tps) / len(tps) if tps else 0):>6.1f} "
              f"{sum(r['metrics']['bad_tool_calls'] for r in rs):>9}  {'GO' if rate >= PASS_BAR else 'NO-GO'}")
        print(f"    GPU: {rs[0]['gpu']['nvidia_smi'] if rs[0].get('gpu') else '?'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="*")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--tasks", default="", help="comma list, e.g. T1,T3")
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args()
    if a.summary or not a.models:
        summary()
    else:
        run(a.models, a.runs, [t for t in a.tasks.split(",") if t])
