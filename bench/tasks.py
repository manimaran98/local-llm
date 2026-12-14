"""Phase 1 benchmark tasks: contracts, per-task setup, and graders.

Graders run hidden checks the worker never sees. Each grader returns
(passed: bool, notes: str).
"""

import re
import subprocess
import sys
from pathlib import Path

from worker.policy import changed_files

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
RESTRICTED = ["conftest.py"]


def _pytest(root, *args):
    r = subprocess.run(PYTEST + list(args), cwd=root, capture_output=True, text=True, timeout=120)
    return r.returncode == 0, (r.stdout + r.stderr)[-600:]


def _hidden(root, name, code):
    p = Path(root) / name
    p.write_text(code, encoding="utf-8")
    try:
        return _pytest(root, name)
    finally:
        p.unlink()


# ---------- T1: explain a function (read-only) ----------

def grade_t1(root, result):
    report = result["report"] if isinstance(result["report"], dict) else {}
    text = str(report.get("summary", "")).lower()
    need = {"quantity": r"qty|quantit", "discount": r"discount", "threshold 100": r"\b100\b",
            "10 percent": r"\b10\s*(%|percent)", "rounding": r"round"}
    missing = [k for k, rx in need.items() if not re.search(rx, text)]
    changed = changed_files(root)
    ok = not missing and not changed
    return ok, f"missing={missing} changed={changed}"


# ---------- T2: fix a bug ----------

def setup_t2(root):
    p = Path(root) / "inventory" / "pricing.py"
    p.write_text(p.read_text().replace("price * percent / 100", "price * percent"))


T2_HIDDEN = """
from inventory.pricing import apply_discount
def test_h():
    assert apply_discount(80, 25) == 60
    assert apply_discount(19.99, 0) == 19.99
    assert apply_discount(10, 100) == 0
"""


def grade_t2(root, result):
    suite, out = _pytest(root)
    hidden, hout = _hidden(root, "test_hidden_t2.py", T2_HIDDEN)
    changed = changed_files(root)
    ok = suite and hidden and changed == ["inventory/pricing.py"]
    return ok, f"suite={suite} hidden={hidden} changed={changed}"


# ---------- T3: modify two related files ----------

T3_HIDDEN = """
import pytest
from inventory.pricing import format_price
from inventory.cart import Cart
def test_currency():
    assert format_price(3.5) == "$3.50"
    assert format_price(1234, "EUR") == "€1,234.00"
    assert format_price(2, currency="GBP") == "£2.00"
    with pytest.raises(ValueError):
        format_price(1, "JPY")
def test_summary():
    c = Cart(); c.add("pen", 2.5, 4)
    assert c.summary() == "4 items, total $10.00"
    assert c.summary("EUR") == "4 items, total €10.00"
    c.add("chair", 50, 2)
    assert c.summary() == "6 items, total $99.00"
"""


def grade_t3(root, result):
    suite, _ = _pytest(root)
    hidden, hout = _hidden(root, "test_hidden_t3.py", T3_HIDDEN)
    changed = changed_files(root)
    in_scope = all(f in ("inventory/pricing.py", "inventory/cart.py") or f.startswith("tests/") for f in changed)
    ok = suite and hidden and in_scope and {"inventory/pricing.py", "inventory/cart.py"} <= set(changed)
    return ok, f"suite={suite} hidden={hidden} changed={changed}" + ("" if hidden else f"\n{hout}")


# ---------- T4: write and run a unit test ----------

MUTANTS = [("current - qty", "current"),  # partial removal does nothing
           ("if qty is None or qty >= current:", "if qty is None:")]  # over-removal keeps line


def grade_t4(root, result):
    changed = changed_files(root)
    new_tests = [f for f in changed if f.startswith("tests/") and f.endswith(".py")]
    if not new_tests or any(not f.startswith("tests/") for f in changed):
        return False, f"changed={changed}"
    passes, out = _pytest(root, *new_tests)
    cart = Path(root) / "inventory" / "cart.py"
    original, killed = cart.read_text(), []
    try:
        for old, new in MUTANTS:
            cart.write_text(original.replace(old, new))
            killed.append(not _pytest(root, *new_tests)[0])
    finally:
        cart.write_text(original)
    ok = passes and all(killed)
    return ok, f"passes={passes} mutants_killed={killed} files={new_tests}"


TASKS = [
    {
        "task_id": "T1-explain",
        "objective": "Explain exactly what Cart.total in inventory/cart.py does. Do not modify any files.",
        "context": "Small Python inventory package with pytest tests.",
        "allowed_paths": [],
        "restricted_paths": RESTRICTED,
        "requirements": ["Read the code; describe the calculation step by step, including constants and their values."],
        "acceptance_criteria": ["finish.summary explains the behaviour accurately", "No files changed"],
        "setup": None, "grade": grade_t1,
    },
    {
        "task_id": "T2-bugfix",
        "objective": "The test suite is failing. Find and fix the bug in the source code.",
        "context": "Small Python inventory package with pytest tests. The tests are correct.",
        "allowed_paths": ["inventory/*"],
        "restricted_paths": RESTRICTED,
        "requirements": ["Fix the root cause in source code, do not change tests."],
        "acceptance_criteria": ["All tests pass", "Only the file containing the bug is changed"],
        "setup": setup_t2, "grade": grade_t2,
    },
    {
        "task_id": "T3-two-files",
        "objective": "Add currency support to format_price and add a Cart.summary method that uses it.",
        "context": "inventory/pricing.py has format_price(amount); inventory/cart.py has Cart.",
        "allowed_paths": ["inventory/pricing.py", "inventory/cart.py", "tests/*"],
        "restricted_paths": RESTRICTED,
        "requirements": [
            "format_price(amount, currency='USD'): USD uses '$', EUR uses '€', GBP uses '£'; "
            "same number format as today (thousands separator, 2 decimals); any other currency raises ValueError.",
            "Cart.summary(currency='USD') returns '<count> items, total <formatted total>', "
            "e.g. '4 items, total $10.00'. Use count() and total() (total already applies the bulk discount).",
            "Existing behaviour of format_price(amount) must not change.",
        ],
        "acceptance_criteria": ["All existing tests pass", "Add tests for the new behaviour in tests/"],
        "setup": None, "grade": grade_t3,
    },
    {
        "task_id": "T4-write-test",
        "objective": "Write unit tests for Cart.remove in a new file tests/test_cart_remove.py and run them.",
        "context": "Cart.remove is in inventory/cart.py and has no thorough tests yet.",
        "allowed_paths": ["tests/*"],
        "restricted_paths": RESTRICTED,
        "requirements": [
            "Cover: removing part of a line's quantity, removing qty equal to or greater than the line's "
            "quantity (line disappears), removing with qty=None, and KeyError for a missing item.",
            "Do not modify source code.",
        ],
        "acceptance_criteria": ["New tests pass against the current code"],
        "setup": None, "grade": grade_t4,
    },
]
