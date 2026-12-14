"""Behaviour-equivalence check for E2E-005: run a fixed command script against the
baseline repo and the refactored worktree; outputs and exit codes must be identical.
Also checks the structure required by the contract.
Usage: python lead_behaviour_e2e005.py BASELINE_REPO WORKTREE"""

import ast
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = [
    ["list"], ["add", "Buy milk", "--tag", "home", "--body", "2L"], ["add", "Ship", "--tag", "a", "--tag", "B"],
    ["add", "   "], ["list"], ["show", "1"], ["show", "2"], ["show", "9"], ["delete", "2"], ["delete", "2"],
    ["list"], ["bogus"], [], ["show", "x"], ["add"], ["--help"], ["list", "--help"],
]


def transcript(repo):
    with tempfile.TemporaryDirectory() as d:
        rows = []
        for argv in SCRIPT:
            r = subprocess.run([sys.executable, "-m", "notes.cli", "--file", str(Path(d) / "n.json"), *argv],
                               cwd=repo, capture_output=True, text=True)
            rows.append((argv, r.returncode, r.stdout, r.stderr.replace(str(repo), "<repo>")))
        return rows


base, wt = Path(sys.argv[1]), Path(sys.argv[2])
a, b = transcript(base), transcript(wt)
diffs = [(x[0], x[1:], y[1:]) for x, y in zip(a, b) if x != y]
print(f"commands compared: {len(a)}, differences: {len(diffs)}")
for argv, old, new in diffs:
    print("  DIFF", argv, "\n    before:", old, "\n    after: ", new)

tree = ast.parse((wt / "notes/cli.py").read_text(encoding="utf-8"))
funcs = {n.name: [x.arg for x in n.args.args] for n in tree.body if isinstance(n, ast.FunctionDef)}
for name in ("cmd_add", "cmd_list", "cmd_show", "cmd_delete"):
    print(f"  {name}: {'ok ' + str(funcs[name]) if name in funcs else 'MISSING'}")
main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
chain = [n for n in ast.walk(main) if isinstance(n, ast.Compare) and "args.command" in ast.unparse(n.left)]
print("  if/elif on args.command remaining:", len(chain))
