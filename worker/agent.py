"""Minimal Ollama tool-calling loop for the local worker.

One task, one workspace, one model. Talks only to the local Ollama API.
"""

import json
import os
import re
import time
from pathlib import Path

import ollama
from ollama import Message

from worker.policy import PolicyError, atomic_write, is_restricted, resolve_path, run_command

OLLAMA_URL = "http://127.0.0.1:11434"
# Phase 1 choice (bench/PHASE1_RESULTS.md); fallback: mimo-v2.6:9b-q4_K_M
DEFAULT_MODEL = os.environ.get("WORKER_MODEL", "qwen3.6:35b-a3b-coding")
DEFAULT_NUM_CTX = int(os.environ.get("WORKER_NUM_CTX", "32768"))  # 16K overflowed on a real repo
MAX_TOOL_OUTPUT = 8000
READ_LINES = 200  # read_file page size; keeps each result well under MAX_TOOL_OUTPUT
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules", "vendor",
             "storage", "bootstrap", "dist", "build", ".next", ".idea", ".vscode"}
MAX_SEARCH_FILE = 1_000_000  # bytes; skip big generated files

SYSTEM_PROMPT = """You are an implementation engineer working on one assigned task.
Rules:
- Use the provided tools. Read the relevant code before editing.
- read_file returns at most 200 numbered lines; use start_line to read further. Don't re-read
  what you already have: take notes in your reasoning and move on to writing.
- Make the smallest change that meets the acceptance criteria. Reuse existing patterns.
- Only edit files inside allowed_paths. Never add dependencies or change unrelated files.
- If run_tests is available, use it before finishing when you changed code or tests. Your last
  runs before finish must cover the FULL suite (no paths) for each relevant allowed command,
  and your summary must quote those results. If no command is available, say the change is
  untested.
- Do not claim success without test output. Report failures and uncertainty honestly.
- When done, call finish with a summary and the list of files you changed."""


