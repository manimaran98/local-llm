"""Parse test-run output into structured counts (from JUnit XML or summary lines).

Stdlib only: xml.etree.ElementTree, re, pathlib.
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

def _empty_result(source: str) -> dict:
    return {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "total": 0, "failures": [], "source": source}


def parse_junit(files: list[Path]) -> dict | None:
    """Parse JUnit XML files and return structured counts, or None if no testcases found.

    Iterates every <testcase> element in every file.  A testcase with a <failure>
    child counts as failed, with <error> as errors, with <skipped> as skipped,
    otherwise passed.  *failures* contains up to 20 dicts with ``name`` and
    ``message`` for failed and errored cases.

    A file that fails to parse (ET.ParseError or OSError) is silently skipped.
    """
    result = _empty_result("junit")
    found_any = False

    for f in files:
        try:
            tree = ET.parse(f)
        except (ET.ParseError, OSError):
            continue
        for tc in tree.iter("testcase"):
            found_any = True
            classname = tc.get("classname", "")
            name = tc.get("name", "")
            display_name = f"{classname}.{name}" if classname else name

            if tc.find("failure") is not None:
                result["failed"] += 1
            elif tc.find("error") is not None:
                result["errors"] += 1
            elif tc.find("skipped") is not None:
                result["skipped"] += 1
            else:
                result["passed"] += 1

            if len(result["failures"]) < 20 and (
                tc.find("failure") is not None or tc.find("error") is not None
            ):
                msg_el = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
                msg = msg_el.get("message", "") or (msg_el.text or "").strip()
                msg = msg[:500]
                result["failures"].append({"name": display_name, "message": msg})

    if not found_any:
        return None
    result["total"] = result["passed"] + result["failed"] + result["errors"] + result["skipped"]
    return result


# Words test runners print, mapped onto our four counts.
_KIND = {"passed": "passed", "failed": "failed", "skipped": "skipped", "error": "errors", "errors": "errors",
         "xfailed": "skipped", "xpassed": "passed", "todo": "skipped", "ignored": "skipped",
         "pass": "passed", "fail": "failed", "cancelled": "errors"}
_PYTEST = r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)"
_TESTS_LINE = r"(\d+) (passed|failed|skipped|todo)"  # jest, vitest, pest: ignore "total"/"assertions"
_NODE = r"^\s*(?:\u2139|#) (pass|fail|cancelled|skipped|todo) (\d+)\s*$"  # node --test: "ℹ pass 1"
_CARGO = r"test result: \w+\. (\d+) (passed); (\d+) (failed); (\d+) (ignored)"
_MAVEN = r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)"


def _summary(pairs) -> dict:
    """(count, word) pairs -> result dict."""
    r = _empty_result("summary")
    for n, word in pairs:
        r[_KIND[word]] += int(n)
    r["total"] = r["passed"] + r["failed"] + r["errors"] + r["skipped"]
    return r


def parse_summary(command: str, stdout: str) -> dict | None:
    """Counts from a command's own summary line(s), or None if it has none we recognise.
    pytest/jest/vitest/pest/maven: the LAST summary line; cargo: the SUM of every binary's line."""
    lines = stdout.splitlines()
    if command == "pytest":
        line = _last_matching_line(lines, _PYTEST)
        return _summary(re.findall(_PYTEST, line)) if line else None
    if command in ("npm test", "php artisan test", "pest"):
        line = _last_matching_line(lines, r"^\s*Tests:?\s")
        if line:
            return _summary(re.findall(_TESTS_LINE, line))
        node = dict(m.groups() for m in map(re.compile(_NODE).match, lines) if m)  # last value per word
        return _summary((n, w) for w, n in node.items()) if node else None
    if command == "cargo test":
        found = [m for line in lines for m in re.findall(_CARGO, line)]
        return _summary((g[i], g[i + 1]) for g in found for i in (0, 2, 4)) if found else None
    if command == "maven test":
        line = _last_matching_line(lines, _MAVEN)
        if not line:
            return None
        run, failed, errors, skipped = map(int, re.search(_MAVEN, line).groups())
        return {**_summary([(failed, "failed"), (errors, "errors"), (skipped, "skipped")]),
                "passed": run - failed - errors - skipped, "total": run}
    return None


def parse(command: str, stdout: str, junit_files: list[Path] | None = None) -> dict:
    """Return structured counts from junit_files, summary, or both.

    Prefers JUnit XML when available and parseable.
    """
    if junit_files:
        result = parse_junit(junit_files)
        if result is not None:
            return result
    if stdout:
        result = parse_summary(command, stdout)
        if result is not None:
            return result
    return {"source": "none"}


# ---------- helpers ----------

def _last_matching_line(lines: list[str], pattern: str) -> str | None:
    """Return the last line matching *pattern*, or None."""
    compiled = re.compile(pattern)
    result = None
    for line in lines:
        if compiled.search(line):
            result = line
    return result
