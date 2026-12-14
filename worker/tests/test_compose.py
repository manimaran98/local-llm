"""Phase 5 M6: compose runner. Unit tests need no docker; integration tests use the local postgres image."""

import json
import subprocess
import time

import pytest

from worker import compose, container
from worker.tasks import TaskError
from worker.tests.test_tasks import FakeClient, call, contract, mgr, reply, repo  # noqa: F401 (fixture)
from worker.tests.test_reliability import task_json

PG = "postgres:16-alpine"
HAS_PG = container.available() and container.image_present(PG)
DB = {"image": PG, "env": {"POSTGRES_PASSWORD": "app", "POSTGRES_USER": "app"},
      "ready": ["pg_isready", "-U", "app"]}


def env(services=None, **kw):
    return {"runner": "compose", "image": PG, "task": "T-1", "state": "s1",
            "services": services or {"db": DB}, **kw}


@pytest.fixture
def images_present(monkeypatch):
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(container, "image_present", lambda image: True)


def test_spec_is_built_only_from_safe_keys(tmp_path):
    (tmp_path / "db").mkdir()
    s = compose.spec(env({"db": {**DB, "mounts": [{"src": "db", "dst": "/init"}]}}), tmp_path)
    net = s["networks"]["lw"]
    assert s["name"] == net["name"] == "lw-t-1" and net["internal"] is True
    db = s["services"]["db"]
    assert db["pull_policy"] == "never" and db["networks"] == ["lw"] and db["mem_limit"] == "1g"
    assert db["labels"] == {container.LABEL: "T-1", container.STATE_LABEL: "s1"}
    assert db["volumes"] == [{"type": "bind", "source": str((tmp_path / "db").resolve()), "target": "/init",
                              "read_only": True}]
    assert db["healthcheck"]["test"] == ["CMD", "pg_isready", "-U", "app"]
    for k in ("ports", "env_file", "build", "privileged", "network_mode", "volumes_from", "extends"):
        assert k not in db


@pytest.mark.parametrize("services, msg", [
    ({}, "non-empty"),
    ({"DB": DB}, "service name"),
    ({"db": {**DB, "ports": ["5432:5432"]}}, "needs image"),
    ({"db": {**DB, "build": "."}}, "needs image"),
    ({"db": {"env": {}}}, "needs image"),
    ({"db": {**DB, "env": {"N": 1}}}, "string values"),
    ({"db": {**DB, "ready": "pg_isready"}}, "list of strings"),
    ({"db": {**DB, "mounts": [{"src": "..", "dst": "/x"}]}}, "inside the repository"),
    ({"db": {**DB, "mounts": [{"src": "C:/Windows", "dst": "/x"}]}}, "inside the repository"),
    ({"db": {**DB, "mounts": [{"src": ".git", "dst": "/x"}]}}, "restricted"),
    ({"db": {**DB, "mounts": [{"src": "conf/.env", "dst": "/x"}]}}, "restricted"),
    ({"db": {**DB, "mounts": [{"src": "db", "dst": "rel"}]}}, "mounts are"),
    ({"db": {**DB, "mounts": [{"src": "db", "dst": "/x", "read_only": False}]}}, "mounts are"),
])
def test_bad_services_are_refused(tmp_path, images_present, services, msg):
    with pytest.raises(ValueError, match=msg):
        compose.validate({"services": services}, tmp_path)


def test_contract_restricted_paths_apply_to_mounts(tmp_path, images_present):
    with pytest.raises(ValueError, match="restricted"):
        compose.validate({"services": {"db": {**DB, "mounts": [{"src": "secrets", "dst": "/s"}]}}},
                         tmp_path, ["secrets"])


def test_service_images_must_be_local(tmp_path, monkeypatch):
    monkeypatch.setattr(container, "image_present", lambda image: False)
    with pytest.raises(ValueError, match="Pull it yourself"):
        compose.validate({"services": {"db": DB}}, tmp_path)


def test_test_container_gets_env_and_the_task_network(tmp_path):
    a = container.argv({"image": "i", "env": {"PGHOST": "db"}}, tmp_path, ["true"], "n", "t", network="lw-t-1")
    assert a[a.index("--network") + 1] == "lw-t-1" and "PGHOST=db" in a


@pytest.mark.parametrize("environment, msg", [
    ({"runner": "compose", "image": PG}, "services must be"),
    ({"runner": "docker", "image": PG, "services": {"db": DB}}, "services needs"),
    ({"runner": "docker", "image": PG, "env": {"A": 1}}, "string values"),
])
def test_task_environment_validated(tmp_path, repo, images_present, environment, msg):
    with pytest.raises(TaskError, match=msg):
        mgr(tmp_path, FakeClient()).submit(contract(repo, environment=environment))


def _compose_task(tmp_path, repo, monkeypatch, client, up=None):
    calls = []
    monkeypatch.setattr(container, "ensure_cache", lambda image: None)
    monkeypatch.setattr(compose, "up", up or (lambda e, root, f, r: calls.append(("up", e["network"]))))
    monkeypatch.setattr(compose, "down", lambda f: calls.append(("down", f.name)))
    m = mgr(tmp_path, client)
    m.submit(contract(repo, environment={"runner": "compose", "image": PG, "services": {"db": DB}},
                      verification={"required": []}))
    m.wait(10)
    return m, calls


