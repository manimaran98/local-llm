"""Docker runner: check commands in a throwaway, locked-down container on the task worktree.

    contract "environment": {"runner": "docker", "image": "eclipse-temurin:21-jdk", "cpus": 2, "memory": "4g"}

Each command runs in `docker run --rm` with no network, a read-only root filesystem (writable
/tmp tmpfs), all capabilities dropped, no privilege escalation, a non-root user, CPU/memory/
process limits, and exactly three mounts: the worktree (/work), the run's report folder
(/lw-report) and the shared dependency cache volume (/cache, HOME lives there). Never the
Docker socket, never the developer's checkout.

The worker never downloads: the image must already be present (`docker pull` is the
developer's call) and dependencies come from the cache volume, which `python -m
worker.container prepare` fills with network on (also the developer's call).
"""

import argparse
import re
import shutil
import subprocess
from pathlib import Path

CACHE_VOLUME = "lw-cache"
WORK, REPORT, CACHE = "/work", "/lw-report", "/cache"
UID = "1000:1000"
LABEL = "local-worker.task"
STATE_LABEL = "local-worker.state"  # which state dir (TaskManager) owns the container
KEYS = {"runner", "image", "cpus", "memory", "env", "services", "setup"}  # services: compose runner only
DEFAULTS = {"cpus": 2, "memory": "4g"}


def available() -> bool:
    return shutil.which("docker") is not None


def image_present(image: str) -> bool:
    return subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0


def _mounts(root, run_dir) -> list[str]:
    """--mount specs, checked by the guard: the worktree, the report folder, the cache volume, nothing else."""
    root = str(Path(root).resolve())
    allowed = {root, CACHE_VOLUME} | ({str(Path(run_dir).resolve())} if run_dir else set())
    specs = [("bind", root, WORK), ("volume", CACHE_VOLUME, CACHE)]
    if run_dir:
        specs.append(("bind", str(Path(run_dir).resolve()), REPORT))
    for kind, src, _ in specs:
        if src not in allowed or "," in src or "docker.sock" in src.lower():
            raise ValueError(f"refusing mount source: {src}")
    return [f"type={kind},src={src},dst={dst}" for kind, src, dst in specs]


def argv(env: dict, root, inner: list[str], name: str, task: str, run_dir=None, network: str = "none",
         user: str = UID) -> list[str]:
    """`docker run` argv for one check command. `inner` is the command inside the container."""
    cfg = {**DEFAULTS, **env}
    out = ["docker", "run", "--rm", "--name", name, "--label", f"{LABEL}={task}",
           "--label", f"{STATE_LABEL}={env.get('state', '')}",
           "--network", network, "--cpus", str(cfg["cpus"]), "--memory", str(cfg["memory"]),
           "--memory-swap", str(cfg["memory"]),  # same value = no swap; the default allows twice --memory
           "--pids-limit", "2048", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--read-only", "--tmpfs", "/tmp:rw,exec,size=1g", "--user", user, "-w", WORK,
           "-e", "CI=1", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"HOME={CACHE}/home",
           "-e", f"CARGO_HOME={CACHE}/home/.cargo", "-e", f"COMPOSER_HOME={CACHE}/composer",
           "-e", f"npm_config_cache={CACHE}/npm"]
    if network != "bridge":  # offline (none, or a compose internal network): don't wait on timeouts
        out += ["-e", "COMPOSER_DISABLE_NETWORK=1"]
    for k, v in (env.get("env") or {}).items():  # contract test env (validated: strings, no secrets)
        out += ["-e", f"{k}={v}"]
    for m in _mounts(root, run_dir):
        out += ["--mount", m]
    return out + [cfg["image"]] + inner


def container_name(task: str, n: int) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", f"lw-{task}-{n}")


def ensure_cache(image: str) -> None:
    """Make the cache volume writable for the non-root user (no network, local image only)."""
    subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", "0",
                    "--mount", f"type=volume,src={CACHE_VOLUME},dst={CACHE}", image,
                    "sh", "-c", f"mkdir -p {CACHE}/home && chown -R {UID} {CACHE}"],
                   check=True, capture_output=True)


def kill(name: str) -> None:
    subprocess.run(["docker", "kill", name], capture_output=True)


def sweep(state: str) -> list[str]:
    """Remove the containers left by tasks of one state dir. Call only while holding that state
    dir's runner lock: other state dirs (another worker, a benchmark) may have tasks running."""
    if not available():
        return []
    ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={STATE_LABEL}={state}"],
                         capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", "-v", *ids], capture_output=True)
    return ids


if __name__ == "__main__":  # developer-run: fill the dependency cache, WITH network
    from worker.policy import COMMANDS, SETUP
    ap = argparse.ArgumentParser(description="Fill the lw-cache volume by running a check command once "
                                             "with network (downloads dependencies).")
    ap.add_argument("action", choices=["prepare"])
    ap.add_argument("repository_root")
    ap.add_argument("image")
    ap.add_argument("command", choices=sorted([n for n, s in COMMANDS.items() if "docker" in s] + list(SETUP)))
    a = ap.parse_args()
    ensure_cache(a.image)
    inner = [x for x in {**COMMANDS, **SETUP}[a.command]["docker"] if x not in ("-o", "--offline")]  # online
    cp = subprocess.run(argv({"image": a.image}, a.repository_root, inner, f"lw-prepare-{a.command.replace(' ', '-')}",
                             "prepare", network="bridge"))
    raise SystemExit(cp.returncode)
