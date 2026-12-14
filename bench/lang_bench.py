"""Mini benchmark outside Python: Rust (cargo) and TypeScript (node --test).

    .venv\\Scripts\\python.exe -m bench.lang_bench [--runs 2]

Builds two tiny repos (no third-party packages), runs a bugfix and a feature task
per language through the real TaskManager (commands auto-detected), and grades
with hidden tests the worker never sees. Results: bench/runs/lang_results.jsonl.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

from worker.tasks import TaskManager

HERE = Path(__file__).resolve().parent
WORK = HERE / "work" / "lang"
RESULTS = HERE / "runs" / "lang_results.jsonl"

RUST_LIB = '''/// Parses durations like "1h30m", "45s", "2m5s" into seconds.
/// Units: h, m, s. Returns None for empty input, unknown units or a trailing number.
pub fn parse_duration(s: &str) -> Option<u64> {
    if s.is_empty() {
        return None;
    }
    let mut total = 0u64;
    let mut num = String::new();
    for c in s.chars() {
        if c.is_ascii_digit() {
            num.push(c);
            continue;
        }
        let n: u64 = num.parse().ok()?;
        num.clear();
        total += match c {
            'h' => n * 3600,
            'm' => n * 60,
            's' => n,
            _ => return None,
        };
    }
    if !num.is_empty() {
        return None;
    }
    Some(total)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_units() {
        assert_eq!(parse_duration("1h30m"), Some(5400));
        assert_eq!(parse_duration("45s"), Some(45));
        assert_eq!(parse_duration("2m5s"), Some(125));
    }

    #[test]
    fn rejects_invalid() {
        assert_eq!(parse_duration(""), None);
        assert_eq!(parse_duration("5x"), None);
        assert_eq!(parse_duration("10"), None);
    }
}
'''

TS_SRC = '''/** Parses durations like "1h30m", "45s", "2m5s" into seconds.
 * Units: h, m, s. Returns null for empty input, unknown units or a trailing number. */
export function parseDuration(s: string): number | null {
  if (s === "") return null;
  let total = 0;
  let num = "";
  for (const c of s) {
    if (c >= "0" && c <= "9") {
      num += c;
      continue;
    }
    if (num === "") return null;
    const n = Number(num);
    num = "";
    if (c === "h") total += n * 3600;
    else if (c === "m") total += n * 60;
    else if (c === "s") total += n;
    else return null;
  }
  if (num !== "") return null;
  return total;
}
'''

TS_TEST = '''import { test } from "node:test";
import assert from "node:assert/strict";
import { parseDuration } from "../src/duration.ts";

test("parses units", () => {
  assert.equal(parseDuration("1h30m"), 5400);
  assert.equal(parseDuration("45s"), 45);
  assert.equal(parseDuration("2m5s"), 125);
});

test("rejects invalid", () => {
  assert.equal(parseDuration(""), null);
  assert.equal(parseDuration("5x"), null);
  assert.equal(parseDuration("10"), null);
});
'''

RUST_HIDDEN_BUG = '''use dur::parse_duration;
#[test]
fn hidden() {
    assert_eq!(parse_duration("3m"), Some(180));
    assert_eq!(parse_duration("1h1m1s"), Some(3661));
    assert_eq!(parse_duration("90m"), Some(5400));
}
'''

RUST_HIDDEN_FEAT = '''use dur::{format_duration, parse_duration};
#[test]
fn hidden() {
    assert_eq!(format_duration(0), "0s");
    assert_eq!(format_duration(45), "45s");
    assert_eq!(format_duration(125), "2m5s");
    assert_eq!(format_duration(5400), "1h30m");
    assert_eq!(format_duration(3600), "1h");
    assert_eq!(format_duration(3661), "1h1m1s");
    for x in [1u64, 59, 60, 61, 3599, 3600, 86399, 90061] {
        assert_eq!(parse_duration(&format_duration(x)), Some(x));
    }
}
'''

TS_HIDDEN_BUG = '''import { test } from "node:test";
import assert from "node:assert/strict";
import { parseDuration } from "../src/duration.ts";
test("hidden", () => {
  assert.equal(parseDuration("3m"), 180);
  assert.equal(parseDuration("1h1m1s"), 3661);
  assert.equal(parseDuration("90m"), 5400);
});
'''

TS_HIDDEN_FEAT = '''import { test } from "node:test";
import assert from "node:assert/strict";
import { formatDuration, parseDuration } from "../src/duration.ts";
test("hidden", () => {
  assert.equal(formatDuration(0), "0s");
  assert.equal(formatDuration(45), "45s");
  assert.equal(formatDuration(125), "2m5s");
  assert.equal(formatDuration(5400), "1h30m");
  assert.equal(formatDuration(3600), "1h");
  assert.equal(formatDuration(3661), "1h1m1s");
  for (const x of [1, 59, 60, 61, 3599, 3600, 86399, 90061]) {
    assert.equal(parseDuration(formatDuration(x)), x);
  }
  assert.throws(() => formatDuration(-1), RangeError);
  assert.throws(() => formatDuration(1.5), RangeError);
});
'''

FEAT_REQ = ("Add {fn} that turns a number of seconds into the shortest string parse accepts: units h, m, s "
            "in that order, omitting zero units (3600 -> \"1h\", 3661 -> \"1h1m1s\", 125 -> \"2m5s\"); 0 -> \"0s\". "
            "Parsing the result must give back the input. {extra}Add unit tests next to the existing ones.")

LANGS = {
    "rust": {
        "files": {"Cargo.toml": '[package]\nname = "dur"\nversion = "0.1.0"\nedition = "2021"\n',
                  "src/lib.rs": RUST_LIB, ".gitignore": "target/\n"},
        "bug": ("'m' => n * 60", "'m' => n * 6"),
        "src": "src/lib.rs", "hidden_path": "tests/hidden.rs", "check": ["cargo", "test", "--quiet"],
        "tasks": {
            "bug": {"objective": "The test suite fails. Find and fix the bug in src/lib.rs.",
                    "allowed": ["src/lib.rs"], "hidden": RUST_HIDDEN_BUG,
                    "requirements": ["Fix the root cause; do not change or delete tests."]},
            "feat": {"objective": "Add format_duration to the dur crate.",
                     "allowed": ["src/lib.rs"], "hidden": RUST_HIDDEN_FEAT,
                     "requirements": [FEAT_REQ.format(fn="`pub fn format_duration(secs: u64) -> String` in src/lib.rs",
                                                      extra="")]},
        },
    },
    "typescript": {
        "files": {"package.json": json.dumps({"name": "dur", "type": "module", "private": True,
                                              "scripts": {"test": "node --test \"test/**/*.test.ts\""}}),
                  "src/duration.ts": TS_SRC, "test/duration.test.ts": TS_TEST},
        "bug": ("n * 60", "n * 6"),
        "src": "src/duration.ts", "hidden_path": "test/hidden.test.ts", "check": ["npm.cmd", "test", "--silent"],
        "tasks": {
            "bug": {"objective": "The test suite fails. Find and fix the bug in src/duration.ts.",
                    "allowed": ["src/duration.ts"], "hidden": TS_HIDDEN_BUG,
                    "requirements": ["Fix the root cause; do not change or delete tests."]},
            "feat": {"objective": "Add formatDuration to src/duration.ts.",
                     "allowed": ["src/duration.ts", "test/*"], "hidden": TS_HIDDEN_FEAT,
                     "requirements": [FEAT_REQ.format(fn="`export function formatDuration(secs: number): string`",
                                                      extra="Throw RangeError for negative or non-integer input. ")]},
        },
    },
}


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.email=b@b", "-c", "user.name=b", *a], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


def make_repo(lang, spec, variant):
    root = WORK / f"{lang}-{variant}"
    for rel, text in spec["files"].items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    if variant == "bug":
        src = root / spec["src"]
        old, new = spec["bug"]
        src.write_text(src.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "baseline")
    return root


def grade(spec, task, wt, env, allowed_ok):
    hidden = Path(wt) / spec["hidden_path"]
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_text(task["hidden"], encoding="utf-8")
    try:
        r = subprocess.run(spec["check"], cwd=wt, capture_output=True, text=True, timeout=600,
                           env={**os.environ, "CI": "1", **env})
    finally:
        hidden.unlink()
    return r.returncode == 0 and allowed_ok, (r.stdout + r.stderr)[-500:]


def main(runs):
    if WORK.exists():
        # no junctions here (these repos have no node_modules/vendor); git objects are read-only
        shutil.rmtree(WORK, onerror=lambda f, p, _: (os.chmod(p, stat.S_IWRITE), f(p)))
    RESULTS.parent.mkdir(exist_ok=True)
    m = TaskManager(state_dir=WORK / "state")
    for lang, spec in LANGS.items():
        for variant, task in spec["tasks"].items():
            repo = make_repo(lang, spec, variant)
            for n in range(1, runs + 1):
                tid = f"{lang}-{variant}-{n}"
                m.submit({"task_id": tid, "objective": task["objective"], "repository_root": str(repo),
                          "allowed_paths": task["allowed"], "requirements": task["requirements"],
                          "acceptance_criteria": ["All tests pass", "Only allowed files changed"]})
                m.wait()
                res, t = m.result(tid), json.loads((WORK / "state/tasks" / tid / "task.json").read_text())
                ok, out = (False, "")
                if res["status"] == "finished":
                    ok, out = grade(spec, task, res["worktree"], t["env"], not res["scope_violations"])
                row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "lang": lang, "task": variant, "run": n,
                       "passed": ok, "status": res["status"], "commands": res["permitted_commands"],
                       "worker_test_runs": [(r["command"], r["exit_code"]) for r in res["test_runs"]],
                       "metrics": res["metrics"], "changed": res["changed_files"], "hidden_tail": "" if ok else out}
                with RESULTS.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row) + "\n")
                mt = res["metrics"] or {}
                print(f"{lang:10} {variant:5} run {n}: {'PASS' if ok else 'FAIL'} [{res['status']}] "
                      f"{mt.get('seconds')}s tools={mt.get('tool_calls')} bad={mt.get('bad_tool_calls')} "
                      f"cmds={res['permitted_commands']} runs={row['worker_test_runs']}", flush=True)
                if not ok:
                    print("   hidden:", out[-300:].replace("\n", " | "))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=2)
    main(ap.parse_args().runs)
