import subprocess

import pytest

from worker.policy import PolicyError, resolve_path, run_command, scope_violations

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