def test_services_start_before_the_model_and_stop_after(tmp_path, repo, monkeypatch, images_present):
    m, calls = _compose_task(tmp_path, repo, monkeypatch, FakeClient(reply(call("finish", summary="done"))))
    assert calls == [("up", "lw-t-1"), ("down", "compose.json")]
    assert m.result("T-1")["status"] == "finished"


def test_services_that_fail_to_start_end_the_task_and_are_removed(tmp_path, repo, monkeypatch, images_present):
    def boom(*a):
        raise RuntimeError("services did not start: db unhealthy")

    m, calls = _compose_task(tmp_path, repo, monkeypatch, FakeClient(), up=boom)
    r = m.result("T-1")
    assert r["status"] == "error" and "db unhealthy" in r["error"] and calls == [("down", "compose.json")]


def test_recovery_takes_down_an_interrupted_tasks_services(tmp_path, repo, monkeypatch, images_present):
    _compose_task(tmp_path, repo, monkeypatch, FakeClient(reply(call("finish", summary="done"))))
    t = task_json(tmp_path)
    t["status"] = "running"  # as if the server was killed mid-task
    (tmp_path / "state" / "tasks" / "T-1" / "task.json").write_text(json.dumps(t), encoding="utf-8")
    calls = []
    monkeypatch.setattr(compose, "down", lambda f: calls.append(f.name))
    mgr(tmp_path, FakeClient())
    assert calls == ["compose.json"] and task_json(tmp_path)["status"] == "interrupted"


# ---------- integration: real services from the local postgres image (no downloads) ----------

needs_pg = pytest.mark.skipif(not HAS_PG, reason=f"docker or local image {PG} not available")


def _leftovers(state):
    q = lambda *a: subprocess.run(["docker", *a, "-q", "--filter", f"label={container.STATE_LABEL}={state}"],
                                  capture_output=True, text=True).stdout.split()
    return q("ps", "-a") + q("network", "ls")


@needs_pg
def test_live_service_reachable_internal_only_and_removed(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "01.sql").write_text("create table t (x int); insert into t values (1), (2);")
    e = env({"db": {**DB, "mounts": [{"src": "db", "dst": "/docker-entrypoint-initdb.d"}]}},
            task="itest-compose", state="itest-compose", env={"PGPASSWORD": "app"})
    f = tmp_path / "compose.json"
    try:
        compose.up(e, tmp_path, f)
        run = lambda *cmd: subprocess.run(
            container.argv(e, tmp_path, list(cmd), "lw-itest-compose-1", e["task"], network=compose.project(e["task"])),
            capture_output=True, text=True, timeout=120)
        r = run("psql", "-h", "db", "-U", "app", "-tAc", "select sum(x) from t")
        assert r.returncode == 0 and r.stdout.strip() == "3", r.stderr  # init script mounted, DNS by service name
        r = run("sh", "-c", "wget -q -T 5 -O- http://1.1.1.1 || echo NOEGRESS")
        assert "NOEGRESS" in r.stdout  # internal network: no way out
    finally:
        compose.down(f)
    assert _leftovers("itest-compose") == []


@needs_pg
def test_live_unhealthy_service_fails_fast_and_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(compose, "WAIT_S", 5)
    e = env({"db": {**DB, "ready": ["false"]}}, task="itest-bad", state="itest-bad")
    with pytest.raises(RuntimeError, match="services did not start"):
        compose.up(e, tmp_path, tmp_path / "compose.json")
    assert _leftovers("itest-bad") == []


@needs_pg
def test_live_restart_removes_what_a_killed_worker_left(tmp_path, repo, monkeypatch):
    """Real leftovers (services, network, a hanging check container), then a new worker starts."""
    m = mgr(tmp_path, FakeClient(reply(call("finish", summary="done"))))
    m.submit(contract(repo, verification={"required": []}))
    m.wait(10)
    state, d = m._state_key(), tmp_path / "state/tasks/T-1"
    runner = env(state=state, network=compose.project("T-1"))
    f = d / "compose.json"
    try:
        compose.up(runner, d / "worktree", f)
        check = subprocess.Popen(container.argv(runner, d / "worktree", ["sleep", "300"], "lw-T-1-hang", "T-1",
                                                network=runner["network"]),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if len(_leftovers(state)) == 3:
                break
            time.sleep(0.5)
        assert len(_leftovers(state)) == 3  # service, hanging check, network
        t = {**task_json(tmp_path), "status": "running", "runner": runner}
        (d / "task.json").write_text(json.dumps(t), encoding="utf-8")
        mgr(tmp_path, FakeClient())  # restart
        check.wait(30)
        assert _leftovers(state) == [] and task_json(tmp_path)["status"] == "interrupted"
    finally:
        container.kill("lw-T-1-hang")
        compose.down(f)
