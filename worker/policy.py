"""Workspace policy: path scoping, command allowlist, post-task scope check.

Globs use fnmatch semantics: `*` also matches `/`, so `src/*` covers nested
files. On Windows matching is case-insensitive (fnmatch uses normcase).
"""

import fnmatch
import os
import shutil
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


def _status(root) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "status", "--porcelain", "-uall", "--no-renames"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout
    return [(line[:2], line[3:].strip().strip('"')) for line in out.splitlines() if line.strip()]


def changed_files(root) -> list[str]:
    """Tracked and untracked changes vs HEAD, as repo-relative posix paths."""
    return [f for _, f in _status(root)]


# Lock files a check command creates when the repo doesn't track one (e.g. `cargo test`
# on a library). Tolerated only when NEW; a modified tracked lock file means dependencies
# changed and is still a violation.
GENERATED_IF_NEW = {"Cargo.lock"}


def scope_violations(root, allowed: list[str], restricted: list[str]) -> list[str]:
    """Changed files that fall outside allowed_paths or inside restricted_paths."""
    return [f for code, f in _status(root)
            if not (code == "??" and f in GENERATED_IF_NEW)
            and (not _matches(f, allowed) or _matches(f, restricted + ALWAYS_RESTRICTED))]


PHP = os.environ.get("WORKER_PHP", "php")  # e.g. a Herd/Laragon php.exe path

# Allowlisted commands. argv is fixed; "{root}" becomes the workspace path.
# paths=True: the model may append workspace file paths (validated). Everything
# else takes no arguments. These run project-defined code (test files, npm
# scripts, build wrappers) with the developer's permissions: trust level 1.
COMMANDS = {
    "pytest": {"argv": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], "paths": True, "timeout": 120},
    "cargo test": {"argv": ["cargo", "test", "--quiet"], "timeout": 600},
    "cargo check": {"argv": ["cargo", "check", "--quiet", "--all-targets"], "timeout": 600},
    "maven test": {"argv": ["{root}/mvnw.cmd", "-q", "-B", "test"], "timeout": 600},
    "gradle test": {"argv": ["{root}/gradlew.bat", "test", "-q", "--console=plain"], "timeout": 600},
    "npm test": {"argv": ["npm.cmd", "test", "--silent"], "timeout": 300},
    "npm run lint": {"argv": ["npm.cmd", "run", "lint", "--silent"], "timeout": 300},
    "tsc": {"argv": ["npx.cmd", "--no-install", "tsc", "--noEmit"], "timeout": 300},
    "php artisan test": {"argv": [PHP, "artisan", "test"], "paths": True, "timeout": 300},
    "pest": {"argv": [PHP, "vendor/bin/pest"], "paths": True, "timeout": 300},
}


def executable_for(name: str, root) -> str | None:
    """Resolved program for a command, or None if it isn't installed / has no wrapper."""
    prog = COMMANDS[name]["argv"][0].replace("{root}", str(root))
    return prog if Path(prog).is_file() else shutil.which(prog)


def run_command(root, name: str, paths: list[str], restricted: list[str], env: dict | None = None) -> dict:
    if name not in COMMANDS:
        raise PolicyError(f"command not allowed: {name}")
    spec = COMMANDS[name]
    if paths and not spec.get("paths"):
        raise PolicyError(f"{name} does not take paths; run it without arguments")
    exe = executable_for(name, root)
    if not exe:
        return {"exit_code": None, "stdout": "",
                "stderr": f"{spec['argv'][0]} not found (not installed, not on PATH, or no wrapper in the repo)"}
    args = [str(resolve_path(root, p, [], restricted)) for p in paths]
    argv = [exe] + [a.replace("{root}", str(root)) for a in spec["argv"][1:]] + args
    full_env = {**os.environ, "CI": "1", **(env or {})}  # CI=1 stops jest/vitest watch mode
    timeout = spec["timeout"]
    try:
        cp = subprocess.run(argv, cwd=root, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, env=full_env)
        return {"exit_code": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return {"exit_code": None, "stdout": out, "stderr": f"timed out after {timeout}s"}


def detect_commands(root) -> list[str]:
    """Best-guess check commands for a repo, used when a contract doesn't say."""
    r, found = Path(root), []
    if (r / "Cargo.toml").exists():
        found += ["cargo check", "cargo test"]
    if (r / "mvnw.cmd").exists():
        found.append("maven test")
    if (r / "gradlew.bat").exists():
        found.append("gradle test")
    if (r / "artisan").exists():
        found.append("php artisan test")
    elif (r / "vendor/bin/pest").exists():
        found.append("pest")
    if (r / "package.json").exists():
        import json
        scripts = json.loads((r / "package.json").read_text(encoding="utf-8")).get("scripts", {})
        if "test" in scripts:
            found.append("npm test")
        if "lint" in scripts:
            found.append("npm run lint")
        if (r / "tsconfig.json").exists():
            found.append("tsc")
    if any((r / f).exists() for f in ("pytest.ini", "pyproject.toml", "setup.cfg", "conftest.py")):
        found.append("pytest")
    return found
