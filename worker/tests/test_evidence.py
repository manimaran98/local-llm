"""Tests for worker/evidence.py."""

import xml.etree.ElementTree as ET

import pytest

from worker.evidence import parse, parse_junit, parse_summary


# ---------- JUnit helpers ----------

def _junit_xml(testcases: list[str]) -> str:
    """Build a minimal JUnit XML string from a list of testcase snippets."""
    header = '<?xml version="1.0"?>\n<testsuites>\n'
    footer = "</testsuites>\n"
    body = "".join(f"  {tc}\n" for tc in testcases)
    return header + body + footer


# ---------- parse_junit tests ----------

def test_parse_junit_pytest_style(tmp_path):
    """A pytest-style junit file with passed, failure, skipped, error."""
    xml = _junit_xml([
        '<testcase classname="mod" name="test_ok"/>',
        '<testcase classname="mod" name="test_fail"><failure>boom</failure></testcase>',
        '<testcase classname="mod" name="test_skip"><skipped/></testcase>',
        '<testcase classname="mod" name="test_err"><error>crash</error></testcase>',
    ])
    f = tmp_path / "report.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result is not None
    assert result["passed"] == 1
    assert result["failed"] == 1
    assert result["errors"] == 1
    assert result["skipped"] == 1
    assert result["total"] == 4
    assert result["source"] == "junit"
    assert len(result["failures"]) == 2


def test_parse_junit_surefire_two_suites(tmp_path):
    """A surefire-style file with a <testsuites> root wrapping two suites."""
    xml = (
        '<?xml version="1.0"?>\n<testsuites>\n'
        '  <testsuite name="suite1">\n'
        '    <testcase classname="com.Example" name="testA"/>\n'
        '    <testcase classname="com.Example" name="testB"><failure>fail1</failure></testcase>\n'
        '  </testsuite>\n'
        '  <testsuite name="suite2">\n'
        '    <testcase classname="com.Other" name="testC"/>\n'
        '    <testcase classname="com.Other" name="testD"><error>err1</error></testcase>\n'
        '  </testsuite>\n'
        '</testsuites>\n'
    )
    f = tmp_path / "surefire.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result is not None
    assert result["passed"] == 2
    assert result["failed"] == 1
    assert result["errors"] == 1
    assert result["skipped"] == 0
    assert result["total"] == 4


def test_parse_junit_malformed_xml_skipped(tmp_path):
    """A malformed XML file is skipped."""
    f1 = tmp_path / "good.xml"
    f1.write_text(_junit_xml(['<testcase classname="m" name="ok"/>']))
    f2 = tmp_path / "bad.xml"
    f2.write_text("not xml {{{")
    f3 = tmp_path / "good2.xml"
    f3.write_text(_junit_xml(['<testcase classname="m" name="ok2"/>']))
    result = parse_junit([f1, f2, f3])
    assert result is not None
    assert result["passed"] == 2


def test_parse_junit_no_testcases(tmp_path):
    """A file with no <testcase> elements returns None."""
    f = tmp_path / "empty.xml"
    f.write_text('<testsuites></testsuites>')
    assert parse_junit([f]) is None


def test_parse_junit_name_without_classname(tmp_path):
    """When classname is missing, name alone is used."""
    xml = _junit_xml([
        '<testcase name="bare"><failure>msg</failure></testcase>',
    ])
    f = tmp_path / "bare.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result is not None
    assert result["failures"][0]["name"] == "bare"


def test_parse_junit_name_with_classname(tmp_path):
    """When classname is present, classname.name is used."""
    xml = _junit_xml([
        '<testcase classname="com.Foo" name="bar"><failure>msg</failure></testcase>',
    ])
    f = tmp_path / "fq.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result is not None
    assert result["failures"][0]["name"] == "com.Foo.bar"


