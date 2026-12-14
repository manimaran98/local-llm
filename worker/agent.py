"""Minimal Ollama tool-calling loop for the local worker.

One task, one workspace, one model. Talks only to the local Ollama API.
"""

import os
import re
import time
from pathlib import Path

import ollama

from worker.policy import PolicyError, resolve_path, run_command

OLLAMA_URL = "http://127.0.0.1:11434"
# Phase 1 choice (bench/PHASE1_RESULTS.md); fallback: mimo-v2.6:9b-q4_K_M
DEFAULT_MODEL = os.environ.get("WORKER_MODEL", "qwen3.6:35b-a3b-coding")
DEFAULT_NUM_CTX = int(os.environ.get("WORKER_NUM_CTX", "16384"))
MAX_TOOL_OUTPUT = 8000
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv"}

SYSTEM_PROMPT = """You are an implementation engineer working on one assigned task.
Rules:
- Use the provided tools. Read the relevant code before editing.
- Make the smallest change that meets the acceptance criteria. Reuse existing patterns.
- Only edit files inside allowed_paths. Never add dependencies or change unrelated files.
- Run the tests with run_tests before finishing when you changed code or tests. Your last
  run before finish must be the FULL suite (run_tests with no paths), and your summary must
  quote that run's result.
- Do not claim success without test output. Report failures and uncertainty honestly.
- When done, call finish with a summary and the list of files you changed."""


def _tool(name, description, props, required):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
TOOLS = [
    _tool("list_files", "List files under a directory (recursive).", {"path": _S}, []),
    _tool("read_file", "Read a text file.", {"path": _S}, ["path"]),
    _tool("search", "Regex search across files; returns path:line: text.", {"pattern": _S, "path": _S}, ["pattern"]),
    _tool("write_file", "Create or overwrite a file with the full content.", {"path": _S, "content": _S}, ["path", "content"]),
    _tool("replace_in_file", "Replace one exact occurrence of old with new in a file.",
          {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),
    _tool("run_tests", "Run pytest, optionally on specific test files or directories.",
          {"paths": {"type": "array", "items": _S}}, []),
    _tool("finish", "End the task with a report.",
          {"summary": _S, "files_changed": {"type": "array", "items": _S}}, ["summary"]),
]


class Workspace:
    def __init__(self, root, allowed, restricted, permitted_commands=("pytest",)):
        self.root = Path(root).resolve()
        self.allowed, self.restricted = allowed, restricted
        self.permitted = set(permitted_commands)
        self.test_runs = []  # evidence: every run_tests result

    def _p(self, path, write=False):
        return resolve_path(self.root, path, self.allowed, self.restricted, write)

    def list_files(self, path="."):
        base = self._p(path)
        files = [f.relative_to(self.root).as_posix() for f in sorted(base.rglob("*"))
                 if f.is_file() and not SKIP_DIRS & set(f.relative_to(self.root).parts)]
        return "\n".join(files[:300]) or "(empty)"

    def read_file(self, path):
        return self._p(path).read_text(encoding="utf-8")

    def search(self, pattern, path="."):
        rx, hits = re.compile(pattern), []
        for f in sorted(self._p(path).rglob("*.py")):
            if SKIP_DIRS & set(f.relative_to(self.root).parts):
                continue
            for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{f.relative_to(self.root).as_posix()}:{n}: {line.strip()}")
        return "\n".join(hits[:50]) or "(no matches)"

    def write_file(self, path, content):
        p = self._p(path, write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"wrote {path}"

    def replace_in_file(self, path, old, new):
        p = self._p(path, write=True)
        text = p.read_text(encoding="utf-8")
        n = text.count(old)
        if n != 1:
            return f"error: old text found {n} times, must be exactly 1"
        p.write_text(text.replace(old, new), encoding="utf-8")
        return f"edited {path}"

    def run_tests(self, paths=None):
        if "pytest" not in self.permitted:
            raise PolicyError("command not permitted for this task: pytest")
        r = run_command(self.root, "pytest", paths or [], self.restricted)
        self.test_runs.append(r)
        return f"exit_code={r['exit_code']}\n{r['stdout'][-4000:]}\n{r['stderr'][-1000:]}"


def build_prompt(task: dict) -> str:
    lines = [f"Task {task['task_id']}: {task['objective']}", "", f"Context: {task.get('context', '')}",
             f"allowed_paths (you may edit only these): {task['allowed_paths']}", "Requirements:"]
    lines += [f"- {r}" for r in task.get("requirements", [])]
    lines += ["Acceptance criteria:"] + [f"- {a}" for a in task.get("acceptance_criteria", [])]
    return "\n".join(lines)


def run_task(task: dict, model: str = DEFAULT_MODEL, root=None, num_ctx=DEFAULT_NUM_CTX,
             time_limit=600, max_steps=40, cancel=None, client=None, progress=None) -> dict:
    """Run one task. `cancel` is a threading.Event checked between model calls;
    `client` overrides the Ollama client (tests); `progress` gets the metrics dict
    after every step."""
    permitted = task.get("permitted_commands", ["pytest"])
    ws = Workspace(root, task["allowed_paths"], task.get("restricted_paths", []), permitted)
    tools = [t for t in TOOLS if t["function"]["name"] != "run_tests" or "pytest" in permitted]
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
        m["steps"] += 1
        if progress:
            progress(m)
        try:
            resp = client.chat(model=model, messages=messages, tools=tools, stream=False,
                               options={"num_ctx": num_ctx}, keep_alive="10m")
        except Exception as e:  # httpx timeout, model error
            status, report = "error", f"{type(e).__name__}: {e}"
            break
        m["eval_tokens"] += resp.eval_count or 0
        m["eval_seconds"] += (resp.eval_duration or 0) / 1e9
        msg = resp.message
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
