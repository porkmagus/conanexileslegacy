"""Administration over RCON and bounded repair."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from conftest import FakeSteam, create_install

from cond.admin import PlayerAdmin, supported_actions, validate_message, validate_player_id
from cond.errors import ConanError, RconError
from cond.log import Logger
from cond.paths import Paths
from cond.repair import apply as repair_apply
from cond.repair import inspect as repair_inspect
from cond.repair import plan as repair_plan
from cond.repair import reset_prefix_backup


class FakeRcon:
    def __init__(self, responses: dict[str, str] | None = None, default: str = "ok") -> None:
        self.commands: list[str] = []
        self.responses = responses or {}
        self.default = default

    def execute(self, command: str) -> str:
        self.commands.append(command)
        for prefix, response in self.responses.items():
            if command.startswith(prefix):
                return response
        return self.default


def _log() -> Logger:
    return Logger("debug", stream=io.StringIO())


def _paths(tmp_path: Path) -> Paths:
    resolved = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    resolved.ensure()
    resolved.backups.mkdir(parents=True, exist_ok=True)
    resolved.wine.mkdir(parents=True, exist_ok=True)
    return resolved


# --------------------------------------------------------------------------
# admin
# --------------------------------------------------------------------------
def test_supported_commands_are_the_documented_ones() -> None:
    assert supported_actions() == {
        "players": "listplayers",
        "broadcast": "broadcast",
        "kick": "kickplayer",
        "ban": "banplayer",
        "whitelist": "whitelistplayer",
    }


def test_player_id_and_message_validation() -> None:
    assert validate_player_id(" 76561198000000001 ") == "76561198000000001"
    for bad in ("", "abc", "-1", "0", "1 2", "../etc", "1\n2"):
        with pytest.raises(RconError):
            validate_player_id(bad)
    assert validate_message("  server restarting  ") == "server restarting"
    with pytest.raises(RconError, match="control character"):
        validate_message("hello\nkickplayer 1")
    with pytest.raises(RconError, match="longer"):
        validate_message("x" * 201)


def test_admin_builds_exact_commands() -> None:
    client = FakeRcon({"listplayers": "Idx: 0, PlayerID: 76561198000000001"})
    admin = PlayerAdmin(client, _log())
    assert "76561198000000001" in admin.players().response
    admin.kick("76561198000000001")
    admin.ban("76561198000000001")
    admin.whitelist("76561198000000001")
    admin.broadcast("restart in 5")
    assert client.commands == [
        "listplayers",
        "kickplayer 76561198000000001",
        "banplayer 76561198000000001",
        "whitelistplayer 76561198000000001",
        "broadcast restart in 5",
    ]


def test_admin_marks_unsupported_answers() -> None:
    result = PlayerAdmin(FakeRcon(default="Unknown command: whitelistplayer"), _log()).whitelist("12345")
    assert result.unsupported is True


def test_admin_refuses_empty_answer() -> None:
    with pytest.raises(RconError, match="no answer"):
        PlayerAdmin(FakeRcon(default="   "), _log()).players()


# --------------------------------------------------------------------------
# repair
# --------------------------------------------------------------------------
def _settings(**overrides):
    from cond.envcfg import Settings

    base = {"admin_password": "admin-secret-1", "backup_enabled": False}
    base.update(overrides)
    return Settings(**base)


def test_inspect_and_plan_reset_a_stale_marker(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_install(paths, "100")
    paths.marker.write_text("99\n", encoding="utf-8")
    log = _log()

    findings = repair_inspect(_settings(), paths, log)
    plan = repair_plan(findings, _settings(), paths)
    assert [step.id for step in plan.steps] == ["reset-marker"]

    steam = FakeSteam(paths, installed="100")
    payload = repair_apply(_settings(), paths, log, steam=steam, confirm=True)
    assert payload["applied"] is True
    assert paths.marker.read_text(encoding="utf-8").strip() == "100"


def test_missing_executable_triggers_one_bounded_redownload(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_install(paths, "100")
    paths.exe.unlink()
    steam = FakeSteam(paths, installed="100", available="100")
    payload = repair_apply(
        _settings(),
        paths,
        _log(),
        steam=steam,
        available_build=lambda: "100",
        confirm=True,
    )
    assert payload["applied"] is True
    assert steam.update_calls == ["100"]
    assert paths.exe.is_file()


def test_stale_journal_is_reconciled_not_replayed(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_install(paths, "100")
    paths.update_journal.write_text('{"phase": "verifying", "expected": "100"}', encoding="utf-8")
    payload = repair_apply(
        _settings(),
        paths,
        _log(),
        steam=FakeSteam(paths, installed="100"),
        available_build=lambda: "100",
        confirm=True,
    )
    assert payload["applied"] is True
    assert not paths.update_journal.exists()


def test_repair_refuses_while_the_server_runs(tmp_path: Path) -> None:
    from cond.fsutil import file_lock

    paths = _paths(tmp_path)
    create_install(paths, "100")
    with file_lock(paths.locks_dir / "lifecycle.lock"), pytest.raises(ConanError, match="running"):
        repair_apply(_settings(), paths, _log(), steam=FakeSteam(paths), confirm=True)


def test_reinit_prefix_renames_and_never_deletes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_install(paths, "100")
    marker = paths.wine / "old-prefix-file"
    marker.write_text("keep me", encoding="utf-8")
    payload = repair_apply(
        _settings(),
        paths,
        _log(),
        steam=FakeSteam(paths, installed="100"),
        reinit_prefix=True,
        confirm=True,
    )
    assert payload["applied"] is True
    backups = reset_prefix_backup(paths)
    assert backups, "the old prefix must be renamed, not removed"
    assert (backups[0] / "old-prefix-file").read_text(encoding="utf-8") == "keep me"
    assert paths.wine.is_dir() and not any(paths.wine.iterdir())


def test_repair_never_touches_the_world(tmp_path: Path) -> None:
    import sqlite3

    paths = _paths(tmp_path)
    create_install(paths, "100")
    paths.marker.write_text("99\n", encoding="utf-8")
    database = paths.saved_dir / "game.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE t (x TEXT)")
    connection.execute("INSERT INTO t VALUES ('world')")
    connection.commit()
    connection.close()
    before = database.read_bytes()

    repair_apply(
        _settings(),
        paths,
        _log(),
        steam=FakeSteam(paths, installed="100"),
        confirm=True,
    )
    assert database.read_bytes() == before
