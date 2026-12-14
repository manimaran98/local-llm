"""Workspace tool behaviour that broke on a real PHP/Laravel repo (2026-12-14)."""

import pytest

from worker.agent import Workspace


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Service.php").write_text(
        "<?php\n" + "".join(f"// line {i}\n" for i in range(2, 451)) + "class Service {}\n")
    (tmp_path / "vendor" / "lib").mkdir(parents=True)
    (tmp_path / "vendor" / "lib" / "Service.php").write_text("class Service {}\n")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0\0class Service")
    return Workspace(tmp_path, ["app/*"], [])


def test_read_file_pages_long_files(ws):
    first = ws.read_file("app/Service.php")
    assert first.startswith("    1| <?php") and "  200| // line 200" in first
    assert "  201|" not in first and "start_line=201" in first
    last = ws.read_file("app/Service.php", start_line=401)
    assert "  451| class Service {}" in last and "[end of file, 451 lines]" in last
    assert len(first) < 8000  # never hits the tool-output cap


def test_search_covers_all_text_files_but_skips_vendor_and_binary(ws):
    out = ws.search(r"class Service")
    assert out == "app/Service.php:451: class Service {}"


def test_search_single_file_path(ws):
    assert ws.search("line 300", "app/Service.php") == "app/Service.php:300: // line 300"


def test_list_files_skips_vendor(ws):
    assert "vendor" not in ws.list_files()
