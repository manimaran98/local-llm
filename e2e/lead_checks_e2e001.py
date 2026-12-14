"""Lead's independent acceptance checks for E2E-001/002 (never shown to the worker).

Run from the task worktree root:  python -m pytest -q <this file>
"""

import io
import json
import subprocess
import sys

from notes.cli import main
from notes.store import NoteStore


def run(path, *argv):
    out = io.StringIO()
    return main(["--file", str(path), *argv], out=out), out.getvalue()


def test_no_match_on_empty_store_prints_message(tmp_path):
    assert run(tmp_path / "n.json", "list", "--tag", "X") == (0, "no notes tagged X\n")


def test_message_echoes_tag_as_typed(tmp_path):
    f = tmp_path / "n.json"
    run(f, "add", "a", "--tag", "work")
    assert run(f, "list", "--tag", "HoMe") == (0, "no notes tagged HoMe\n")


def test_json_format_and_tag_case_unchanged(tmp_path):
    f = tmp_path / "n.json"
    NoteStore(f).add("a", tags=["WoRk"])
    data = json.loads(f.read_text())
    assert set(data[0]) == {"id", "title", "body", "tags", "created"} and data[0]["tags"] == ["WoRk"]
    assert [n.title for n in NoteStore(f).list(tag="work")] == ["a"]


def test_note_with_several_tags(tmp_path):
    s = NoteStore(tmp_path / "n.json")
    s.add("a", tags=["x", "Y"])
    s.add("b", tags=["y"])
    assert [n.title for n in s.list(tag="y")] == ["a", "b"]


def test_help_text_and_real_process(tmp_path):
    r = subprocess.run([sys.executable, "-m", "notes.cli", "list", "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "case-insensitive" in r.stdout
