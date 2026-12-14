"""Workspace policy: path scoping, command allowlist, post-task scope check.

Globs use fnmatch semantics: `*` also matches `/`, so `src/*` covers nested
files. On Windows matching is case-insensitive (fnmatch uses normcase).
"""

import fnmatch
import subprocess
import sys
from pathlib import Path

# Always off-limits, whatever the task contract says.
ALWAYS_RESTRICTED = [".git", ".git/*", ".env", ".env.*", "*.pem", "*.key"]


class PolicyError(Exception):
    pass


def _matches(rel: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, g) for g in globs)


def resolve_path(root, rel: str, allowed: list[str], restricted: list[str],
                 write: bool = False) -> Path:
    """Return the real path of `rel` inside `root`, or raise PolicyError.

    Path.resolve() follows symlinks and Windows junctions, so a link that
    points outside the workspace is caught by the containment check.
    """
    root = Path(root).resolve()
    p = (root / rel).resolve()
    if p != root and root not in p.parents:
        raise PolicyError(f"path is outside the workspace: {rel}")
    r = p.relative_to(root).as_posix()
    if _matches(r, restricted + ALWAYS_RESTRICTED):
        raise PolicyError(f"path is restricted: {r}")
    if write and not _matches(r, allowed):
        raise PolicyError(f"path is not in allowed_paths: {r}")
    return p


def changed_files(root) -> list[str]:
    """Tracked and untracked changes vs HEAD, as repo-relative posix paths."""
    out = subprocess.run(
        ["git", "status", "--porcelain", "-uall", "--no-renames"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout
    return [line[3:].strip().strip('"') for line in out.splitlines() if line.strip()]


def scope_violations(root, allowed: list[str], restricted: list[str]) -> list[str]:
    """Changed files that fall outside allowed_paths or inside restricted_paths."""
    return [f for f in changed_files(root)
            if not _matches(f, allowed) or _matches(f, restricted + ALWAYS_RESTRICTED)]


# Allowlisted commands: name -> argv prefix. Extra args must be workspace paths.
COMMANDS = {
    "pytest": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
}


def run_command(root, name: str, paths: list[str], restricted: list[str],
                timeout: int = 120) -> dict:
    if name not in COMMANDS:
        raise PolicyError(f"command not allowed: {name}")
    args = [str(resolve_path(root, p, [], restricted)) for p in paths]
    try:
        cp = subprocess.run(COMMANDS[name] + args, cwd=root, capture_output=True,
                            text=True, timeout=timeout)
        return {"exit_code": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}
    except subprocess.TimeoutExpired as e:
        return {"exit_code": None, "stdout": e.stdout or "", "stderr": f"timed out after {timeout}s"}
