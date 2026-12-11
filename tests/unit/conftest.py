"""Shared fixtures for the unit suite.

The tests never touch the network, Steam, Wine or a real game install. External
programs are replaced by small deterministic fakes written into a temp dir, and
every path is redirected into ``tmp_path``.
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cond.envcfg import ModSelection, Settings  # noqa: E402
from cond.log import Logger  # noqa: E402
from cond.paths import Paths  # noqa: E402
from cond.steam import AppInfo  # noqa: E402

FAKE_GAME = '''#!/usr/bin/env python3
"""Stand-in for ConanSandboxServer-Win64-Shipping.exe under Wine."""
import os, signal, sys, time, pathlib

mode = os.environ.get("FAKE_GAME_MODE", "ok")
db = pathlib.Path(os.environ.get("FAKE_GAME_DB", "game.db"))
pidfile = os.environ.get("FAKE_GAME_PIDFILE")
if pidfile:
    pathlib.Path(pidfile).write_text(str(os.getpid()))

def save():
    db.parent.mkdir(parents=True, exist_ok=True)
    with open(db, "ab") as handle:
        handle.write(b"save")
        handle.flush()
        os.fsync(handle.fileno())

if mode == "crash":
    sys.exit(3)

def on_int(signum, frame):
    if mode == "ignore":
        return
    if mode == "noSave":
        sys.exit(0)
    if mode == "marker":
        print("SaveWorld", flush=True)
        sys.exit(0)
    save()
    print("World saved", flush=True)
    sys.exit(0)

def on_term(signum, frame):
    if mode == "ignore":
        return
    sys.exit(1)

signal.signal(signal.SIGINT, on_int)
signal.signal(signal.SIGTERM, on_term)
if pidfile:
    pathlib.Path(pidfile + ".ready").write_text("ready")
print("fake server started", flush=True)
while True:
    time.sleep(0.05)
'''


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    resolved = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    resolved.ensure()
    resolved.wine.mkdir(parents=True, exist_ok=True)
    resolved.backups.mkdir(parents=True, exist_ok=True)
    return resolved


@pytest.fixture
def log() -> Logger:
    return Logger("debug", stream=io.StringIO())


@pytest.fixture
def make_settings():
    def factory(**overrides: object) -> Settings:
        base: dict[str, object] = {
            "admin_password": "admin-secret-1",
            "server_name": "Test Server",
            "server_password": "",
            "max_players": 20,
            "game_port": 7777,
            "query_port": 27015,
            "auto_update": False,
            "backup_enabled": False,
            "mods": ModSelection(managed=False),
            "shutdown_timeout": 1,
            "stop_escalation_timeout": 1,
            "startup_timeout": 60,
            "update_timeout": 30,
            "steam_timeout": 10,
            "steam_retries": 0,
            "health_interval": 2,
            "xvfb_enabled": False,
        }
        base.update(overrides)
        settings = Settings(**base)  # type: ignore[arg-type]
        return settings

    return factory


def install_fake_game(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_path: Path, mode: str = "ok") -> Path:
    binary = tmp_path / "fake-wine"
    binary.write_text(FAKE_GAME, encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("CONAND_WINE_BIN", str(binary))
    monkeypatch.setenv("FAKE_GAME_MODE", mode)
    monkeypatch.setenv("FAKE_GAME_DB", str(db_path))
    monkeypatch.setenv("FAKE_GAME_PIDFILE", str(db_path) + ".pid")
    monkeypatch.setenv("XVFB_ENABLED", "false")
    return binary


def create_install(paths: Paths, build: str = "100") -> None:
    """Materialise a minimal verified install (manifest + exe + marker)."""
    paths.manifest.parent.mkdir(parents=True, exist_ok=True)
    paths.manifest.write_text(
        f'"AppState"\n{{\n\t"appid"\t"443030"\n\t"buildid"\t"{build}"\n'
        '\t"installdir"\t"ConanSandbox"\n}\n',
        encoding="utf-8",
    )
    paths.exe.parent.mkdir(parents=True, exist_ok=True)
    paths.exe.write_bytes(b"MZfake")
    paths.marker.write_text(build + "\n", encoding="utf-8")


class FakeSteam:
    """Deterministic stand-in for :class:`cond.steam.SteamClient`."""

    def __init__(self, paths: Paths, *, installed: str | None = "100", available: str = "100") -> None:
        self.paths = paths
        self.installed = installed
        self.available = available
        self.update_calls: list[str] = []
        self.workshop_calls: list[tuple[int, ...]] = []
        self.workshop_files: dict[int, list[str]] = {}
        self.fail_update = False
        self.app_info_error: Exception | None = None

    def installed_build(self) -> str | None:
        return self.installed

    def installed_state(self) -> dict[str, str]:
        return {"buildid": self.installed} if self.installed else {}

    def app_info(self) -> AppInfo:
        if self.app_info_error is not None:
            raise self.app_info_error
        return AppInfo(available_build=self.available, branches=("public", "conan-exiles-legacy"))

    def verify_installation(self, expected: str) -> None:
        if self.installed != expected:
            from cond.errors import VerificationError

            raise VerificationError(f"installed {self.installed} != {expected}")
        if not self.paths.exe.is_file():
            from cond.errors import VerificationError

            raise VerificationError("missing executable")

    def install_or_update(self, expected: str) -> None:
        self.update_calls.append(expected)
        if self.fail_update:
            from cond.errors import SteamError

            raise SteamError("simulated download failure")
        self.installed = expected
        create_install(self.paths, expected)

    def workshop_download(self, ids: tuple[int, ...], install_dir: Path) -> None:
        self.workshop_calls.append(tuple(ids))
        content = install_dir / "steamapps" / "workshop" / "content" / "440900"
        for mod_id in ids:
            item = content / str(mod_id)
            item.mkdir(parents=True, exist_ok=True)
            names = self.workshop_files.get(mod_id, [f"mod_{mod_id}.pak"])
            for name in names:
                target = item / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f"pak-{mod_id}-{name}".encode())


@pytest.fixture
def fake_steam(paths: Paths) -> FakeSteam:
    return FakeSteam(paths)


def snapshot(path: Path) -> dict[str, bytes]:
    return {str(item.relative_to(path)): item.read_bytes() for item in sorted(path.rglob("*")) if item.is_file()}


def read_log(log: Logger) -> str:
    getter = getattr(log.stream, "getvalue", None)
    assert getter is not None, "logger stream does not support getvalue()"
    return str(getter())


__all__ = [
    "FAKE_GAME",
    "FakeSteam",
    "create_install",
    "install_fake_game",
    "read_log",
    "snapshot",
]

os.environ.setdefault("COLUMNS", "120")