def _tool(name, description, props, required):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
TOOLS = [
    _tool("list_files", "List files under a directory (recursive).", {"path": _S}, []),
    _tool("read_file", "Read a text file, 200 numbered lines at a time. Use start_line (1-based) for later pages. "
                       "The 'NNNNN| ' prefix on each line is not part of the file.",
          {"path": _S, "start_line": {"type": "integer"}}, ["path"]),
    _tool("search", "Regex search across files; returns path:line: text.", {"pattern": _S, "path": _S}, ["pattern"]),
    _tool("write_file", "Create or overwrite a file with the full content.", {"path": _S, "content": _S}, ["path", "content"]),
    _tool("replace_in_file", "Replace one exact occurrence of old with new in a file. "
                             "old must be the file's exact text, without read_file's line-number prefixes.",
          {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),
    _tool("run_tests", "Run an allowed check command (tests, type check, lint). "
                       "paths: optional test files, only for pytest / pest / php artisan test.",
          {"command": _S, "paths": {"type": "array", "items": _S}}, []),
    _tool("finish", "End the task with a report.",
          {"summary": _S, "files_changed": {"type": "array", "items": _S}}, ["summary"]),
]


class Workspace:
    def __init__(self, root, allowed, restricted, permitted_commands=("pytest",), env=None, runs_dir=None,
                 cancel=None, runner=None):
        self.cancel = cancel  # threading.Event: stops a check command in progress
        self.runner = runner  # None (host) or the docker runner config
        self.root = Path(root).resolve()
        self.allowed, self.restricted = allowed, restricted
        self.permitted = list(permitted_commands)
        self.env = env or {}
        self.runs_dir = Path(runs_dir) if runs_dir else None  # runs/<n>/: full output + reports
        self.test_runs = []  # evidence: every run_tests result

    def _p(self, path, write=False):
        return resolve_path(self.root, path, self.allowed, self.restricted, write)

    def _visible(self, f: Path) -> bool:
        """A file the model may see in listings and search: not skipped, not restricted."""
        rel = f.relative_to(self.root)
        if not f.is_file() or SKIP_DIRS & set(rel.parts):
            return False
        real = f.resolve()  # rglob follows junctions: judge where the file really is
        return (self.root in real.parents
                and not is_restricted(rel.as_posix(), self.restricted)
                and not is_restricted(real.relative_to(self.root).as_posix(), self.restricted))

    def list_files(self, path="."):
        base = self._p(path)
        files = [f.relative_to(self.root).as_posix() for f in sorted(base.rglob("*")) if self._visible(f)]
        return "\n".join(files[:300]) or "(empty)"

    def read_file(self, path, start_line=1):
        lines = self._p(path).read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(int(start_line), 1)
        end = min(start + READ_LINES - 1, len(lines))
        body = "\n".join(f"{n:>5}| {lines[n - 1]}" for n in range(start, end + 1))
        more = (f"\n[lines {start}-{end} of {len(lines)}; call read_file with start_line={end + 1} for more]"
                if end < len(lines) else f"\n[end of file, {len(lines)} lines]")
        return body + more

    def search(self, pattern, path="."):
        rx, hits = re.compile(pattern), []
        base = self._p(path)
        for f in [base] if base.is_file() else sorted(base.rglob("*")):
            if not self._visible(f) or f.stat().st_size > MAX_SEARCH_FILE:
                continue
            data = f.read_bytes()
            if b"\0" in data[:4096]:  # binary
                continue
            for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{f.relative_to(self.root).as_posix()}:{n}: {line.strip()}")
        return "\n".join(hits[:50]) or "(no matches)"

    def write_file(self, path, content):
        p = self._p(path, write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(p, content)
        return f"wrote {path}"

    def replace_in_file(self, path, old, new):
        p = self._p(path, write=True)
        text = p.read_text(encoding="utf-8")
        n = text.count(old)
        if n != 1:
            return f"error: old text found {n} times, must be exactly 1"
        atomic_write(p, text.replace(old, new))
        return f"edited {path}"

    def run_tests(self, command=None, paths=None):
        command = command or (self.permitted[0] if self.permitted else None)
        if command not in self.permitted:
            raise PolicyError(f"command not permitted for this task: {command}; allowed: {self.permitted}")
        run_dir = self.runs_dir / str(len(self.test_runs) + 1) if self.runs_dir else None
        r = run_command(self.root, command, paths or [], self.restricted, env=self.env, run_dir=run_dir,
                        cancel=self.cancel, runner=self.runner)
        self.test_runs.append(r)
        t = r["tests"]
        counts = (f"tests: {t['passed']} passed, {t['failed']} failed, {t['errors']} errors, "
                  f"{t['skipped']} skipped\n" if t["source"] != "none" else "")
        return f"{command}: exit_code={r['exit_code']}\n{counts}{r['stdout'][-4000:]}\n{r['stderr'][-1500:]}"


STEPS_LEFT_NOTE = 2  # warn the model this many steps before max_steps (M3: one run went green on its last step)


def _chat(client, cancel, **kw):
    """One streamed model call. Returns (message, eval_count, eval_ns), or None if `cancel` was set
    mid-reply; closing the stream also makes Ollama stop generating."""
    stream = client.chat(stream=True, **kw)
    content, thinking, calls, last = [], [], [], None
    try:
        for chunk in stream:
            if cancel is not None and cancel.is_set():
                return None
            last = chunk
            content.append(chunk.message.content or "")
            thinking.append(chunk.message.thinking or "")
            calls += chunk.message.tool_calls or []
    finally:
        getattr(stream, "close", lambda: None)()
    msg = Message(role="assistant", content="".join(content), thinking="".join(thinking) or None,
                  tool_calls=calls or None)
    return msg, (last.eval_count or 0) if last else 0, (last.eval_duration or 0) if last else 0


def build_prompt(task: dict) -> str:
    lines = [f"Task {task['task_id']}: {task['objective']}", "", f"Context: {task.get('context', '')}",
             f"allowed_paths (you may edit only these): {task['allowed_paths']}", "Requirements:"]
    lines += [f"- {r}" for r in task.get("requirements", [])]
    lines += ["Acceptance criteria:"] + [f"- {a}" for a in task.get("acceptance_criteria", [])]
    return "\n".join(lines)


def run_task(task: dict, model: str = DEFAULT_MODEL, root=None, num_ctx=DEFAULT_NUM_CTX,
             time_limit=600, max_steps=40, cancel=None, client=None, progress=None, env=None,
             runs_dir=None, runner=None) -> dict:
    """Run one task. `cancel` is a threading.Event that stops a model reply or check command in progress;
    `client` overrides the Ollama client (tests); `progress` gets the metrics dict
    after every step; `env` is extra environment for check commands; `runs_dir` keeps
    each check run's full output and reports."""
    permitted = task.get("permitted_commands", ["pytest"])
    ws = Workspace(root, task["allowed_paths"], task.get("restricted_paths", []), permitted, env, runs_dir, cancel,
                   runner)
    tools = []
    for t in TOOLS:
        if t["function"]["name"] == "run_tests":
            if not permitted:
                continue
            t = json.loads(json.dumps(t))
            t["function"]["parameters"]["properties"]["command"]["enum"] = permitted
            t["function"]["description"] += f" Allowed for this task: {permitted}."
        tools.append(t)
    client = client or ollama.Client(host=OLLAMA_URL, timeout=time_limit)
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_prompt(task)}]
    m = {"steps": 0, "tool_calls": 0, "bad_tool_calls": 0, "policy_rejections": 0,
         "no_tool_turns": 0, "eval_tokens": 0, "eval_seconds": 0.0}
    start, status, report = time.monotonic(), "step_limit", None

    while m["steps"] < max_steps:
        if cancel is not None and cancel.is_set():
            status = "cancelled"
            break
        if time.monotonic() - start > time_limit:
            status = "timeout"
            break
        if max_steps - m["steps"] == STEPS_LEFT_NOTE:
            messages.append({"role": "user", "content": f"Only {STEPS_LEFT_NOTE} steps left. Call finish now with "
                             "an honest summary: what you changed, what your last test run showed, what is left."})
        m["steps"] += 1
        if progress:
            progress(m)
        try:
            r = _chat(client, cancel, model=model, messages=messages, tools=tools,
                      options={"num_ctx": num_ctx}, keep_alive="10m")
        except Exception as e:  # httpx timeout, model error
            status, report = "error", f"{type(e).__name__}: {e}"
            break
        if r is None:
            status = "cancelled"
            break
        msg, count, ns = r
        m["eval_tokens"] += count
        m["eval_seconds"] += ns / 1e9
        messages.append(msg)

        if not msg.tool_calls:
            m["no_tool_turns"] += 1
            if m["no_tool_turns"] > 3:
                status, report = "no_tool_calls", msg.content
                break
            messages.append({"role": "user", "content": "Use the tools to do the work, then call finish."})
            continue

        for call in msg.tool_calls:  # Ollama has no call ids: results go back in order
            name, args = call.function.name, dict(call.function.arguments or {})
            m["tool_calls"] += 1
            if name == "finish":
                status, report = "finished", args
                break
            fn = getattr(ws, name, None) if name in {t["function"]["name"] for t in tools} else None
            try:
                if fn is None:
                    raise TypeError(f"unknown tool {name}")
                out = fn(**args)
            except PolicyError as e:
                m["policy_rejections"] += 1
                out = f"policy error: {e}"
            except (TypeError, re.error) as e:
                m["bad_tool_calls"] += 1
                out = f"invalid call: {e}"
            except OSError as e:
                out = f"error: {e}"
            messages.append({"role": "tool", "tool_name": name, "content": str(out)[:MAX_TOOL_OUTPUT]})
        if status == "finished":
            break

    m["seconds"] = round(time.monotonic() - start, 1)
    m["tokens_per_s"] = round(m["eval_tokens"] / m["eval_seconds"], 1) if m["eval_seconds"] else None
    transcript = [x.model_dump(exclude_none=True) if hasattr(x, "model_dump") else x for x in messages]
    return {"status": status, "report": report, "metrics": m, "test_runs": ws.test_runs,
            "transcript": transcript}
