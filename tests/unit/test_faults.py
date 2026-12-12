"""Fault injection: the failure paths must fail closed and leave no debris."""

from __future__ import annotations

import io
import sqlite3
import stat
from pathlib import Path

import pytest
from conftest import FakeSteam

from cond import backup as backup_module
from cond import portable as portable_module
from cond.backup import BackupManager
from cond.envcfg import ModSelection, Settings
from cond.errors import BackupError, RestoreError, SteamError
from cond.log import Logger
from cond.mods import ModManager
from cond.paths import Paths
from cond.portable import import_source, recover_interrupted_import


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
    return resolved


def _settings() -> Settings:
    return Settings(admin_password="admin-secret-1", backup_enabled=False, backup_retention=5)


def _world(paths: Paths, rows: tuple[str, ...] = ("one",)) -> Path:
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    database = paths.saved_dir / "game.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (x TEXT)")
        connection.execute("DELETE FROM t")
        connection.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
        connection.commit()
    finally:
        connection.close()
    return database


def _rows(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT x FROM t ORDER BY x")]
    finally:
        connection.close()


def test_backup_refuses_when_the_volume_is_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    _world(paths)
    monkeypatch.setattr(backup_module, "free_bytes", lambda _path: 0)
    with pytest.raises(BackupError, match="not enough free space"):
        BackupManager(_settings(), paths, _log()).create()
    assert not list(paths.backups.glob("conanexiles-*.tar.gz"))


def test_failed_archive_write_leaves_no_partial_archive_or_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    _world(paths)
    manager = BackupManager(_settings(), paths, _log())

    def explode(_payload: Path, _target: Path) -> None:
        _target.write_bytes(b"partial")
        raise OSError("simulated disk failure")

    monkeypatch.setattr(manager, "_write_archive", explode)
    with pytest.raises(OSError):
        manager.create()
    assert not list(paths.backups.glob("conanexiles-*.tar.gz"))
    assert not list(paths.backups.glob(".tmp-*")), "the half-written temp archive must be removed"
    assert not list(paths.backups.glob(".work-*")), "the work directory must be removed"


def test_import_refuses_when_the_target_volume_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root = tmp_path / "source" / "ConanSandbox"
    saved = source_root / "Saved"
    saved.mkdir(parents=True)
    connection = sqlite3.connect(saved / "game.db")
    connection.execute("CREATE TABLE t (x TEXT)")
    connection.execute("INSERT INTO t VALUES ('incoming')")
    connection.commit()
    connection.close()
    target = _paths(tmp_path)
    _world(target, ("original",))
    original = _rows(target.saved_dir / "game.db")

    monkeypatch.setattr(portable_module, "free_bytes", lambda _path: 0)
    with pytest.raises(RestoreError, match="not enough free space"):
        import_source(source_root, _settings(), target, _log(), apply=True, attest_legacy=True)
    assert _rows(target.saved_dir / "game.db") == original


def test_mod_failure_keeps_the_previous_generation(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam
) -> None:
    log = _log()
    manager = ModManager(_settings(), paths, fake_steam, log)
    first = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    modlist = paths.modlist.read_bytes()

    fake_steam.fail_update = True

    def down(ids: tuple[int, ...], install_dir: Path) -> None:
        raise SteamError("steam is down")

    fake_steam.workshop_download = down  # type: ignore[method-assign]
    with pytest.raises(SteamError):
        manager.sync(ModSelection(managed=True, ids=(222,)))
    assert paths.modlist.read_bytes() == modlist
    active = manager.active_generation()
    assert active is not None and active.generation_id == first.generation_id


def test_read_only_target_does_not_leave_a_partial_world(tmp_path: Path) -> None:
    source_root = tmp_path / "source" / "ConanSandbox"
    saved = source_root / "Saved"
    saved.mkdir(parents=True)
    connection = sqlite3.connect(saved / "game.db")
    connection.execute("CREATE TABLE t (x TEXT)")
    connection.commit()
    connection.close()

    target = _paths(tmp_path)
    target.saved_dir.mkdir(parents=True, exist_ok=True)
    for path in (target.saved_dir,):
        path.chmod(0o555)
    try:
        with pytest.raises((OSError, RestoreError)):
            import_source(source_root, _settings(), target, _log(), apply=True, attest_legacy=True)
    finally:
        target.saved_dir.chmod(0o755)
    assert not (target.saved_dir / "game.db").exists()
    assert not (target.saved_dir / ".import-game.db").exists()
    _ = stat


def test_interrupted_import_journal_is_reported_and_cleared(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    journal = paths.state_dir / "portable-import.json"
    journal.write_text('{"phase": "applying", "target": "/x"}', encoding="utf-8")
    payload = recover_interrupted_import(paths, _log())
    assert payload is not None and payload["phase"] == "applying"
    assert not journal.exists()
    assert recover_interrupted_import(paths, _log()) is None


def test_restore_refuses_a_running_server(tmp_path: Path) -> None:
    from cond.fsutil import file_lock

    paths = _paths(tmp_path)
    _world(paths)
    manager = BackupManager(_settings(), paths, _log())
    archive = manager.create()
    assert archive is not None
    with file_lock(paths.locks_dir / "lifecycle.lock"), pytest.raises(RestoreError, match="running"):
        manager.restore(archive.path)


def test_corrupt_archive_is_refused_before_extraction(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _world(paths)
    manager = BackupManager(_settings(), paths, _log())
    archive = manager.create()
    assert archive is not None
    archive.path.write_bytes(archive.path.read_bytes()[:512])
    with pytest.raises(BackupError, match="checksum mismatch"):
        manager.restore(archive.path)
    assert _rows(paths.saved_dir / "game.db") == ["one"]
