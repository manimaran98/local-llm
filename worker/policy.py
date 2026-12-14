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

# Always off-limits, whatever the task contract says. Each name is listed bare (repo root)
# and as "*/name" (any depth; fnmatch's * crosses "/").
_SECRETS = [".env", ".env.*", "auth.json", "id_rsa*", "id_ed25519*", "application-prod*.*",
            "*.pem", "*.key", "*.p12", "*.pfx", "*.jks"]
ALWAYS_RESTRICTED = [".git", ".git/*"] + _SECRETS + [f"*/{p}" for p in _SECRETS]


class PolicyError(Exception):
    pass


def _matches(rel: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, g) for g in globs)


def is_restricted(rel: str, restricted: list[str]) -> bool:
    return _matches(rel, restricted + ALWAYS_RESTRICTED)


def atomic_write(p: Path, text: str) -> None:
    """Write via a temp file + rename, so a crash never leaves a half-written file."""
    tmp = p.with_name(f".{p.name}.lw-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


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
    if is_restricted(r, restricted):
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


# Output a check command creates in repos that don't gitignore it: a lock file (`cargo test`
# on a library) or a build/cache folder. Tolerated only when NEW (untracked, or intent-to-add
# from an earlier diff) and outside allowed_paths, so nothing the model can write is ever hidden.
# A modified tracked file here (e.g. Cargo.lock) means dependencies changed: still a violation.
GENERATED_IF_NEW = {"Cargo.lock"}
GENERATED_DIRS = {"__pycache__", ".pytest_cache", "target", "build", ".gradle"}


def _generated(code: str, f: str, allowed: list[str]) -> bool:
    return (code in ("??", " A") and not _matches(f, allowed) and not is_restricted(f, [])
            and (f in GENERATED_IF_NEW or bool(GENERATED_DIRS & set(f.split("/")[:-1]))))


def changed_files(root, allowed: list[str] | None = None) -> list[str]:
    """Tracked and untracked changes vs HEAD, as repo-relative posix paths.
    With `allowed`, generated output (see _generated) is left out."""
    return [f for c, f in _status(root) if allowed is None or not _generated(c, f, allowed)]


def generated_files(root, allowed: list[str]) -> list[str]:
    return [f for c, f in _status(root) if _generated(c, f, allowed)]


def untracked_files(root, allowed: list[str]) -> list[str]:
    """New files that belong in the diff (generated output excluded)."""
    return [f for c, f in _status(root) if c == "??" and not _generated(c, f, allowed)]


def scope_violations(root, allowed: list[str], restricted: list[str]) -> list[str]:
    """Changed files that fall outside allowed_paths or inside restricted_paths."""
    return [f for code, f in _status(root)
            if is_restricted(f, restricted)
            or (not _matches(f, allowed) and not _generated(code, f, allowed))]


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
    # CI=1 stops jest/vitest watch mode; no bytecode keeps __pycache__ out of the worktree.
    full_env = {**check_env(), "CI": "1", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    timeout = spec["timeout"]
    p = subprocess.Popen(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", env=full_env,
                         start_new_session=os.name != "nt")
    try:
        out, err = p.communicate(timeout=timeout)
        return {"exit_code": p.returncode, "stdout": out, "stderr": err}
    except subprocess.TimeoutExpired:
        kill_tree(p)
        out, _ = p.communicate()
        return {"exit_code": None, "stdout": out, "stderr": f"timed out after {timeout}s"}


# Environment passed to check commands: what toolchains need to start, nothing else, so the
# developer's API keys and tokens never reach test code. Extend with WORKER_ENV_PASSTHROUGH
# (comma-separated names) when a project needs more.
ENV_ALLOW = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "OS", "TEMP", "TMP", "TMPDIR",
    "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "LANG", "LC_ALL", "TZ", "JAVA_HOME", "GRADLE_USER_HOME", "MAVEN_OPTS", "CARGO_HOME", "RUSTUP_HOME",
    "NVM_HOME", "NVM_SYMLINK", "VIRTUAL_ENV",
}


def check_env() -> dict:
    allow = ENV_ALLOW | {n.strip().upper() for n in os.environ.get("WORKER_ENV_PASSTHROUGH", "").split(",")}
    return {k: v for k, v in os.environ.items() if k.upper() in allow}


def kill_tree(p: subprocess.Popen) -> None:
    """Kill a process and all its descendants (mvnw.cmd -> java, npm.cmd -> node)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    p.kill()  # no-op if already gone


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
