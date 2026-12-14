"""Mutation check for E2E-004: the worker's new tests must pass on real code and
fail on deliberately broken versions. Usage: python lead_mutation_e2e004.py WORKTREE"""

import subprocess
import sys
from pathlib import Path

wt = Path(sys.argv[1])
NEW = ["tests/test_store_edge.py", "tests/test_cli_edge.py"]
MUTANTS = [
    ("notes/store.py", "max(self._notes, default=0) + 1", "len(self._notes) + 1", "id reuse after delete"),
    ("notes/store.py", "if not title:", "if False:", "empty title accepted"),
    ("notes/store.py", "        del self._notes[note_id]\n        self._save()", "        del self._notes[note_id]",
     "delete not persisted"),
    ("notes/store.py", "key=lambda n: n.id", "key=lambda n: n.title", "list ordered by title"),
    ("notes/store.py", "tags=list(tags or [])", "tags=tags or []", "tags aliased"),
    ("notes/cli.py", "', '.join(note.tags)", "','.join(note.tags)", "tag separator"),
    ("notes/cli.py", 'f"\\n{note.body}"', 'f"{note.body}"', "no blank line before body"),
    ("notes/cli.py", "        return 1\n", "        return 2\n", "not-found exit code"),
]


def pytest_ok(files):
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files],
                       cwd=wt, capture_output=True, text=True)
    return r.returncode == 0, r.stdout[-400:]


missing = [f for f in NEW if not (wt / f).exists()]
if missing:
    raise SystemExit(f"missing new test files: {missing}")
ok, out = pytest_ok(NEW)
print("new tests pass on real code:", ok)
if not ok:
    raise SystemExit(out)
killed = 0
for rel, old, new, label in MUTANTS:
    p = wt / rel
    src = p.read_text(encoding="utf-8")
    assert src.count(old) == 1, f"mutant anchor not found once: {label}"
    p.write_text(src.replace(old, new), encoding="utf-8")
    try:
        dead = not pytest_ok(NEW)[0]
    finally:
        p.write_text(src, encoding="utf-8")
    killed += dead
    print(f"  {'KILLED ' if dead else 'SURVIVED'} {label}")
print(f"mutants killed: {killed}/{len(MUTANTS)}")
