"""Local worker MCP server (stdio). Claude Code launches it as a subprocess:

    D:\\local-llm\\.venv\\Scripts\\python.exe D:\\local-llm\\worker\\server.py

stdout carries the MCP protocol, so nothing in this process may print.
Tool errors (TaskError, policy problems) come back to Claude as MCP errors.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # runnable from any cwd

import functools  # noqa: E402

from mcp.server import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from worker.tasks import TaskError, TaskManager  # noqa: E402


def _expected_errors(fn):
    """Send TaskError text to Claude. Anything else is a crash whose details stay server-side."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except TaskError as e:
            raise ToolError(str(e)) from e
    return wrapper

mcp = MCPServer(
    "local-worker",
    instructions=(
        "Delegates bounded implementation tasks to a local Ollama model. Flow: submit_task -> "
        "poll get_task_status until it is no longer 'running' -> get_task_result -> get_workspace_diff. "
        "verification.state 'verified' means the worker's own full-suite re-run passed, not that the "
        "change is right: review the diff and evidence yourself. The worker never commits. One task at a time."
    ),
    log_level="WARNING",
)
manager: TaskManager | None = None  # created lazily; tests replace it


def _m() -> TaskManager:
    global manager
    if manager is None:
        manager = TaskManager()
    return manager


@mcp.tool()
@_expected_errors
def submit_task(
    task_id: str,
    objective: str,
    repository_root: str,
    allowed_paths: list[str],
    acceptance_criteria: list[str],
    context: str = "",
    requirements: list[str] | None = None,
    constraints: list[str] | None = None,
    restricted_paths: list[str] | None = None,
    permitted_commands: list[str] | None = None,
    continue_task: str | None = None,
    verification: dict | None = None,
    environment: dict | None = None,
) -> dict:
    """Start a bounded implementation task on a new branch `worker/<task_id>` in its own git worktree.

    repository_root: absolute path to a git repo top level with a clean working tree.
    allowed_paths: fnmatch globs relative to the repo root (e.g. "src/*"); the only files the worker may edit.
    permitted_commands: check commands the worker may run. Supported: "pytest", "cargo test",
      "cargo check", "maven test" (mvnw), "gradle test" (gradlew), "npm test", "npm run lint", "tsc",
      "php artisan test", "pest". Omit to auto-detect from the repo; [] for none.
    continue_task: id of an earlier finished task to correct. The new task works in that task's
      worktree on top of its changes, and the diff stays cumulative from the original base.
    verification: {"required": [...], "optional": [...], "min_tests": 1}, commands from permitted_commands.
      After the model finishes, the worker itself re-runs every required check (full suite) on the
      final tree; only that makes verification.state "verified". Default: all permitted commands
      required, min_tests 1. {"required": []} skips it (state "not_run").
    environment: where check commands run. Default host. {"runner": "docker", "image": "eclipse-temurin:21-jdk",
      "cpus": 2, "memory": "4g"}: each check runs in a throwaway container on the worktree with no network,
      read-only root, no capabilities, non-root user. The image must already be pulled, and dependencies
      must be in the lw-cache volume (python -m worker.container prepare ...): the worker never downloads.
      {"runner": "compose", "image": ..., "env": {"DATABASE_URL": "postgresql://app:app@db/app"},
      "services": {"db": {"image": "postgres:16-alpine", "env": {...}, "ready": ["pg_isready"],
      "mounts": [{"src": "repo/folder", "dst": "/abs"}]}}}: the same, plus dependency services started
      before the model and removed (with volumes) after, on an internal network only the task's test
      containers share (reach them by service name). No ports, no env_file, no builds, local images only;
      the project's own compose files are never used. Test-only credentials, never real secrets.
    Never put secrets in any field. Returns immediately; poll get_task_status.
    """
    contract = {"task_id": task_id, "objective": objective, "repository_root": repository_root,
                "allowed_paths": allowed_paths, "acceptance_criteria": acceptance_criteria,
                "context": context, "requirements": (requirements or []) + (constraints or []),
                "restricted_paths": restricted_paths or []}
    if permitted_commands is not None:
        contract["permitted_commands"] = permitted_commands
    if continue_task:
        contract["continue_task"] = continue_task
    if verification is not None:
        contract["verification"] = verification
    if environment is not None:
        contract["environment"] = environment
    return _m().submit(contract)


@mcp.tool()
@_expected_errors
def inspect_project(repository_root: str) -> dict:
    """Describe a repository before writing a contract (read-only; runs no project code, opens no
    secrets): detected check commands and where they can run (host, docker), Java build (Maven/Gradle,
    Java and Spring Boot versions, modules for run_tests module=, test-scoped libraries, test profile
    names), Laravel (PHP/Laravel versions, Pest or PHPUnit, Sail, the DB phpunit.xml forces), and
    compose files with their services and images. Best effort: check what matters yourself."""
    root = Path(repository_root)
    if not root.is_absolute() or not root.is_dir():
        raise TaskError("repository_root must be an absolute path to an existing directory")
    from worker import detect
    return detect.inspect(root)


@mcp.tool()
@_expected_errors
def get_task_status(task_id: str) -> dict:
    """State of a task (running/finished/rejected_out_of_scope/cancelled/timeout/error/...) and live progress."""
    return _m().status(task_id)


@mcp.tool()
@_expected_errors
def get_task_result(task_id: str) -> dict:
    """Worker report, changes, scope violations, test evidence and the verification result
    (state verified/failed/not_run, failed_requirements, warnings, the worker's own runs). Only after the task ended."""
    return _m().result(task_id)


@mcp.tool()
@_expected_errors
def cancel_task(task_id: str) -> dict:
    """Request cancellation. Stops the model reply or check command in progress within about a second."""
    return _m().cancel(task_id)


@mcp.tool()
@_expected_errors
def get_workspace_diff(task_id: str, offset: int = 0, max_chars: int = 20000) -> dict:
    """Git diff of the task worktree vs its base commit (including new files). Page with offset/next_offset.
    matches_verification is False if the worktree changed after verification ran."""
    return _m().diff(task_id, offset=offset, max_chars=min(max(max_chars, 1000), 60000))


if __name__ == "__main__":
    mcp.run("stdio")
