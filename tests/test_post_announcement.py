import os, sys
from datetime import date
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import post_announcement as pa


def test_add_months_basic():
    assert pa.add_months(date(2026, 11, 4), 1) == date(2026, 12, 4)


def test_add_months_year_rollover():
    assert pa.add_months(date(2026, 12, 15), 1) == date(2027, 1, 15)


def test_add_months_clamps_to_month_end():
    assert pa.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)


def test_args_defaults():
    a = pa.parse_args(["--title", "T", "--body", "x"])
    assert a.category is None and a.expire_months == 1 and not a.no_pin


def test_body_and_body_file_exclusive():
    with pytest.raises(SystemExit):
        pa.parse_args(["--title", "T", "--body", "x", "--body-file", "f"])


def test_read_body_converts_literal_backslash_n():
    a = pa.parse_args(["--title", "T", "--body", "第一段\n第二段"])
    assert pa.read_body(a) == "第一段\n第二段"


def test_read_body_file_utf8_bom(tmp_path):
    f = tmp_path / "b.txt"
    f.write_bytes("﻿甲\r\n乙".encode("utf-8"))
    a = pa.parse_args(["--title", "T", "--body-file", str(f)])
    assert pa.read_body(a).splitlines() == ["甲", "乙"]


def test_empty_body_and_bad_months_stop_before_browser(capsys):
    assert pa.main(["--title", "T", "--body", "  "]) == 1
    assert pa.main(["--title", "T", "--body", "x", "--expire-months", "0"]) == 1
