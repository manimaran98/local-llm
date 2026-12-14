"""Phase 5 M8: environment.setup (offline dependency install in the task's container)."""

import sys

import pytest

from worker import container, policy
from worker.policy import PolicyError, run_command
from worker.tasks import TaskError
from worker.tests.test_tasks import FakeClient, call, contract, mgr, reply, repo  # noqa: F401 (fixture)

ENV = {"runner": "docker", "image": "php:x", "setup": ["composer install"]}


def test_container_env_points_caches_at_the_volume_and_is_offline(tmp_path):
    a = container.argv({"image": "i"}, tmp_path, ["true"], "n", "t")
    assert "COMPOSER_HOME=/cache/composer" in a and "npm_config_cache=/cache/npm" in a
    assert "COMPOSER_DISABLE_NETWORK=1" in a
    online = container.argv({"image": "i"}, tmp_path, ["true"], "n", "t", network="bridge")  # prepare only
    assert "COMPOSER_DISABLE_NETWORK=1" not in online


def test_setup_steps_are_not_model_commands(tmp_path):
    with pytest.raises(PolicyError, match="not allowed"):
        run_command(tmp_path, "composer install", [], [])  # host: never


@pytest.fixture
def docker_ok(monkeypatch):
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(container, "image_present", lambda image: True)
    monkeypatch.setattr(container, "ensure_cache", lambda image: None)


@pytest.mark.parametrize("environment, msg", [
    ({"runner": "docker", "image": "php:x", "setup": ["rm -rf /"]}, "setup must be a list"),
    ({"runner": "docker", "image": "php:x", "setup": "composer install"}, "setup must be a list"),
    ({"runner": "host", "setup": ["composer install"]}, "needs the docker or compose runner"),
])
def test_setup_validated(tmp_path, repo, docker_ok, environment, msg):
    with pytest.raises(TaskError, match=msg):
        mgr(tmp_path, FakeClient()).submit(contract(repo, environment=environment))


def _fake_container(monkeypatch, script):
    seen = []

    def fake_argv(env, root, inner, name, task, run_dir=None, **kw):
        seen.append(inner)
        return [sys.executable, "-c", script]
    monkeypatch.setattr(container, "argv", fake_argv)
    return seen


def test_setup_runs_before_the_model_with_evidence(tmp_path, repo, docker_ok, monkeypatch):
    seen = _fake_container(monkeypatch, "print('Installing dependencies from lock file')")
    order = []
    fc = FakeClient(lambda: order.append(len(seen)) or reply(call("finish", summary="done")))
    m = mgr(tmp_path, fc)
    m.submit(contract(repo, environment=ENV, verification={"required": []}))
    m.wait(10)
    r = m.result("T-1")
    assert seen[0][:2] == ["composer", "install"] and order == [1]  # setup done before the first model call
    assert r["status"] == "finished" and r["setup_runs"][0]["exit_code"] == 0
    assert "lock file" in r["setup_runs"][0]["stdout_tail"]


def test_failed_setup_ends_the_task_before_the_model(tmp_path, repo, docker_ok, monkeypatch):
    _fake_container(monkeypatch, "import sys; print('package x not in cache', file=sys.stderr); sys.exit(1)")
    fc = FakeClient()  # any model call would fail: the script is empty
    m = mgr(tmp_path, fc)
    m.submit(contract(repo, environment=ENV))
    m.wait(10)
    r = m.result("T-1")
    assert r["status"] == "error" and "not in cache" in r["error"] and "prepare" in r["error"]
    assert fc.calls == 0 and r["setup_runs"][0]["exit_code"] == 1


def test_prepare_lists_setup_steps():
    assert set(policy.SETUP) == {"composer install", "npm ci"}
    assert "--offline" in policy.SETUP["npm ci"]["docker"]  # prepare strips it for the online run
