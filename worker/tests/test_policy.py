import os
import subprocess
import sys
import time

import pytest

from worker.policy import (COMMANDS, PolicyError, changed_files, check_env, generated_files, resolve_path,
                           run_command, scope_violations)

ALLOWED = ["src/*", "tests/*"]
RESTRICTED = ["secrets/*"]


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "k.txt").write_text("s")
    (tmp_path / "README.md").write_text("hi")
    return tmp_path


def test_allowed_write(ws):
    assert resolve_path(ws, "src/a.py", ALLOWED, RESTRICTED, write=True) == (ws / "src/a.py").resolve()


def test_read_outside_allowed_but_inside_root_ok(ws):
    resolve_path(ws, "README.md", ALLOWED, RESTRICTED)


@pytest.mark.parametrize("bad", ["../x.py", "src/../../x.py", "C:/Windows/win.ini"])
def test_traversal_and_absolute_rejected(ws, bad):
    with pytest.raises(PolicyError, match="outside"):
        resolve_path(ws, bad, ALLOWED, RESTRICTED)


def test_write_outside_allowed_rejected(ws):
    with pytest.raises(PolicyError, match="allowed_paths"):
        resolve_path(ws, "README.md", ALLOWED, RESTRICTED, write=True)


@pytest.mark.parametrize("bad", ["secrets/k.txt", ".git/config", ".env", "SRC/../Secrets/K.txt"])
def test_restricted_rejected(ws, bad):
    with pytest.raises(PolicyError, match="restricted"):
        resolve_path(ws, bad, ALLOWED + ["*"], RESTRICTED, write=True)


def test_junction_escape_rejected(ws, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    link = ws / "src" / "link"
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
    if r.returncode != 0:
        pytest.skip("cannot create junction")
    with pytest.raises(PolicyError, match="outside"):
        resolve_path(ws, "src/link/evil.py", ALLOWED, RESTRICTED, write=True)


def test_scope_violations(ws):
    git = lambda *a: subprocess.run(["git", *a], cwd=ws, check=True, capture_output=True)
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    (ws / "src" / "a.py").write_text("x = 2\n")
    (ws / "src" / "new.py").write_text("")
    (ws / "README.md").write_text("changed")
    (ws / "secrets" / "k.txt").write_text("leak")
    assert sorted(scope_violations(ws, ALLOWED, RESTRICTED)) == ["README.md", "secrets/k.txt"]


def test_new_cargo_lock_tolerated_but_modified_one_is_not(ws):
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                    cwd=ws, check=True, capture_output=True)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    (ws / "Cargo.lock").write_text("generated")
    assert scope_violations(ws, ALLOWED, RESTRICTED) == []
    git("add", "Cargo.lock")
    git("commit", "-qm", "track lock")
    (ws / "Cargo.lock").write_text("deps changed")
    assert scope_violations(ws, ALLOWED, RESTRICTED) == ["Cargo.lock"]


def test_command_allowlist(ws):
    with pytest.raises(PolicyError, match="not allowed"):
        run_command(ws, "powershell", [], RESTRICTED)
    with pytest.raises(PolicyError, match="outside"):
        run_command(ws, "pytest", ["../.."], RESTRICTED)


@pytest.mark.parametrize("bad", ["backend/.env", "a/b/.env.local", "config/auth.json", "keys/store.jks",
                                 "src/main/resources/application-prod.yml", "home/id_rsa"])
def test_nested_secrets_restricted(ws, bad):
    with pytest.raises(PolicyError, match="restricted"):
        resolve_path(ws, bad, ["*"], [])


def test_generated_output_tolerated_but_not_hidden(ws):
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                    cwd=ws, check=True, capture_output=True)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    for f in ["target/classes/A.class", "tests/__pycache__/t.pyc", "src/build/new.py", "build/.env"]:
        (ws / f).parent.mkdir(parents=True, exist_ok=True)
        (ws / f).write_text("x")
    assert sorted(generated_files(ws, ALLOWED)) == ["target/classes/A.class"]
    # tests/* and src/* are allowed: anything there could be the model's work, so it stays visible
    assert sorted(changed_files(ws, ALLOWED)) == ["build/.env", "src/build/new.py", "tests/__pycache__/t.pyc"]
    assert scope_violations(ws, ALLOWED, RESTRICTED) == ["build/.env"]  # restricted is never excused


def test_check_env_drops_secrets_keeps_toolchain(monkeypatch):
    monkeypatch.setenv("LW_SECRET_TOKEN", "s3cret")
    monkeypatch.setenv("LW_KEEP", "1")
    assert "LW_SECRET_TOKEN" not in check_env() and "PATH" in {k.upper() for k in check_env()}
    monkeypatch.setenv("WORKER_ENV_PASSTHROUGH", "lw_keep, other")
    assert check_env()["LW_KEEP"] == "1"


def test_pytest_runs_without_host_secrets_or_bytecode(ws, monkeypatch):
    monkeypatch.setenv("LW_SECRET_TOKEN", "s3cret")
    (ws / "test_env.py").write_text("import os\ndef test_env():\n"
                                    "    assert 'LW_SECRET_TOKEN' not in os.environ\n"
                                    "    assert os.environ['PYTHONDONTWRITEBYTECODE'] == '1'\n")
    r = run_command(ws, "pytest", ["test_env.py"], [])
    assert r["exit_code"] == 0, r["stdout"] + r["stderr"]
    assert not list(ws.rglob("__pycache__"))


def _alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_timeout_kills_grandchild(ws, monkeypatch):
    script = ("import subprocess, sys, time\n"
              "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "open('child.pid', 'w').write(str(c.pid)); time.sleep(60)\n")
    monkeypatch.setitem(COMMANDS, "sleeper", {"argv": [sys.executable, "-c", script], "timeout": 3})
    start = time.monotonic()
    r = run_command(ws, "sleeper", [], [])
    assert r["exit_code"] is None and "timed out" in r["stderr"]
    assert time.monotonic() - start < 20  # an orphan holding the pipes would block until it exits
    assert not _alive(int((ws / "child.pid").read_text()))
