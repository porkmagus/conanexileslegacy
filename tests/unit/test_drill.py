"""The recovery drill: isolated, read-only against the live world."""

from __future__ import annotations

import hashlib
import io
import sqlite3
from pathlib import Path

import pytest
from fake_s3 import FakeS3Client

from cond.backup import BackupManager
from cond.drill import run as drill_run
from cond.envcfg import RemoteSettings, Settings
from cond.errors import ConanError
from cond.log import Logger
from cond.paths import Paths
from cond.remote import RemoteManifest


def _log() -> Logger:
    return Logger("debug", stream=io.StringIO())


def _settings(remote: bool = True) -> Settings:
    return Settings(
        admin_password="admin-secret-1",
        backup_enabled=False,
        remote=RemoteSettings(
            enabled=remote,
            endpoint="https://s3.example.test",
            bucket="backup-bucket",
            prefix="servers/alpha",
            region="us-east-1",
        ),
    )


def _paths(tmp_path: Path) -> Paths:
    paths = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    paths.ensure()
    paths.backups.mkdir(parents=True, exist_ok=True)
    return paths


def _world(paths: Paths) -> Path:
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    database = paths.saved_dir / "game.db"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE t (x TEXT)")
    connection.execute("INSERT INTO t VALUES ('drill')")
    connection.commit()
    connection.close()
    return database


def test_drill_verifies_a_remote_backup_without_touching_the_world(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    database = _world(paths)
    archive = BackupManager(_settings(), paths, _log()).create(reason="scheduled")
    assert archive is not None
    before = database.read_bytes()

    from cond.remote import S3Store

    store = S3Store(_settings().remote, _log(), client=FakeS3Client(), part_size=8)
    digest = hashlib.sha256(archive.path.read_bytes()).hexdigest()
    key = store.key(archive.backup_id, archive.path.name)
    store.put_file(key, archive.path, sha256=digest, backup_id=archive.backup_id)
    manifest = RemoteManifest(
        backup_id=archive.backup_id,
        created_at="2026-12-12T02:00:00Z",
        reason="scheduled",
        archive_name=archive.path.name,
        archive_sha256=digest,
        archive_size=archive.path.stat().st_size,
        stored_sha256=digest,
        stored_size=archive.path.stat().st_size,
        build="1234567",
        mod_ids=(111,),
    )
    store.put_manifest(manifest)

    payload = drill_run(_settings(), paths, _log(), store=store)

    assert payload["ok"] is True
    assert payload["backup_id"] == archive.backup_id
    assert payload["databases"] == [{"name": "game.db", "quick_check": "ok"}]
    assert payload["active_volumes_touched"] is False
    assert payload["game_booted"] is False
    assert database.read_bytes() == before
    assert not list(paths.remote_work.glob("drill-*")), "the private copy must be removed"


def test_drill_requires_remote_configuration(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with pytest.raises(ConanError, match="not configured"):
        drill_run(_settings(remote=False), paths, _log())


def test_drill_reports_a_missing_object(tmp_path: Path) -> None:
    from cond.remote import S3Store

    paths = _paths(tmp_path)
    _world(paths)
    archive = BackupManager(_settings(), paths, _log()).create(reason="scheduled")
    assert archive is not None
    store = S3Store(_settings().remote, _log(), client=FakeS3Client(), part_size=8)
    digest = hashlib.sha256(archive.path.read_bytes()).hexdigest()
    store.put_manifest(
        RemoteManifest(
            backup_id=archive.backup_id,
            created_at="2026-12-12T02:00:00Z",
            reason="scheduled",
            archive_name=archive.path.name,
            archive_sha256=digest,
            archive_size=archive.path.stat().st_size,
            stored_sha256=digest,
            stored_size=archive.path.stat().st_size,
        )
    )
    with pytest.raises(ConanError):
        drill_run(_settings(), paths, _log(), store=store)
