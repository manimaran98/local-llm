"""Compose runner: the docker runner plus throwaway dependency services (a database, a cache).

    contract "environment": {"runner": "compose", "image": "python:3.13",
        "env": {"DATABASE_URL": "postgresql://app:app@db/app"},          # test container env, no secrets
        "services": {"db": {"image": "postgres:16-alpine",
                            "env": {"POSTGRES_PASSWORD": "app", "POSTGRES_USER": "app"},
                            "mounts": [{"src": "db/init", "dst": "/docker-entrypoint-initdb.d"}],
                            "ready": ["pg_isready", "-U", "app"]}}}

The project's own compose files are never used: the worker writes its own compose file per task
from the contract, so nothing can publish a port, read an env_file from the developer's checkout,
mount the Docker socket, build or pull an image. Services sit on an internal network (no egress, no
host access) shared only with the task's test containers, mount only read-only folders of the
worktree, and are removed with their volumes (`down -v`) when the task ends, however it ends.
"""

import json
import re
import subprocess
from pathlib import Path, PurePosixPath

from worker import container
from worker.policy import is_restricted

SERVICE_KEYS = {"image", "env", "mounts", "ready"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
LIMITS = {"cpus": 1, "mem_limit": "1g", "memswap_limit": "1g", "pids_limit": 512}
WAIT_S = 120


def project(task: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "-", f"lw-{task.lower()}")


def _strs(d) -> bool:
    return isinstance(d, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in d.items())


def _mount_src(root, src: str, restricted) -> str:
    root = Path(root).resolve()
    p = (root / src).resolve()  # resolve: a junction or symlink must not lead out of the worktree
    if Path(src).is_absolute() or (p != root and root not in p.parents):
        raise ValueError(f"service mount {src!r} must be a folder inside the repository")
    if is_restricted(Path(src).as_posix(), list(restricted)) or "docker.sock" in src.lower() or "," in str(p):
        raise ValueError(f"service mount {src!r} is restricted")
    return str(p)


def validate(env: dict, root, restricted=(), services=True) -> None:
    """Raise ValueError unless `env` is a usable environment for the repository `root`:
    env of strings, and (services=True) a valid, non-empty `services` with local images."""
    if not _strs(env.get("env", {})):
        raise ValueError("environment.env must be an object of string values")
    if not services:
        return
    svcs = env.get("services")
    if not isinstance(svcs, dict) or not svcs:
        raise ValueError("environment.services must be a non-empty object for the compose runner")
    for name, s in svcs.items():
        if not NAME_RE.match(name):
            raise ValueError(f"service name {name!r}: lowercase letters, digits, _ and -")
        if not isinstance(s, dict) or set(s) - SERVICE_KEYS or not isinstance(s.get("image"), str):
            raise ValueError(f"service {name}: needs image, optional keys {sorted(SERVICE_KEYS)}")
        if not _strs(s.get("env", {})):
            raise ValueError(f"service {name}: env must be an object of string values")
        r = s.get("ready", [])
        if not (isinstance(r, list) and all(isinstance(x, str) for x in r)):
            raise ValueError(f"service {name}: ready must be a command as a list of strings")
        for m in s.get("mounts", []):
            if not (isinstance(m, dict) and set(m) == {"src", "dst"} and isinstance(m["src"], str)
                    and isinstance(m["dst"], str) and PurePosixPath(m["dst"]).is_absolute()):
                raise ValueError(f"service {name}: mounts are [{{'src': repo folder, 'dst': /absolute}}]")
            _mount_src(root, m["src"], restricted)
        if not container.image_present(s["image"]):
            raise ValueError(f"image {s['image']} is not present locally; the worker never downloads. "
                             f"Pull it yourself: docker pull {s['image']}")


def spec(env: dict, root, restricted=()) -> dict:
    """The compose file (as a dict) for one task. Only keys built here, nothing from the project."""
    proj, labels = project(env["task"]), {container.LABEL: env["task"], container.STATE_LABEL: env["state"]}
    out = {"name": proj, "networks": {"lw": {"name": proj, "internal": True, "labels": labels}}, "services": {}}
    for name, s in env["services"].items():
        svc = {"image": s["image"], "pull_policy": "never", "environment": s.get("env", {}),
               "networks": ["lw"], "labels": labels, "security_opt": ["no-new-privileges:true"], **LIMITS,
               "volumes": [{"type": "bind", "source": _mount_src(root, m["src"], restricted),
                            "target": m["dst"], "read_only": True} for m in s.get("mounts", [])]}
        if s.get("ready"):
            svc["healthcheck"] = {"test": ["CMD", *s["ready"]], "interval": "1s", "timeout": "5s",
                                  "retries": WAIT_S, "start_period": "2s"}
        out["services"][name] = svc
    return out


def _compose(file, *args, timeout=WAIT_S + 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", "-f", str(file), *args],
                          capture_output=True, text=True, timeout=timeout)


def up(env: dict, root, file, restricted=()) -> None:
    """Write the compose file and start the services, waiting until healthy. Raises on failure."""
    Path(file).write_text(json.dumps(spec(env, root, restricted), indent=1), encoding="utf-8")
    cp = _compose(file, "up", "-d", "--wait", "--wait-timeout", str(WAIT_S), "--pull", "never",
                  "--no-build", "--quiet-pull")
    if cp.returncode:
        down(file)
        raise RuntimeError(f"services did not start: {(cp.stderr or cp.stdout).strip()[-1500:]}")


def down(file) -> None:
    """Remove the task's services, network and volumes. Safe to call twice or with no file."""
    if Path(file).is_file():
        try:  # called from finally blocks and recovery: never raise
            _compose(file, "down", "-v", "--remove-orphans", "--timeout", "5", timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass
