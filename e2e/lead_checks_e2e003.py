"""Lead's hidden acceptance checks for E2E-003 (edit + search). Run with cwd = worktree root."""

import io
import json

import pytest

from notes.cli import main
from notes.store import NoteNotFound, NoteStore


def run(path, *argv):
    out = io.StringIO()
    return main(["--file", str(path), *argv], out=out), out.getvalue()


@pytest.fixture
def f(tmp_path):
    p = tmp_path / "n.json"
    s = NoteStore(p)
    s.add("Buy milk", body="2 litres", tags=["home"])
    s.add("Ship release", body="tag v2 then MILKSHAKE party", tags=["work"])
    s.add("Call mum")
    return p


def test_update_only_given_fields_and_persists(f):
    n = NoteStore(f).update(1, body="3 litres")
    assert (n.title, n.body, n.tags) == ("Buy milk", "3 litres", ["home"])
    r = NoteStore(f).get(1)
    assert (r.title, r.body, r.tags) == ("Buy milk", "3 litres", ["home"])
    assert NoteStore(f).update(1, title="  Oat milk  ").title == "Oat milk"
    assert NoteStore(f).update(1, tags=[]).tags == []


def test_update_errors(f):
    with pytest.raises(ValueError):
        NoteStore(f).update(1, title="   ")
    assert NoteStore(f).get(1).title == "Buy milk"  # unchanged after failed update
    with pytest.raises(NoteNotFound):
        NoteStore(f).update(99, body="x")


def test_search(f):
    s = NoteStore(f)
    assert [n.id for n in s.search("milk")] == [1, 2]  # title + body, case-insensitive, ordered
    assert [n.id for n in s.search("MUM")] == [3]
    assert s.search("zzz") == []


def test_cli_edit(f):
    assert run(f, "edit", "3", "--tag", "family", "--tag", "Phone") == (0, "updated 3\n")
    assert NoteStore(f).get(3).tags == ["family", "Phone"]
    assert run(f, "edit", "3") == (2, "error: nothing to update\n")
    assert run(f, "edit", "42", "--body", "x") == (1, "error: no note with id 42\n")
    code, out = run(f, "edit", "1", "--title", " ")
    assert code == 2 and out.startswith("error: ")


def test_cli_search(f):
    assert run(f, "search", "MILK") == (0, "  1  Buy milk [home]\n  2  Ship release [work]\n")
    assert run(f, "search", "Nope") == (0, "no notes matching Nope\n")


def test_existing_behaviour_and_format_unchanged(f):
    assert run(f, "list")[1].splitlines() == ["  1  Buy milk [home]", "  2  Ship release [work]", "  3  Call mum"]
    assert set(json.loads(f.read_text())[0]) == {"id", "title", "body", "tags", "created"}
