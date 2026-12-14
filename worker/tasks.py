"""Task manager: one task at a time, each in its own Git worktree.

State lives on disk under STATE_DIR/tasks/<task_id>/ (task.json, log.txt,
transcript.json) because on Windows Claude Code kills the MCP server's process
tree on shutdown; tasks found "running" at startup are marked "interrupted".

Worktrees are never deleted here. Removing one (`git worktree remove`) is a
developer decision.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path

from worker import agent, compose, container, verify
from worker.policy import (COMMANDS, SETUP, atomic_write, change_kinds, changed_files, detect_commands, executable_for,
                           generated_files, run_command, runnable_in_docker, scope_violations,
                           untracked_files)

# Gitignored dependency folders linked (Windows junction) from the main checkout
# into each worktree so tests can run without reinstalling. DANGER: `git worktree
# remove` follows junctions and deletes the real folder, so always clean up with
# TaskManager.cleanup / `python -m worker.cleanup`, which unlinks them first.
LINK_DIRS = ("node_modules", "vendor")


def _is_junction(p: Path) -> bool:
    try:
        return os.lstat(p).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, AttributeError):
        return False

STATE_DIR = Path(__file__).resolve().parent.parent / ".worker"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
REQUIRED = ["task_id", "objective", "repository_root", "allowed_paths", "acceptance_criteria"]
FINAL = {"finished", "rejected_out_of_scope", "cancelled", "timeout", "error",
         "step_limit", "no_tool_calls", "interrupted"}


class TaskError(Exception):
    pass


def _git(cwd, *args):
    cp = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if cp.returncode != 0:
        raise TaskError(f"git {' '.join(args)} failed: {cp.stderr.strip()}")
    return cp.stdout


def _compact(runs: list[dict]) -> list[dict]:
    """Run evidence for task.json: full output lives in runs/<n>/, keep the tails."""
    return [{**{k: v for k, v in x.items() if k not in ("stdout", "stderr")},
             "stdout_tail": x["stdout"][-3000:], "stderr_tail": x["stderr"][-1000:]} for x in runs]


def _view(r: dict) -> dict:
    """Run evidence as get_task_result shows it (tasks from before Phase 5 stored full stdout)."""
    return {"command": r.get("command", "pytest"), "requirement": r.get("requirement"),
            "exit_code": r["exit_code"], "timed_out": r.get("timed_out"), "duration_s": r.get("duration_s"),
            "tests": r.get("tests", {"source": "none"}), "run_dir": r.get("run_dir"),
            "select": r.get("select"), "module": r.get("module"),  # set = a filtered run, not the full suite
            "stdout_tail": r.get("stdout_tail", r.get("stdout", ""))[-3000:],
            "stderr_tail": r.get("stderr_tail", r.get("stderr", ""))[-1000:]}


def _try_lock(path: Path):
    """Non-blocking exclusive lock on `path`: the open file while held, or None if another
    process (or another TaskManager) holds it. The OS drops it if the holder dies."""
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def _unlock(f) -> None:
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    f.close()


class TaskManager:
    def __init__(self, state_dir=STATE_DIR, model=None, client=None, time_limit=600):
        self.state_dir = Path(state_dir)
        self.tasks_dir = self.state_dir / "tasks"
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.model, self.client, self.time_limit = model or agent.DEFAULT_MODEL, client, time_limit
        self._lock = threading.Lock()
        self._running = None  # (task_id, thread, cancel_event)
        self._progress = {}
        # One task at a time across ALL server processes (one per Claude Code session) sharing
        # this state dir. Held for the whole run, released in _run.
        self._lock_path = self.state_dir / "runner.lock"
        held = _try_lock(self._lock_path)
        if held:  # nobody is running a task, so a "running" one was left by a killed server
            try:
                self._recover()
            finally:
                _unlock(held)

    def _recover(self):
        container.sweep(self._state_key())  # we hold this state dir's lock: its containers are leftovers
        for f in self.tasks_dir.glob("*/task.json"):
            try:
                t = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # one bad file must not stop the server; _load reports it
                continue
            if t.get("status") in FINAL:
                continue
            if (t.get("runner") or {}).get("runner") == "compose":  # services, network, volumes
                compose.down(f.parent / "compose.json")
            t.update(status="interrupted", error="worker stopped while the task was running")
            wt = Path(t.get("worktree", ""))
            if wt.is_dir():  # never resumed automatically: record what was left for Claude to review
                try:
                    t["worktree_changes_at_recovery"] = changed_files(wt)
                except (subprocess.CalledProcessError, OSError):
                    t["worktree_changes_at_recovery"] = None
            atomic_write(f, json.dumps(t, indent=1, default=str))

    # ---------- persistence ----------

    def _dir(self, task_id):
        if not TASK_ID_RE.match(task_id or ""):
            raise TaskError(f"invalid task_id: {task_id!r}")
        return self.tasks_dir / task_id

    def _load(self, task_id):
        f = self._dir(task_id) / "task.json"
        if not f.exists():
            raise TaskError(f"unknown task: {task_id}")
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except ValueError as e:
            raise TaskError(f"task state is corrupt ({f}): {e}") from e

    def _save(self, t):
        atomic_write(self._dir(t["task_id"]) / "task.json", json.dumps(t, indent=1, default=str))

    def _log(self, task_id, msg):
        with (self._dir(task_id) / "log.txt").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")

    # ---------- validation ----------

    def _validate(self, c):
        missing = [k for k in REQUIRED if k not in c]
        if missing:
            raise TaskError(f"contract missing fields: {missing}")
        self._dir(c["task_id"])
        if (self._dir(c["task_id"]) / "task.json").exists():
            raise TaskError(f"task_id already used: {c['task_id']}")
        for k in ("allowed_paths", "restricted_paths", "acceptance_criteria", "permitted_commands"):
            if k in c and not (isinstance(c[k], list) and all(isinstance(x, str) for x in c[k])):
                raise TaskError(f"{k} must be a list of strings")
        bad = set(c.get("permitted_commands", [])) - set(COMMANDS)
        if bad:
            raise TaskError(f"unsupported permitted_commands: {sorted(bad)}; supported: {sorted(COMMANDS)}")
        repo = Path(c["repository_root"])
        if not repo.is_absolute() or not repo.is_dir():
            raise TaskError("repository_root must be an absolute path to an existing directory")
        top = Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve()
        if top != repo.resolve():
            raise TaskError(f"repository_root must be the repository top level: {top}")
        if _git(repo, "status", "--porcelain").strip():
            raise TaskError("working tree is not clean; commit or stash changes first (developer decision)")
        docker = self._validate_environment(c)
        runnable = (lambda n: runnable_in_docker(n, repo)) if docker else (lambda n: executable_for(n, repo))
        if "permitted_commands" in c:  # explicit: every command must be runnable
            missing = [n for n in c["permitted_commands"] if not runnable(n)]
            if missing:
                why = ("no container command, or its wrapper is missing" if docker else
                       "not installed / not on PATH / no wrapper; for PHP set WORKER_PHP to php.exe")
                raise TaskError(f"not runnable here: {missing} ({why}). Or omit them.")
        else:  # auto-detect, keeping only what can actually run
            c["permitted_commands"] = [n for n in detect_commands(repo) if runnable(n)]
        v = c.get("verification")
        if v is not None:
            if not isinstance(v, dict) or set(v) - verify.KEYS:
                raise TaskError(f"verification must be an object with keys from {sorted(verify.KEYS)}")
            for k in ("required", "optional"):
                if k in v and not (isinstance(v[k], list) and all(isinstance(x, str) for x in v[k])):
                    raise TaskError(f"verification.{k} must be a list of strings")
                extra = set(v.get(k, [])) - set(c["permitted_commands"])
                if extra:
                    raise TaskError(f"verification.{k} must be among permitted_commands "
                                    f"{c['permitted_commands']}: {sorted(extra)}")
            m = v.get("min_tests", 1)
            if not isinstance(m, int) or isinstance(m, bool) or m < 0:
                raise TaskError("verification.min_tests must be an integer >= 0")
        return repo.resolve()

    @staticmethod
    def _validate_environment(c) -> bool:
        """Check the optional `environment` (runner) field; True for the docker and compose runners."""
        e = c.get("environment")
        if e is None:
            return False
        runner = e.get("runner", "host") if isinstance(e, dict) else None
        if runner not in ("host", "docker", "compose") or set(e) - container.KEYS:
            raise TaskError('environment must be {"runner": "host"}, {"runner": "docker", "image": ...} or '
                            '{"runner": "compose", "image": ..., "services": {...}} '
                            f"with keys from {sorted(container.KEYS)}")
        if runner == "host":
            if e.get("setup"):
                raise TaskError("environment.setup needs the docker or compose runner (host tasks link your "
                                "checkout's vendor/node_modules instead)")
            return False
        if not isinstance(e.get("image"), str) or not e["image"]:
            raise TaskError(f"environment.image is required for the {runner} runner")
        st = e.get("setup", [])
        if not (isinstance(st, list) and all(isinstance(x, str) and x in SETUP for x in st)):
            raise TaskError(f"environment.setup must be a list from {sorted(SETUP)}")
        if "services" in e and runner != "compose":
            raise TaskError('environment.services needs {"runner": "compose"}')
        if not container.available():
            raise TaskError(f"{runner} runner requested but the docker CLI is not on PATH")
        if not container.image_present(e["image"]):
            raise TaskError(f"image {e['image']} is not present locally; the worker never downloads. "
                            f"Pull it yourself: docker pull {e['image']}")
        try:  # services (compose) and env (both): strings only, images present, mounts inside the repo
            compose.validate({"services": {}, **e} if runner == "docker" else e,
                             c["repository_root"], c.get("restricted_paths", []), services=runner == "compose")
        except ValueError as err:
            raise TaskError(str(err)) from err
        return True

    def _state_key(self) -> str:
        return hashlib.sha1(str(self.state_dir.resolve()).lower().encode()).hexdigest()[:12]

    def _runner(self, contract, tid):
        e = contract.get("environment") or {}
        if e.get("runner") not in ("docker", "compose"):
            return None
        r = {**e, "task": tid, "state": self._state_key()}
        if e["runner"] == "compose":  # test containers join the services' internal network
            r["network"] = compose.project(tid)
        return r

    def _link_deps(self, repo: Path, wt: Path) -> list[str]:
        links = []
        for name in LINK_DIRS:
            src, dst = repo / name, wt / name
            ignored = subprocess.run(["git", "check-ignore", "-q", name], cwd=repo).returncode == 0
            if src.is_dir() and ignored and not dst.exists():
                subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)], check=True, capture_output=True)
                links.append(name)
        return links

    def _env(self, repo: Path) -> dict:
        key = f"{repo.name}-{hashlib.sha1(str(repo).lower().encode()).hexdigest()[:8]}"
        return {"CARGO_TARGET_DIR": str(self.state_dir / "cargo-target" / key)}  # shared per repo

    # ---------- public API (used by the MCP server) ----------

    def submit(self, contract: dict) -> dict:
        """Start a task. With `continue_task` set to an earlier task id, the task is a
        correction: it reuses that task's worktree (seeing its uncommitted changes),
        and its allowed_paths are unioned with the earlier task's."""
        with self._lock:
            if self._running and self._running[1].is_alive():
                raise TaskError(f"task {self._running[0]} is still running; one task at a time")
            held = _try_lock(self._lock_path)
            if not held:
                raise TaskError("another worker process is running a task (another Claude Code session?); "
                                "one task at a time")
            try:
                return self._start(contract, held)
            except BaseException:
                _unlock(held)
                raise

    def _start(self, contract: dict, held) -> dict:
        """submit's body; runs under self._lock and the runner lock (`held`), which _run releases."""
        repo = self._validate(contract)
        tid = contract["task_id"]
        parent_id = contract.get("continue_task")
        if parent_id:
            parent = self._load(parent_id)
            if Path(parent["repository_root"]) != repo:
                raise TaskError("continue_task belongs to a different repository_root")
            if not Path(parent.get("worktree", "")).is_dir():
                raise TaskError(f"worktree of {parent_id} no longer exists")
            prev = parent["contract"]["allowed_paths"]
            contract["allowed_paths"] = prev + [p for p in contract["allowed_paths"] if p not in prev]
        d = self._dir(tid)
        d.mkdir(parents=True)
        base_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if parent_id:
            branch, wt, base = parent["branch"], Path(parent["worktree"]), parent["base_commit"]
            links = parent.get("links", [])
            note = f"continuing {parent_id} in {wt} (branch {branch})"
        else:
            branch, wt = f"worker/{tid}", d / "worktree"
            base = _git(repo, "rev-parse", "HEAD").strip()
            _git(repo, "worktree", "add", "-b", branch, str(wt), base)
            # Containers never see the developer's folders, so no dependency junctions for docker.
            links = [] if self._runner(contract, tid) else self._link_deps(repo, wt)
            note = f"created branch {branch} at {base[:10]} (from {base_branch}); worktree {wt}; links {links}"
        t = {"task_id": tid, "status": "running", "model": self.model, "contract": contract,
             "repository_root": str(repo), "base_branch": base_branch, "base_commit": base,
             "continue_task": parent_id, "branch": branch, "worktree": str(wt), "links": links,
             "env": self._env(repo), "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "runner": self._runner(contract, tid)}
        if t["runner"]:
            container.ensure_cache(t["runner"]["image"])
        self._save(t)
        self._log(tid, note)
        cancel = threading.Event()
        th = threading.Thread(target=self._run, args=(t, cancel, held), daemon=True)
        self._running = (tid, th, cancel)
        th.start()
        return {"task_id": tid, "status": "running", "branch": branch, "worktree": str(wt)}

    def _compose_file(self, tid) -> Path:
        return self._dir(tid) / "compose.json"

    def _run(self, t, cancel, held=None):
        try:
            self._run_task(t, cancel)
        finally:
            try:
                if (t.get("runner") or {}).get("runner") == "compose":
                    compose.down(self._compose_file(t["task_id"]))
            finally:
                if held:
                    _unlock(held)

    def _setup(self, t, cancel):
        """environment.setup steps, offline in the task's container, before the model starts."""
        runs = []
        for i, name in enumerate((t.get("runner") or {}).get("setup", []), 1):
            self._progress[t["task_id"]] = {"phase": f"setup: {name}"}
            r = run_command(t["worktree"], name, [], t["contract"].get("restricted_paths", []),
                            run_dir=self._dir(t["task_id"]) / "runs" / f"setup-{i}", cancel=cancel,
                            runner=t["runner"])
            runs.append(r)
            t["setup_runs"] = _compact(runs)
            if r["exit_code"] != 0:
                raise RuntimeError(f"setup {name!r} failed (exit {r['exit_code']}; offline: is the lw-cache "
                                   f"filled? python -m worker.container prepare ...): "
                                   f"{(r['stderr'] or r['stdout'])[-800:]}")

    def _run_task(self, t, cancel):
        tid = t["task_id"]
        try:
            if (t.get("runner") or {}).get("runner") == "compose":
                self._progress[tid] = {"phase": "starting services"}
                compose.up(t["runner"], t["worktree"], self._compose_file(tid),
                           t["contract"].get("restricted_paths", []))
            self._setup(t, cancel)
            r = agent.run_task(t["contract"], self.model, t["worktree"], time_limit=self.time_limit,
                               cancel=cancel, client=self.client, env=t.get("env"),
                               runs_dir=self._dir(tid) / "runs", runner=t.get("runner"),
                               progress=lambda m: self._progress.__setitem__(tid, dict(m)))
            (self._dir(tid) / "transcript.json").write_text(
                json.dumps(r.pop("transcript"), indent=1, default=str), encoding="utf-8")
            c = t["contract"]
            wt, allowed = t["worktree"], c["allowed_paths"]
            violations = scope_violations(wt, allowed, c.get("restricted_paths", []))
            status = "rejected_out_of_scope" if violations else r["status"]
            if status == "finished":  # only the worker's own runs can verify; the model's claims can't
                self._progress[tid] = {"phase": "verifying"}
                v = verify.verify(wt, c, self._dir(tid) / "runs", env=t.get("env"), cancel=cancel,
                                  runner=t.get("runner"))
                v["runs"] = _compact(v["runs"])
            else:
                v = {"state": "not_run", "policy": verify.policy(c), "failed_requirements": [],
                     "warnings": [f"task ended with status {status}"], "runs": []}
            v["diff_sha256"] = hashlib.sha256(self._diff_text(t).encode()).hexdigest()
            t.update(status=status, report=r["report"], metrics=r["metrics"], test_runs=_compact(r["test_runs"]),
                     verification=v, scope_violations=violations, changed_files=changed_files(wt, allowed),
                     changes=change_kinds(wt, allowed), generated_files=generated_files(wt, allowed))
        except Exception as e:  # never leave a task stuck in "running"
            t.update(status="error", error=f"{type(e).__name__}: {e}")
        t["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save(t)
        self._log(tid, f"status={t['status']} violations={t.get('scope_violations')} error={t.get('error')}")

    def status(self, task_id) -> dict:
        t = self._load(task_id)
        out = {k: t.get(k) for k in ("task_id", "status", "model", "branch", "created", "finished")}
        out["verification"] = (t.get("verification") or {}).get("state")
        if t["status"] == "running":
            out["progress"] = self._progress.get(task_id, {})
        return out

    def result(self, task_id) -> dict:
        t = self._load(task_id)
        if t["status"] == "running":
            raise TaskError("task is still running; poll get_task_status")
        keep = ("task_id", "status", "error", "report", "changes", "changed_files", "scope_violations",
                "generated_files", "metrics", "branch", "worktree", "base_commit")
        out = {k: t.get(k) for k in keep}
        out["permitted_commands"] = t["contract"].get("permitted_commands")
        out["test_runs"] = [_view(r) for r in t.get("test_runs", [])]
        if t.get("setup_runs"):
            out["setup_runs"] = [_view(r) for r in t["setup_runs"]]
        v = t.get("verification")
        out["verification"] = {**v, "runs": [_view(r) for r in v["runs"]]} if v else None
        return out

    def cancel(self, task_id) -> dict:
        self._load(task_id)
        if self._running and self._running[0] == task_id and self._running[1].is_alive():
            self._running[2].set()
            self._log(task_id, "cancel requested")
            return {"task_id": task_id, "status": "cancelling",
                    "note": "stops the model reply or check command in progress within about a second"}
        return {"task_id": task_id, "status": self._load(task_id)["status"], "note": "not running"}

    def diff(self, task_id, offset=0, max_chars=20000) -> dict:
        """Diff of the worktree vs the task's base commit, including untracked files, paged."""
        t = self._load(task_id)
        text = self._diff_text(t)
        page = text[offset:offset + max_chars]
        sha = hashlib.sha256(text.encode()).hexdigest()
        verified_sha = (t.get("verification") or {}).get("diff_sha256")
        return {"task_id": task_id, "total_chars": len(text), "offset": offset, "diff": page,
                "next_offset": offset + len(page) if offset + len(page) < len(text) else None,
                "diff_sha256": sha,  # False: the worktree changed since verification ran
                "matches_verification": None if verified_sha is None else sha == verified_sha}

    def _diff_text(self, t) -> str:
        wt = t["worktree"]
        new = untracked_files(wt, t["contract"]["allowed_paths"])  # generated output stays out
        if new:  # ponytail: one argv; switch to --pathspec-from-file if a task creates thousands of files
            _git(wt, "add", "--intent-to-add", "--", *new)  # make untracked files show in the diff
        return _git(wt, "diff", t["base_commit"])

    @staticmethod
    def _remove_worktree(repo: Path, wt: Path) -> list[str]:
        """Unlink dependency junctions FIRST (git would follow them and delete the real
        folders), then `git worktree remove`. Returns the unlinked names."""
        unlinked = []
        for name in LINK_DIRS:  # check every candidate, not only recorded ones
            p = wt / name
            if _is_junction(p):
                os.rmdir(p)  # removes the link only, never the target
                unlinked.append(name)
        if wt.is_dir():
            _git(repo, "worktree", "remove", "--force", str(wt))
        else:  # already gone (deleted by hand, or an earlier cleanup): drop git's stale record
            _git(repo, "worktree", "prune")
        return unlinked

    def cleanup(self, task_id, delete_branch=False) -> dict:
        """Remove a task's worktree safely (see _remove_worktree)."""
        t = self._load(task_id)
        if self._running and self._running[0] == task_id and self._running[1].is_alive():
            raise TaskError("task is running; cancel it first")
        repo = Path(t["repository_root"])
        unlinked = self._remove_worktree(repo, Path(t["worktree"]))
        if delete_branch and subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{t['branch']}"],
                                            cwd=repo, capture_output=True).returncode == 0:
            _git(repo, "branch", "-D", t["branch"])
        self._log(task_id, f"cleanup: unlinked {unlinked}, worktree removed, branch deleted={delete_branch}")
        return {"task_id": task_id, "unlinked": unlinked, "worktree_removed": True, "branch_deleted": delete_branch}

    def wait(self, timeout=None):
        """Block until the running task ends (tests, CLI)."""
        if self._running:
            self._running[1].join(timeout)
