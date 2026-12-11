"""SteamCMD behaviour, verified against fake binaries rather than the network."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from conftest import create_install

from cond import APP_ID, BRANCH
from cond.errors import SteamError, VerificationError
from cond.paths import Paths
from cond.steam import SteamClient, extract_block

APP_INFO = '''"443030"
{
\t"depots"
\t{
\t\t"branches"
\t\t{
\t\t\t"public" { "buildid" "999" }
\t\t\t"conan-exiles-legacy" { "buildid" "1234567" }
\t\t}
\t}
}
'''

FAKE_STEAMCMD = """#!/usr/bin/env python3
import os, pathlib, sys, time

state = pathlib.Path(os.environ["FAKE_STEAMCMD_STATE"])
count = int(state.read_text()) if state.exists() else 0
state.write_text(str(count + 1))
mode = os.environ.get("FAKE_STEAMCMD_MODE", "ok")
args = sys.argv[1:]

if mode == "sleep":
    time.sleep(30)
if mode == "fail" or (mode == "fail-twice" and count < 2):
    print("Error! App '443030' state is 0x202 after update job.")
    sys.exit(1)
if mode == "public-only":
    print('"443030" { "depots" { "branches" { "public" { "buildid" "999" } } } }')
    sys.exit(0)
if "+app_info_print" in args:
    print("Redirecting stderr to '/opt/steamcmd/logs/stderr.txt'")
    print(%(app_info)r)
    sys.exit(0)
if "+runscript" in args:
    root = pathlib.Path(os.environ["FAKE_INSTALL_DIR"])
    (root / "steamapps").mkdir(parents=True, exist_ok=True)
    (root / "steamapps" / "appmanifest_443030.acf").write_text(
        '"AppState"\\n{\\n\\t"appid"\\t"443030"\\n\\t"buildid"\\t"1234567"\\n}\\n'
    )
    exe = root / "ConanSandbox" / "Binaries" / "Win64" / "ConanSandboxServer-Win64-Shipping.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    print("Success! App '443030' fully installed.")
    sys.exit(0)
sys.exit(0)
"""


def make_steamcmd(tmp_path: Path, paths: Paths, monkeypatch: pytest.MonkeyPatch, mode: str = "ok") -> Path:
    script = tmp_path / "steamcmd.sh"
    script.write_text(FAKE_STEAMCMD % {"app_info": APP_INFO}, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_STEAMCMD_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FAKE_STEAMCMD_MODE", mode)
    monkeypatch.setenv("FAKE_INSTALL_DIR", str(paths.root))
    return script


def client(paths: Paths, log, binary: Path, settings) -> SteamClient:
    return SteamClient(settings, paths, log, binary=str(binary))


def test_install_script_pins_the_legacy_branch(paths: Paths, log, make_settings):
    steam = SteamClient(make_settings(), paths, log, binary="/bin/true")
    script = steam.render_install_script()
    assert f"app_update {APP_ID} -beta {BRANCH} validate" in script
    assert "@sSteamCmdForcePlatformType windows" in script
    assert "login anonymous" in script
    assert "public" not in script


def test_app_info_reads_the_legacy_branch(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch)
    steam = client(paths, log, binary, make_settings())
    info = steam.app_info()
    assert info.available_build == "1234567"
    assert "conan-exiles-legacy" in info.branches


def test_missing_legacy_branch_fails_closed(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch, mode="public-only")
    steam = client(paths, log, binary, make_settings())
    with pytest.raises(SteamError, match="Legacy"):
        steam.app_info()


def test_steamcmd_error_output_is_detected(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch, mode="fail")
    steam = client(paths, log, binary, make_settings())
    with pytest.raises(SteamError, match="App '443030'"):
        steam.app_info()


def test_timeout_is_bounded_and_reported(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch, mode="sleep")
    steam = client(paths, log, binary, make_settings(steam_timeout=1))
    with pytest.raises(SteamError, match="timed out"):
        steam.app_info()


def test_retry_recovers_once_steamcmd_succeeds(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch, mode="fail-twice")
    steam = client(paths, log, binary, make_settings(steam_retries=2))
    steam.install_or_update("1234567")
    assert steam.installed_build() == "1234567"
    assert paths.exe.is_file()


def test_install_verifies_the_result_instead_of_the_exit_code(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    binary = make_steamcmd(tmp_path, paths, monkeypatch)
    monkeypatch.setenv("FAKE_STEAMCMD_MODE", "ok")
    steam = client(paths, log, binary, make_settings())
    # The fake writes the manifest only for runscript; the first attempt writes
    # build 1234567 while we ask for something else, so verification must fail.
    with pytest.raises(SteamError, match="failed after"):
        steam.install_or_update("7654321")


def test_verify_rejects_wrong_build_missing_exe_and_wrong_branch(paths: Paths, log, make_settings):
    steam = SteamClient(make_settings(), paths, log, binary="/bin/true")
    create_install(paths, "100")
    steam.verify_installation("100")
    with pytest.raises(VerificationError, match="expected"):
        steam.verify_installation("101")

    paths.exe.write_bytes(b"")
    with pytest.raises(VerificationError, match="executable"):
        steam.verify_installation("100")

    create_install(paths, "100")
    paths.manifest.write_text(
        '"AppState"\n{\n\t"appid"\t"443030"\n\t"buildid"\t"100"\n\t"BetaKey"\t"public"\n}\n',
        encoding="utf-8",
    )
    with pytest.raises(VerificationError, match="branch"):
        steam.verify_installation("100")


def test_installed_build_is_none_without_a_manifest(paths: Paths, log, make_settings):
    steam = SteamClient(make_settings(), paths, log, binary="/bin/true")
    assert steam.installed_build() is None
    assert steam.installed_state() == {}


def test_workshop_download_retries_transient_failures(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    from cond.errors import SteamError

    steam = SteamClient(make_settings(steam_retries=1), paths, log, binary="/bin/true")
    staging = tmp_path / "staging"
    calls = {"count": 0}

    def fake_invoke(args, *, timeout, purpose):
        calls["count"] += 1
        if calls["count"] == 1:
            raise SteamError("transient workshop failure")
        item = staging / "steamapps" / "workshop" / "content" / "440900" / "555"
        item.mkdir(parents=True, exist_ok=True)
        (item / "a.pak").write_bytes(b"pak")
        return ""

    monkeypatch.setattr(steam, "_invoke", fake_invoke)
    steam.workshop_download((555,), staging)
    assert calls["count"] == 2


def test_workshop_download_fails_after_retries(paths: Paths, log, make_settings, tmp_path, monkeypatch):
    from cond.errors import SteamError

    steam = SteamClient(make_settings(steam_retries=1), paths, log, binary="/bin/true")

    def always_fail(args, *, timeout, purpose):
        raise SteamError("nope")

    monkeypatch.setattr(steam, "_invoke", always_fail)
    with pytest.raises(SteamError, match="after 2 attempt"):
        steam.workshop_download((555,), tmp_path / "staging")


def test_extract_block_returns_none_for_unrelated_output():
    assert extract_block("no payload here", "443030") is None
