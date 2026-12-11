"""INI editing must be surgical: operators own these files."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cond.ini import IniDocument, write_text_atomic

SAMPLE = """; operator comment
[ServerSettings]
PVPEnabled=False
AdminPassword=ChangeMe
CustomOperatorKey=keep-me

; another section
[URL]
Port=7777
"""


def test_set_existing_key_preserves_everything_else():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.set("ServerSettings", "AdminPassword", "s3cret-value")
    rendered = doc.render()
    assert rendered.startswith("; operator comment\n")
    assert "CustomOperatorKey=keep-me" in rendered
    assert "AdminPassword=s3cret-value" in rendered
    assert "; another section" in rendered


def test_set_is_idempotent():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.set("ServerSettings", "PVPEnabled", "True")
    once = doc.render()
    assert not doc.set("ServerSettings", "PVPEnabled", "True")
    assert doc.render() == once


def test_add_key_to_existing_section():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.set("ServerSettings", "MaxPlayers", "40")
    assert "MaxPlayers=40" in doc.render()
    assert doc.get("ServerSettings", "MaxPlayers") == "40"


def test_add_new_section_at_the_end():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.set("RconPlugin", "RconEnabled", "1")
    rendered = doc.render()
    assert rendered.rstrip().endswith("RconEnabled=1")
    assert "[RconPlugin]" in rendered


def test_get_is_case_insensitive_and_trimmed():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.get("serversettings", "pvpENABLED") == "False"
    assert doc.get("ServerSettings", "missing") is None


def test_crlf_line_endings_are_preserved():
    doc = IniDocument.from_text("[A]\r\nKey=1\r\n")
    doc.set("A", "Key", "2")
    assert doc.render() == "[A]\r\nKey=2\r\n"


def test_values_with_spaces_and_special_characters():
    doc = IniDocument.from_text(SAMPLE)
    doc.set("ServerSettings", "ServerName", "Conan & Friends [EU] — \"quoted\"")
    assert doc.get("ServerSettings", "ServerName") == 'Conan & Friends [EU] — "quoted"'
    assert "ServerName=Conan & Friends [EU] — \"quoted\"" in doc.render()


def test_newline_in_value_is_rejected():
    doc = IniDocument.from_text(SAMPLE)
    with pytest.raises(ValueError):
        doc.set("ServerSettings", "Bad", "line1\nline2")


def test_remove_key_only_removes_that_line():
    doc = IniDocument.from_text(SAMPLE)
    assert doc.remove("ServerSettings", "PVPEnabled")
    assert "PVPEnabled" not in doc.render()
    assert "AdminPassword=ChangeMe" in doc.render()
    assert not doc.remove("ServerSettings", "NotThere")


def test_write_is_atomic_and_skips_unchanged_files(tmp_path: Path):
    target = tmp_path / "Engine.ini"
    write_text_atomic(target, SAMPLE)
    first_mtime = target.stat().st_mtime_ns
    doc = IniDocument.from_path(target)
    assert not doc.write(target), "unchanged document should not be rewritten"
    assert target.stat().st_mtime_ns == first_mtime
    assert doc.set("URL", "Port", "7778")
    assert doc.write(target)
    assert "Port=7778" in target.read_text()
    assert not list(tmp_path.glob(".tmp-*"))


def test_missing_file_starts_empty(tmp_path: Path):
    doc = IniDocument.from_path(tmp_path / "missing.ini")
    assert doc.render() == ""
    assert doc.set("A", "B", "C")
    assert doc.render() == "[A]\nB=C\n"


def test_utf8_bom_and_unicode_survive(tmp_path: Path):
    target = tmp_path / "Game.ini"
    target.write_text("\ufeff[Section]\nName=Ünïcode\n", encoding="utf-8")
    doc = IniDocument.from_path(target)
    assert doc.get("Section", "Name") == "Ünïcode"
    doc.set("Section", "Name", "Ñew")
    doc.write(target)
    assert "Ñew" in target.read_text(encoding="utf-8")


def test_file_mode_is_restrictive(tmp_path: Path):
    target = tmp_path / "ServerSettings.ini"
    write_text_atomic(target, SAMPLE, mode=0o640)
    assert os.stat(target).st_mode & 0o777 == 0o640
