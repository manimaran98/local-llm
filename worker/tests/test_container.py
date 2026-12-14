"""Phase 5 M5: docker runner. Unit tests need no docker; integration tests use the local rust image."""

import subprocess
import sys

import pytest

from worker import container, policy
from worker.policy import run_command, runnable_in_docker
from worker.tasks import TaskError
from worker.tests.test_tasks import FakeClient, contract, mgr, repo  # noqa: F401 (fixture)

RUST = "rust:1.97"
HAS_RUST = container.available() and container.image_present(RUST)


def test_argv_is_locked_down(tmp_path):
    a = container.argv({"image": "img:1", "cpus": 3, "memory": "2g", "state": "s1"}, tmp_path,
                       ["cargo", "test"], "lw-T-1", "T-1", tmp_path / "runs")
    s = " ".join(a)
    for flag in ["--rm", "--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 1000:1000", "--pids-limit 2048", "--cpus 3", "--memory 2g", "--memory-swap 2g",
                 "--label local-worker.task=T-1", "--label local-worker.state=s1"]:
        assert flag in s, flag
    mounts = [a[i + 1] for i, x in enumerate(a) if x == "--mount"]
    assert [m.split(",dst=")[1] for m in mounts] == ["/work", "/cache", "/lw-report"]
    assert "docker.sock" not in s and "-v" not in a and "--privileged" not in a
    assert a[-3:] == ["img:1", "cargo", "test"]


@pytest.mark.parametrize("bad", ["a,b", "docker.sock"])
def test_mount_guard_refuses_odd_sources(tmp_path, bad):
    with pytest.raises(ValueError, match="refusing mount"):
        container.argv({"image": "i"}, tmp_path / bad, ["true"], "n", "t")


def test_run_command_maps_paths_and_reports_into_the_container(tmp_path, monkeypatch):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    seen = {}

    def fake_argv(env, root, inner, name, task, run_dir=None, **kw):
        seen.update(inner=inner, name=name)
        return [sys.executable, "-c", "print('1 passed in 0.1s')"]

    monkeypatch.setattr(policy.container, "argv", fake_argv)
    r = run_command(tmp_path, "pytest", ["tests/test_a.py"], [], run_dir=tmp_path.parent / "r1",
                    runner={"runner": "docker", "image": "py:3", "task": "T-1", "state": "s"})
    assert seen["inner"] == ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "--junitxml=/lw-report/junit.xml", "/work/tests/test_a.py"]
    assert seen["name"].startswith("lw-T-1-") and r["runner"] == "docker" and r["image"] == "py:3"
    assert r["exit_code"] == 0 and r["tests"]["passed"] == 1


def test_wrapper_commands_need_their_wrapper(tmp_path):
    assert not runnable_in_docker("maven test", tmp_path)
    (tmp_path / "mvnw").write_text("")
    assert runnable_in_docker("maven test", tmp_path) and runnable_in_docker("pytest", tmp_path)


@pytest.mark.parametrize("env, msg", [
    ({"runner": "vm"}, "environment must be"),
    ({"runner": "docker"}, "image is required"),
    ({"runner": "docker", "image": "x", "network": "host"}, "environment must be"),
    ({"runner": "docker", "image": "nope:404"}, "Pull it yourself"),
])
def test_environment_validated(tmp_path, repo, monkeypatch, env, msg):
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(container, "image_present", lambda image: False)
    with pytest.raises(TaskError, match=msg):
        mgr(tmp_path, FakeClient()).submit(contract(repo, environment=env))


def test_sweep_only_touches_its_own_state_dir(monkeypatch):
    calls = []
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(container.subprocess, "run",
                        lambda a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    container.sweep("abc")
    assert "label=local-worker.state=abc" in calls[0]


# ---------- integration: real containers from the local rust image (no downloads) ----------

needs_rust = pytest.mark.skipif(not HAS_RUST, reason=f"docker or local image {RUST} not available")


def _run(tmp_path, *cmd):
    a = container.argv({"image": RUST}, tmp_path, list(cmd), "lw-itest", "itest")
    return subprocess.run(a, capture_output=True, text=True, timeout=120)


@needs_rust
def test_container_has_no_network(tmp_path):
    r = _run(tmp_path, "sh", "-c", "curl -sS -m 5 https://example.com")
    assert r.returncode != 0 and "resolve" in r.stderr.lower()


@needs_rust
def test_container_root_fs_is_read_only_but_worktree_is_writable(tmp_path):
    container.ensure_cache(RUST)
    assert _run(tmp_path, "sh", "-c", "touch /etc/lw-probe").returncode != 0
    r = _run(tmp_path, "sh", "-c", "id -u && touch /work/written && touch /cache/home/ok")
    assert r.returncode == 0 and r.stdout.strip() == "1000" and (tmp_path / "written").exists()


@needs_rust
def test_cargo_test_in_docker_with_counts(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n')
    (tmp_path / "src" / "lib.rs").write_text("#[test] fn a() {}\n#[test] fn b() { assert_eq!(1, 2) }\n")
    container.ensure_cache(RUST)
    r = run_command(tmp_path, "cargo test", [], [], run_dir=tmp_path.parent / f"{tmp_path.name}-runs",
                    runner={"runner": "docker", "image": RUST, "task": "itest", "state": "itest"})
    assert r["exit_code"] == 101 and (r["tests"]["passed"], r["tests"]["failed"]) == (1, 1), r["stderr"][-500:]


@needs_rust
def test_memory_limit_is_enforced(tmp_path):
    a = container.argv({"image": RUST, "memory": "64m"}, tmp_path, ["sh", "-c", "exec tail /dev/zero"],
                       "lw-itest-mem", "itest")
    r = subprocess.run(a, capture_output=True, text=True, timeout=120)
    assert r.returncode == 137, (r.returncode, r.stderr)  # 128 + SIGKILL: the OOM killer
