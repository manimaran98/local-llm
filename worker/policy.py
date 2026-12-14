"""Workspace policy: path scoping, command allowlist, post-task scope check.

Globs use fnmatch semantics: `*` also matches `/`, so `src/*` covers nested
files. On Windows matching is case-insensitive (fnmatch uses normcase).
"""

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from worker import container, evidence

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


def change_kinds(root, allowed: list[str]) -> dict:
    """Changes vs HEAD split into created / modified / deleted (generated output left out)."""
    out = {"created": [], "modified": [], "deleted": []}
    for c, f in _status(root):
        if not _generated(c, f, allowed):
            kind = "created" if c == "??" or "A" in c else "deleted" if "D" in c else "modified"
            out[kind].append(f)
    return out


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
# junit: extra args that write a JUnit report to "{report}" (the run's folder, outside the
# worktree). junit_globs: where the tool itself writes reports, relative to the root.
COMMANDS = {
    "pytest": {"argv": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], "paths": True,
               "timeout": 120, "junit": ["--junitxml={report}/junit.xml"],
               "docker": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]},
    "cargo test": {"argv": ["cargo", "test", "--quiet"], "timeout": 600,
                   "docker": ["cargo", "test", "--quiet", "--offline"]},
    "cargo check": {"argv": ["cargo", "check", "--quiet", "--all-targets"], "timeout": 600,
                    "docker": ["cargo", "check", "--quiet", "--all-targets", "--offline"]},
    "maven test": {"argv": ["{root}/mvnw.cmd", "-q", "-B", "test"], "timeout": 600,
                   "junit_globs": ["**/target/surefire-reports/TEST-*.xml"],
                   "docker": ["sh", "./mvnw", "-q", "-B", "-o", "test"]},
    # --rerun: an up-to-date test task would "pass" in ~1 s without running anything (seen in M3).
    "gradle test": {"argv": ["{root}/gradlew.bat", "test", "--rerun", "-q", "--console=plain"], "timeout": 600,
                    "junit_globs": ["**/build/test-results/**/TEST-*.xml"],
                    "docker": ["sh", "./gradlew", "test", "--rerun", "-q", "--console=plain", "--offline"]},
    "npm test": {"argv": ["npm.cmd", "test", "--silent"], "timeout": 300,
                 "docker": ["npm", "test", "--silent"]},
    "npm run lint": {"argv": ["npm.cmd", "run", "lint", "--silent"], "timeout": 300,
                     "docker": ["npm", "run", "lint", "--silent"]},
    "tsc": {"argv": ["npx.cmd", "--no-install", "tsc", "--noEmit"], "timeout": 300,
            "docker": ["npx", "--no-install", "tsc", "--noEmit"]},
    "php artisan test": {"argv": [PHP, "artisan", "test"], "paths": True, "timeout": 300,
                         "junit": ["--log-junit", "{report}/junit.xml"], "docker": ["php", "artisan", "test"]},
    "pest": {"argv": [PHP, "vendor/bin/pest"], "paths": True, "timeout": 300,
             "junit": ["--log-junit", "{report}/junit.xml"], "docker": ["php", "vendor/bin/pest"]},
}


# Setup steps for container runners (environment.setup): install dependencies into the worktree
# before the model starts, OFFLINE from the lw-cache volume (`python -m worker.container prepare`
# fills it with network). Not model-callable. Host tasks link the checkout's folders instead.
SETUP = {
    "composer install": {"docker": ["composer", "install", "--no-interaction", "--no-progress", "--prefer-dist"],
                         "timeout": 600},
    "npm ci": {"docker": ["npm", "ci", "--offline", "--no-audit", "--no-fund"], "timeout": 600},
}


def _spec(name: str, setup: bool = False) -> dict | None:
    return COMMANDS.get(name) or (SETUP.get(name) if setup else None)


SELECT_RE = re.compile(r"^[A-Za-z0-9_.$#*,]{1,300}$")
# select: comma-separated test names/patterns, mapped to each runner's own filter flag.
SELECT = {
    "pytest": lambda xs: ["-k", " or ".join(xs)],
    "cargo test": lambda xs: ["--", *xs],
    "maven test": lambda xs: ["-Dtest=" + ",".join(xs), "-Dsurefire.failIfNoSpecifiedTests=false"],
    "gradle test": lambda xs: [a for x in xs for a in ("--tests", x.replace("#", "."))],
    "php artisan test": lambda xs: ["--filter", "|".join(xs)],
    "pest": lambda xs: ["--filter", "|".join(xs)],
}


def _selection(name: str, root, select, module) -> tuple[dict, list[str]]:
    """Validated select/module -> ({argv element: replacement}, extra args). Raises PolicyError."""
    swap, extra = {}, []
    if module:
        from worker.detect import modules
        if name not in ("maven test", "gradle test"):
            raise PolicyError(f"{name} does not take a module")
        found = modules(root)
        if module not in found:
            raise PolicyError(f"unknown module {module!r}; modules: {found}")
        if name == "maven test":
            extra += ["-pl", module, "-am"]
        else:
            swap["test"] = f":{module}:test"
    if select:
        if name not in SELECT:
            raise PolicyError(f"{name} does not take select; it does for: {sorted(SELECT)}")
        if not isinstance(select, str) or not SELECT_RE.match(select):
            raise PolicyError("select: comma-separated names, only letters, digits and _ . $ # *")
        extra += SELECT[name]([x for x in select.split(",") if x])
    return swap, extra