def test_parse_junit_failure_message_from_attribute(tmp_path):
    """Message comes from the message attribute when present."""
    xml = _junit_xml([
        '<testcase classname="m" name="x"><failure message="attr msg">body</failure></testcase>',
    ])
    f = tmp_path / "attr.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result["failures"][0]["message"] == "attr msg"


def test_parse_junit_failure_message_from_text(tmp_path):
    """Message comes from element text when no message attribute."""
    xml = _junit_xml([
        '<testcase classname="m" name="x"><failure>text msg</failure></testcase>',
    ])
    f = tmp_path / "text.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result["failures"][0]["message"] == "text msg"


def test_parse_junit_failures_capped_at_20(tmp_path):
    """Only up to 20 failure entries are collected."""
    cases = [f'<testcase classname="m" name="fail{i}"><failure>m</failure></testcase>'
             for i in range(30)]
    xml = _junit_xml(cases)
    f = tmp_path / "many.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result is not None
    assert len(result["failures"]) == 20


def test_parse_junit_message_capped_at_500(tmp_path):
    """Message text is capped at 500 characters."""
    long_msg = "x" * 600
    xml = _junit_xml([
        f'<testcase classname="m" name="x"><failure>{long_msg}</failure></testcase>',
    ])
    f = tmp_path / "long.xml"
    f.write_text(xml)
    result = parse_junit([f])
    assert result["failures"][0]["message"] == "x" * 500


# ---------- parse_summary tests ----------

def test_parse_summary_pytest(tmp_path):
    """pytest summary line."""
    stdout = (
        "collected 10 items\n\n"
        "test_mod.py ... [100%]\n"
        "\n"
        "2 failed, 5 passed, 1 skipped in 0.12s\n"
    )
    result = parse_summary("pytest", stdout)
    assert result is not None
    assert result["failed"] == 2
    assert result["passed"] == 5
    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert result["total"] == 8
    assert result["source"] == "summary"
    assert result["failures"] == []


def test_parse_summary_pytest_errors(tmp_path):
    """pytest summary with errors."""
    stdout = "3 errors, 4 passed in 1.0s\n"
    result = parse_summary("pytest", stdout)
    assert result is not None
    assert result["errors"] == 3
    assert result["passed"] == 4
    assert result["total"] == 7


def test_parse_summary_pytest_xfailed_xpassed(tmp_path):
    """pytest summary with xfailed and xpassed."""
    stdout = "1 xfailed, 2 xpassed, 3 passed in 0.5s\n"
    result = parse_summary("pytest", stdout)
    assert result is not None
    assert result["skipped"] == 1
    assert result["passed"] == 5  # 2 xpassed + 3 passed


def test_parse_summary_cargo_two_lines(tmp_path):
    """cargo test with multiple test result lines."""
    stdout = (
        "running 3 tests\n"
        "test result: ok. 2 passed; 0 failed; 1 ignored; 0 measured\n"
        "running 5 tests\n"
        "test result: ok. 4 passed; 1 failed; 0 ignored; 0 measured\n"
    )
    result = parse_summary("cargo test", stdout)
    assert result is not None
    assert result["passed"] == 6
    assert result["failed"] == 1
    assert result["skipped"] == 1
    assert result["total"] == 8


def test_parse_summary_cargo_no_match(tmp_path):
    """cargo test with no matching lines returns None."""
    result = parse_summary("cargo test", "just some text")
    assert result is None


def test_parse_summary_jest(tmp_path):
    """jest-style Tests line."""
    stdout = (
        "Test Suites: 1 failed, 5 passed, 6 total\n"
        "Tests:       1 failed, 5 passed, 6 total\n"
    )
    result = parse_summary("npm test", stdout)
    assert result is not None
    assert result["failed"] == 1
    assert result["passed"] == 5
    assert result["total"] == 6


def test_parse_summary_vitest(tmp_path):
    """vitest-style Tests line."""
    stdout = (
        "Test Files  1 failed | 4 passed (5)\n"
        "Tests  1 failed | 4 passed (5)\n"
    )
    result = parse_summary("npm test", stdout)
    assert result is not None
    assert result["failed"] == 1
    assert result["passed"] == 4
    assert result["total"] == 5


