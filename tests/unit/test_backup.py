"""Backups, retention, verification and offline restore."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tarfile
from pathlib import Path

import pytest

from cond import backup as backup_module
from cond.backup import BackupManager
from cond.errors import BackupError, RestoreError
from cond.fsutil import file_lock
from cond.paths import Paths


def make_db(path: Path, value: str = "one") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (value TEXT)")
        connection.execute("INSERT INTO t VALUES (?)", (value,))
        connection.commit()
    finally:
        connection.close()


def rows(path: Path) -> list[str]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [row[0] for row in connection.execute("SELECT value FROM t ORDER BY value")]
    finally:
        connection.close()


def manager(paths: Paths, settings, log) -> BackupManager:
    return BackupManager(settings, paths, log)


def test_compression_level_is_honored_and_restores(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    # Compressible rows make the level difference measurable without a big file.
    connection = sqlite3.connect(paths.saved_dir / "game.db")
    connection.execute("CREATE TABLE IF NOT EXISTS filler (value TEXT)")
    connection.executemany("INSERT INTO filler VALUES (?)", [("x" * 4000,) for _ in range(200)])
    connection.commit()
    connection.close()

    low = manager(paths, make_settings(backup_compression_level=1), log).create("manual")
    high = manager(paths, make_settings(backup_compression_level=9), log).create("manual")
    assert low is not None and high is not None
    assert high.size <= low.size, "level 9 must not be larger than level 1"

    verify = manager(paths, make_settings(), log)
    verify.verify(low.path)
    verify.verify(high.path)


def test_no_world_database_means_no_backup(paths: Paths, make_settings, log):
    assert manager(paths, make_settings(), log).create() is None
    assert list(paths.backups.iterdir()) == []


def test_backup_contains_database_config_modlist_and_manifest(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "ServerSettings.ini").write_text("[ServerSettings]\nAdminPassword=x\n", encoding="utf-8")
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text("Z:/mods/a.pak\n", encoding="utf-8")

    info = manager(paths, make_settings(), log).create(reason="manual")
    assert info is not None
    assert info.path.is_file()
    assert info.path.with_suffix(info.path.suffix + ".sha256").is_file()
    assert os.stat(info.path).st_mode & 0o777 == 0o600

    with tarfile.open(info.path, "r:gz") as archive:
        names = set(archive.getnames())
        assert "manifest.json" in names
        assert "Saved/game.db" in names
        assert "Saved/Config/WindowsServer/ServerSettings.ini" in names
        assert "Mods/modlist.txt" in names
        manifest = json.loads(archive.extractfile("manifest.json").read())  # type: ignore[union-attr]
    assert manifest["schema"] == 1
    assert manifest["reason"] == "manual"
    assert any(entry["path"] == "Saved/game.db" for entry in manifest["files"])


def test_wal_database_is_snapshotted_consistently(paths: Paths, make_settings, log):
    database = paths.saved_dir / "game.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE t (value TEXT)")
    connection.execute("INSERT INTO t VALUES ('wal-row')")
    connection.commit()
    try:
        info = manager(paths, make_settings(), log).create()
        assert info is not None
        with tarfile.open(info.path, "r:gz") as archive:
            payload = archive.extractfile("Saved/game.db").read()  # type: ignore[union-attr]
        extracted = paths.backups / "extracted.db"
        extracted.write_bytes(payload)
        assert rows(extracted) == ["wal-row"]
        extracted.unlink()
    finally:
        connection.close()


def test_verify_detects_tampering(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    with open(info.path, "ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(BackupError, match="checksum mismatch"):
        manager(paths, make_settings(), log).verify(info.path)


def test_verify_requires_a_sidecar(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    info.path.with_suffix(info.path.suffix + ".sha256").unlink()
    with pytest.raises(BackupError, match="sidecar"):
        manager(paths, make_settings(), log).verify(info.path)


def test_retention_keeps_newest_and_never_touches_foreign_files(paths: Paths, make_settings, log):
    for index in range(5):
        stamp = f"2026010{index + 1}T000000Z"
        (paths.backups / f"conanexiles-{stamp}-scheduled.tar.gz").write_bytes(b"x")
    foreign = paths.backups / "notes.txt"
    foreign.write_text("mine", encoding="utf-8")

    make_db(paths.saved_dir / "game.db")
    manager(paths, make_settings(backup_retention=2), log).prune()
    names = sorted(path.name for path in paths.backups.iterdir())
    assert len([name for name in names if name.startswith("conanexiles-")]) == 2
    assert "notes.txt" in names


def test_restore_round_trip_restores_the_older_world(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create(reason="before")
    assert info is not None

    make_db(paths.saved_dir / "game.db", "two")
    assert rows(paths.saved_dir / "game.db") == ["one", "two"]

    mgr.restore(info.path)
    assert rows(paths.saved_dir / "game.db") == ["one"]


def test_restore_removes_stale_wal_files(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create()
    assert info is not None
    wal = paths.saved_dir / "game.db-wal"
    wal.write_bytes(b"stale")
    mgr.restore(info.path)
    assert not wal.exists()


def test_restore_refuses_while_the_runtime_holds_the_lifecycle_lock(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create()
    assert info is not None
    with file_lock(paths.locks_dir / "lifecycle.lock", timeout=1), pytest.raises(RestoreError, match="running"):
        mgr.restore(info.path)


def test_restore_refuses_path_traversal(paths: Paths, make_settings, log):
    archive = paths.backups / "conanexiles-20260101T000000Z-evil.tar.gz"
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "evil", "files": [
        {"path": "Saved/game.db", "sha256": "x", "size": 4}
    ]}
    with tarfile.open(archive, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        member = tarfile.TarInfo("Saved/game.db")
        member.size = 4
        tar.addfile(member, io.BytesIO(b"data"))
        evil = tarfile.TarInfo("../evil")
        evil.size = 4
        tar.addfile(evil, io.BytesIO(b"evil"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError, match="escapes"):
        manager(paths, make_settings(), log).restore(archive)


def test_failed_integrity_check_leaves_the_world_untouched(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "keep")
    before = (paths.saved_dir / "game.db").read_bytes()
    archive = paths.backups / "conanexiles-20260101T000001Z-bad.tar.gz"
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:01Z", "reason": "bad", "files": [
        {"path": "Saved/game.db", "sha256": "x", "size": 7}
    ]}
    with tarfile.open(archive, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        entry = tarfile.TarInfo("manifest.json")
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
        member = tarfile.TarInfo("Saved/game.db")
        member.size = 7
        tar.addfile(member, io.BytesIO(b"garbage"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError):
        manager(paths, make_settings(), log).restore(archive)
    assert (paths.saved_dir / "game.db").read_bytes() == before


def test_disk_space_is_checked_before_writing(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    monkeypatch.setattr(backup_module, "free_bytes", lambda _path: 1024)
    with pytest.raises(BackupError, match="free space"):
        manager(paths, make_settings(), log).create()


def test_concurrent_backups_are_serialised_and_both_complete(paths: Paths, make_settings, log):
    import threading

    make_db(paths.saved_dir / "game.db")
    mgr = manager(paths, make_settings(backup_retention=10), log)
    errors: list[BaseException] = []
    results: list[object] = []

    def worker() -> None:
        try:
            results.append(mgr.create(reason="concurrent"))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors
    assert len([item for item in results if item is not None]) == 2
    assert len([path for path in paths.backups.iterdir() if path.name.endswith(".tar.gz")]) == 2


def test_restore_creates_a_pre_restore_safety_copy(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create(reason="first")
    assert info is not None
    make_db(paths.saved_dir / "game.db", "two")
    mgr.restore(info.path)
    reasons = [path.name for path in paths.backups.iterdir() if "pre-restore" in path.name]
    assert reasons, "a pre-restore archive must be written"


def test_two_backups_in_the_same_second_get_distinct_ids(paths, make_settings, log, monkeypatch):
    """Identical content in one second must not share a remote prefix."""
    import datetime as datetime_module

    from cond import backup as backup_module

    class FrozenDatetime(datetime_module.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime_module.datetime(2026, 1, 1, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(backup_module, "datetime", FrozenDatetime)
    saved = paths.saved_dir
    saved.mkdir(parents=True, exist_ok=True)
    import sqlite3

    connection = sqlite3.connect(saved / "game.db")
    connection.execute("CREATE TABLE world (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()

    manager = backup_module.BackupManager(make_settings(backup_enabled=True), paths, log)
    first = manager.create(reason="manual")
    second = manager.create(reason="manual")
    assert first is not None and second is not None
    assert first.path.name != second.path.name
    assert first.backup_id != second.backup_id
    assert first.backup_id.startswith("20260101T120000Z-")
