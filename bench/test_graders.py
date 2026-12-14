"""Self-check for the benchmark graders: reference solutions pass, no-ops fail."""

from pathlib import Path

import pytest

from bench.run_bench import prepare
from bench.tasks import TASKS

T = {t["task_id"].split("-")[0]: t for t in TASKS}


def finished(summary=""):
    return {"status": "finished", "report": {"summary": summary}}


def edit(root, rel, old, new):
    p = Path(root) / rel
    p.write_text(p.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


def solve_t1(root):
    return ("Sums unit price times qty for each line. If the subtotal is at least 100, "
            "applies a 10% discount via apply_discount. Returns the result rounded to 2 decimals.")


def solve_t2(root):
    edit(root, "inventory/pricing.py", "price * percent\n", "price * percent / 100\n")


def solve_t3(root):
    edit(root, "inventory/pricing.py",
         'def format_price(amount: float) -> str:\n    """Format an amount as a dollar string, e.g. 3.5 -> \'$3.50\'."""\n    return f"${amount:,.2f}"',
         'SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}\n\n\n'
         'def format_price(amount: float, currency: str = "USD") -> str:\n'
         '    if currency not in SYMBOLS:\n        raise ValueError(currency)\n'
         '    return f"{SYMBOLS[currency]}{amount:,.2f}"')
    edit(root, "inventory/cart.py", "from inventory.pricing import apply_discount",
         "from inventory.pricing import apply_discount, format_price")
    Path(root, "inventory/cart.py").open("a", encoding="utf-8").write(
        '\n    def summary(self, currency="USD"):\n'
        '        return f"{self.count()} items, total {format_price(self.total(), currency)}"\n')


def solve_t4(root):
    Path(root, "tests/test_cart_remove.py").write_text(
        "import pytest\nfrom inventory.cart import Cart\n"
        "def test_partial():\n    c = Cart(); c.add('a', 1, 5); c.remove('a', 2); assert c.count() == 3\n"
        "def test_over():\n    c = Cart(); c.add('a', 1, 2); c.remove('a', 9); assert c.count() == 0\n"
        "def test_none():\n    c = Cart(); c.add('a', 1, 2); c.remove('a'); assert c.count() == 0\n"
        "def test_missing():\n    with pytest.raises(KeyError):\n        Cart().remove('x')\n")


@pytest.mark.parametrize("tid,solve", [("T1", solve_t1), ("T2", solve_t2), ("T3", solve_t3), ("T4", solve_t4)])
def test_reference_passes_and_noop_fails(tid, solve):
    task = T[tid]
    root = prepare(task, "selfcheck", 1)
    summary = solve(root)
    ok, notes = task["grade"](root, finished(summary or ""))
    assert ok, notes
    root = prepare(task, "selfcheck", 2)
    ok, notes = task["grade"](root, finished(""))
    assert not ok, f"no-op should fail: {notes}"


def test_laravel_mutants_and_bug_apply_exactly_once():
    """Phase 5 M8: every Laravel mutant must hit one spot in the reference code (no docker needed)."""
    from bench.laravel_bench import AUTHZ_ROUTE, AUTHZ_SRC, BUG, GRADING, SRC
    src = {**SRC, **AUTHZ_SRC, "routes/web.php": AUTHZ_ROUTE}
    for _, rel, old, _new in [m for ms in GRADING.values() if ms for m in ms] + [("bug", *BUG)]:
        assert src[rel].count(old) == 1, (rel, old)
