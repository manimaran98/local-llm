"""Verification engine: VERIFIED comes only from the worker's OWN check runs.

Runs in TaskManager._run after the model has finished. Every required check runs again as
a full suite (no paths) on the final worktree. The model has no tool that reaches this code,
and nothing it says in `finish` is read here.
"""

from pathlib import Path

from worker.policy import run_command, scope_violations

# Commands whose output should carry test counts; for these a missing count is worth a warning.
TEST_COMMANDS = {"pytest", "cargo test", "maven test", "gradle test", "npm test", "php artisan test", "pest"}
KEYS = {"required", "optional", "min_tests"}


def policy(contract: dict) -> dict:
    """The contract's verification policy with defaults: every permitted command is required."""
    v = contract.get("verification") or {}
    return {"required": v.get("required", contract.get("permitted_commands", [])),
            "optional": v.get("optional", []), "min_tests": v.get("min_tests", 1)}


def verify(root, contract: dict, runs_dir, env: dict | None = None, cancel=None, runner=None) -> dict:
    pol = policy(contract)
    out = {"state": "not_run", "policy": pol, "failed_requirements": [], "warnings": [], "runs": []}
    if not pol["required"]:
        out["warnings"].append("no required checks: nothing was verified")
        return out
    restricted = contract.get("restricted_paths", [])
    for kind in ("required", "optional"):
        for name in pol[kind]:
            if cancel is not None and cancel.is_set():
                out["warnings"].append("cancelled during verification")
                return out  # state stays not_run: an interrupted check proves nothing
            r = run_command(root, name, [], restricted, env=env, cancel=cancel, runner=runner,
                            run_dir=Path(runs_dir) / f"verify-{len(out['runs']) + 1}")
            r["requirement"] = kind
            out["runs"].append(r)
            if r["cancelled"]:
                out["warnings"].append("cancelled during verification")
                return out
            problem = _problem(r, pol["min_tests"])
            if problem:
                (out["failed_requirements"] if kind == "required" else out["warnings"]).append(f"{name}: {problem}")
            elif name in TEST_COMMANDS and r["tests"]["source"] == "none":
                out["warnings"].append(f"{name}: no test counts could be parsed; min_tests not checked")
    late = scope_violations(root, contract["allowed_paths"], restricted)
    if late:
        out["failed_requirements"].append(f"scope: files changed outside allowed_paths after verification: {late}")
    out["state"] = "failed" if out["failed_requirements"] else "verified"
    return out


def _problem(r: dict, min_tests: int) -> str | None:
    if r["timed_out"]:
        return "timed out"
    if r["exit_code"] is None:
        return r["stderr"][:200] or "did not run"
    if r["exit_code"] != 0:
        return f"exit code {r['exit_code']}"
    t = r["tests"]
    if t["source"] != "none" and t["total"] < min_tests:
        return f"{t['total']} tests ran, at least {min_tests} required"
    return None