def test_parse_summary_pest(tmp_path):
    """pest-style Tests line."""
    stdout = "Tests:    2 failed, 1 skipped, 10 passed (25 assertions)\n"
    result = parse_summary("pest", stdout)
    assert result is not None
    assert result["failed"] == 2
    assert result["skipped"] == 1
    assert result["passed"] == 10
    assert result["total"] == 13


def test_parse_summary_maven(tmp_path):
    """maven surefire summary line."""
    stdout = (
        "-------------------------------------------------------\n"
        " T E S T S\n"
        "-------------------------------------------------------\n"
        "Tests run: 10, Failures: 2, Errors: 1, Skipped: 3\n"
    )
    result = parse_summary("maven test", stdout)
    assert result is not None
    assert result["passed"] == 4  # 10 - 2 - 1 - 3
    assert result["failed"] == 2
    assert result["errors"] == 1
    assert result["skipped"] == 3
    assert result["total"] == 10


def test_parse_summary_unknown_command(tmp_path):
    """Unknown command returns None."""
    result = parse_summary("unknown cmd", "some output")
    assert result is None


def test_parse_summary_pytest_no_match(tmp_path):
    """pytest with no matching summary line returns None."""
    result = parse_summary("pytest", "no summary here")
    assert result is None


# ---------- parse tests ----------

def test_parse_prefers_junit_over_summary(tmp_path):
    """JUnit result is preferred over summary when available."""
    junit_xml = _junit_xml(['<testcase classname="m" name="ok"/>'])
    f = tmp_path / "report.xml"
    f.write_text(junit_xml)
    result = parse("pytest", "2 failed, 5 passed in 0.1s", [f])
    assert result["source"] == "junit"
    assert result["passed"] == 1
    assert result["failed"] == 0


def test_parse_summary_fallback(tmp_path):
    """When JUnit returns None, summary is used."""
    f = tmp_path / "empty.xml"
    f.write_text("<testsuites></testsuites>")
    result = parse("pytest", "2 failed, 5 passed in 0.1s", [f])
    assert result["source"] == "summary"
    assert result["failed"] == 2


def test_parse_no_match_returns_none_source(tmp_path):
    """When nothing matches, source is 'none'."""
    f = tmp_path / "empty.xml"
    f.write_text("<testsuites></testsuites>")
    result = parse("unknown cmd", "no summary", [f])
    assert result == {"source": "none"}


def test_parse_junit_files_none(tmp_path):
    """When junit_files is None, only summary is tried."""
    result = parse("pytest", "3 passed in 0.1s", None)
    assert result["source"] == "summary"
    assert result["passed"] == 3


def test_parse_empty_junit_files_none(tmp_path):
    """Empty junit_files list does not trigger JUnit parsing."""
    result = parse("pytest", "3 passed in 0.1s", [])
    assert result["source"] == "summary"
    assert result["passed"] == 3


def test_parse_summary_cargo_zero_tests_is_a_count_not_none():
    """'0 passed' is evidence that nothing ran; verification must see total 0, not 'no data'."""
    result = parse_summary("cargo test", "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured\n")
    assert result["total"] == 0 and result["source"] == "summary"


def test_parse_summary_node_test_runner():
    """node --test (spec reporter 'ℹ', TAP '#'): word before number, one line per count."""
    spec = "ℹ tests 4\nℹ suites 0\nℹ pass 2\nℹ fail 1\nℹ cancelled 0\nℹ skipped 1\nℹ todo 0\n"
    r = parse_summary("npm test", spec)
    assert (r["passed"], r["failed"], r["skipped"], r["total"]) == (2, 1, 1, 4)
    assert parse_summary("npm test", "# pass 3\n# fail 0\n")["passed"] == 3