def runnable_in_docker(name: str, root) -> bool:
    """A command can run in the docker runner: it has a container argv and any wrapper it calls exists."""
    inner = _spec(name, setup=True).get("docker")
    return bool(inner) and all((Path(root) / a[2:]).is_file() for a in inner if a.startswith("./"))


def executable_for(name: str, root) -> str | None:
    """Resolved program for a command, or None if it isn't installed / has no wrapper."""
    prog = COMMANDS[name]["argv"][0].replace("{root}", str(root))
    return prog if Path(prog).is_file() else shutil.which(prog)


def _reports(root, spec) -> dict:
    return {f: f.stat().st_mtime_ns for g in spec.get("junit_globs", []) for f in Path(root).glob(g)}


def run_command(root, name: str, paths: list[str], restricted: list[str], env: dict | None = None,
                run_dir=None, cancel=None, runner: dict | None = None, select: str | None = None,
                module: str | None = None) -> dict:
    """Run an allowlisted command and return its evidence. With `run_dir`, full stdout/stderr
    and JUnit reports are kept there (outside the worktree) and test counts are parsed.
    Setting `cancel` (threading.Event) kills the command's process tree within ~0.5 s.
    `runner` {"runner": "docker", "image", "task", ...} runs it in a container (worker/container.py).
    `select` filters tests by name (SELECT); `module` picks one Maven/Gradle sub-project."""
    docker = (runner or {}).get("runner") in ("docker", "compose")
    spec = _spec(name, setup=docker)  # setup steps run only in containers
    if spec is None:
        raise PolicyError(f"command not allowed: {name}")
    if paths and not spec.get("paths"):
        raise PolicyError(f"{name} does not take paths; run it without arguments")
    ev = {"command": name, "cwd": str(root), "argv": None, "exit_code": None, "timed_out": False, "cancelled": False,
          "duration_s": 0.0, "stdout": "", "stderr": "", "tests": {"source": "none"},
          "run_dir": str(run_dir) if run_dir else None, "runner": "host", "select": select, "module": module}
    swap, sel = _selection(name, root, select, module)
    if docker and not runnable_in_docker(name, root):
        ev["stderr"] = f"{name} cannot run in the docker runner (no container command, or its wrapper is missing)"
        return ev
    exe = None if docker else executable_for(name, root)
    if not docker and not exe:
        ev["stderr"] = f"{spec['argv'][0]} not found (not installed, not on PATH, or no wrapper in the repo)"
        return ev
    real = [resolve_path(root, p, [], restricted) for p in paths]
    report = []
    if run_dir:
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        where = container.REPORT if docker else str(run_dir)
        report = [a.replace("{report}", where) for a in spec.get("junit", [])]
    name_in_docker = None
    if docker:  # paths as the container sees them: the worktree is mounted at /work
        args = [f"{container.WORK}/{q.relative_to(Path(root).resolve()).as_posix()}" for q in real]
        name_in_docker = container.container_name(runner["task"], int.from_bytes(os.urandom(3), "big"))
        inner = [swap.get(a, a) for a in spec["docker"]] + report + args + sel
        argv = container.argv(runner, root, inner, name_in_docker, runner["task"], run_dir,
                              network=runner.get("network", "none"))
        ev.update(runner=runner["runner"], image=runner["image"], container=name_in_docker)
    else:
        args = [str(q) for q in real]
        argv = [exe] + [swap.get(a, a).replace("{root}", str(root)) for a in spec["argv"][1:]] + report + args + sel
    # CI=1 stops jest/vitest watch mode; no bytecode keeps __pycache__ out of the worktree.
    full_env = {**check_env(), "CI": "1", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    timeout = spec["timeout"]
    started = time.monotonic()
    before = _reports(root, spec)
    p = subprocess.Popen(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", env=full_env,
                         start_new_session=os.name != "nt")
    while True:  # retrying communicate() after TimeoutExpired loses no output
        try:
            out, err = p.communicate(timeout=0.5)
            ev.update(exit_code=p.returncode)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                ev.update(cancelled=True)
                err = "cancelled"
            elif time.monotonic() - started > timeout:
                ev.update(timed_out=True)
                err = f"timed out after {timeout}s"
            else:
                continue
            kill_tree(p)
            if name_in_docker:  # killing the docker client leaves the container running
                container.kill(name_in_docker)
            out, _ = p.communicate()
            break
    ev.update(argv=argv, stdout=out, stderr=err, duration_s=round(time.monotonic() - started, 2))
    if run_dir:
        (run_dir / "stdout.txt").write_text(out, encoding="utf-8")
        (run_dir / "stderr.txt").write_text(err, encoding="utf-8")
        # Reports in the tree count only if this run wrote or rewrote them. Compared with a snapshot,
        # not a time window: a window counted the previous back-to-back run's report (seen in M7).
        found = [f for f, m in _reports(root, spec).items() if before.get(f) != m]
        ev["tests"] = evidence.parse(name, out, sorted(run_dir.glob("*.xml")) + found)
    return ev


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
