"""Remote restore: planning, verification, encryption and clean-volume recovery."""

from __future__ import annotations

import io
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest
from conftest import FakeSteam, create_install
from fake_s3 import FakeS3Client

from cond.backup import BackupManager
from cond.encryption import AgeCipher
from cond.envcfg import EncryptionSettings, RemoteSettings
from cond.errors import EncryptionError, RemoteError, RestoreError
from cond.paths import Paths
from cond.recovery import install_ready, plan, restore
from cond.remote import RemoteManifest, S3Store, sha256_file


def paths_at(tmp_path: Path, name: str) -> Paths:
    base = tmp_path / name
    resolved = Paths(root=base / "data", wine=base / "wine", backups=base / "backups", run=base / "run")
    resolved.ensure()
    resolved.wine.mkdir(parents=True, exist_ok=True)
    resolved.backups.mkdir(parents=True, exist_ok=True)
    return resolved


def make_world(paths: Paths, marker: str = "original") -> None:
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(paths.saved_dir / "game.db")
    connection.execute("CREATE TABLE IF NOT EXISTS world (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO world (value) VALUES (?)", (marker,))
    connection.commit()
    connection.close()


def read_world(paths: Paths) -> list[str]:
    connection = sqlite3.connect(f"file:{paths.saved_dir / 'game.db'}?mode=ro", uri=True)
    try:
        return [row[0] for row in connection.execute("SELECT value FROM world ORDER BY id")]
    finally:
        connection.close()


def remote_settings() -> RemoteSettings:
    return RemoteSettings(enabled=True, endpoint="https://s3.example.test", bucket="backups", prefix="servers/alpha")


def upload(info, store: S3Store) -> None:
    store.put_file(
        store.key(info.backup_id, info.path.name),
        info.path,
        sha256=info.sha256,
        backup_id=info.backup_id,
    )
    store.put_manifest(
        RemoteManifest(
            backup_id=info.backup_id,
            created_at=info.created_at,
            reason=info.reason,
            archive_name=info.path.name,
            archive_sha256=info.sha256,
            archive_size=info.size,
            stored_sha256=info.sha256,
            stored_size=info.size,
            build=info.build,
            mod_ids=info.mod_ids,
        )
    )


@pytest.fixture
def source(tmp_path, make_settings, log):
    paths = paths_at(tmp_path, "source")
    make_world(paths)
    (paths.config_dir).mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "ServerSettings.ini").write_text("[ServerSettings]\nAdminPassword=x\n", encoding="utf-8")
    settings = make_settings(backup_enabled=True)
    info = BackupManager(settings, paths, log).create(reason="manual")
    assert info is not None
    client = FakeS3Client()
    store = S3Store(remote_settings(), log, client=client)
    upload(info, store)
    return info, store, client, settings


def test_plan_is_read_only_and_separates_restored_from_redownloaded(tmp_path, source, log, make_settings):
    info, store, _client, settings = source
    target = paths_at(tmp_path, "target")
    before = {str(path) for path in target.root.rglob("*")}
    result = plan(settings, target, log, store, info.backup_id)
    assert result.install_ready is False
    assert any("install" in step for step in result.steps)
    assert any("re-download" in item or "re-downloaded" in item for item in result.redownloaded) or result.redownloaded
    assert result.manifest["backup_id"] == info.backup_id
    assert {str(path) for path in target.root.rglob("*")} == before


def test_restore_into_a_clean_volume(tmp_path, source, log, make_settings):
    info, store, _client, settings = source
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    steam = FakeSteam(target)
    result = restore(
        settings,
        target,
        log,
        store,
        None,
        info.backup_id,
        apply=True,
        skip_mods=True,
        steam=steam,
    )
    assert result["dry_run"] is False
    assert read_world(target) == ["original"]
    assert (target.config_dir / "ServerSettings.ini").is_file()
    assert result["pre_restore_archive"] is None  # no world existed before
    assert not (target.remote_work / f"{info.backup_id}-{info.path.name}").exists()


def test_restore_writes_a_safety_archive_when_a_world_exists(tmp_path, source, log, make_settings):
    info, store, _client, settings = source
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")
    steam = FakeSteam(target)

    result = restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True, steam=steam)
    assert result["pre_restore_archive"] is not None
    safety = target.backups / result["pre_restore_archive"]
    assert safety.is_file()
    assert read_world(target) == ["original"]


def test_missing_install_requires_an_explicit_flag(tmp_path, source, log, make_settings):
    info, store, _client, settings = source
    target = paths_at(tmp_path, "target")
    with pytest.raises(RestoreError, match="not installed"):
        restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True)
    assert not target.saved_dir.exists()


def test_install_flag_uses_the_normal_steam_path(tmp_path, source, log, make_settings):
    info, store, _client, settings = source
    target = paths_at(tmp_path, "target")
    steam = FakeSteam(target, installed=None)
    result = restore(
        settings,
        target,
        log,
        store,
        None,
        info.backup_id,
        apply=True,
        install=True,
        skip_mods=True,
        steam=steam,
    )
    assert result["installed"] is True
    assert steam.update_calls
    assert install_ready(target)


def test_a_tampered_download_is_rejected_before_any_mutation(tmp_path, source, log, make_settings):
    info, store, client, settings = source
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")
    key = store.key(info.backup_id, info.path.name)
    client.objects[key]["data"] = client.objects[key]["data"][:-5] + b"xxxxx"
    with pytest.raises(RemoteError, match="checksum mismatch"):
        restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == ["current"]


def test_an_archive_with_traversal_members_is_rejected(tmp_path, source, log, make_settings):
    info, store, client, settings = source
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")

    bad_id = "20260101T120000Z-deadbeef"
    bad = tmp_path / "bad" / "conanexiles-20260101T120000Z-manual.tar.gz"
    bad.parent.mkdir()
    manifest = {"schema": 1, "backup_id": bad_id, "created_at": "2026-01-01T12:00:00Z", "reason": "manual", "build": "100", "mod_ids": [], "files": []}
    with tarfile.open(bad, "w:gz") as archive:
        payload = (__import__("json").dumps(manifest, indent=2) + "\n").encode()
        info_member = tarfile.TarInfo("manifest.json")
        info_member.size = len(payload)
        archive.addfile(info_member, io.BytesIO(payload))
        evil = tarfile.TarInfo("../escape.txt")
        evil.size = 3
        archive.addfile(evil, io.BytesIO(b"bad"))
    digest = sha256_file(bad)
    key = store.key(bad_id, bad.name)
    client.objects[key] = {"data": bad.read_bytes(), "metadata": {"conand-sha256": digest}}
    store.put_manifest(
        RemoteManifest(
            backup_id=bad_id,
            created_at=info.created_at,
            reason="manual",
            archive_name=bad.name,
            archive_sha256=digest,
            archive_size=bad.stat().st_size,
            stored_sha256=digest,
            stored_size=bad.stat().st_size,
        )
    )
    with pytest.raises(RestoreError):
        restore(settings, target, log, store, None, bad_id, apply=True, skip_mods=True)
    assert read_world(target) == ["current"]
    assert not (tmp_path / "escape.txt").exists()


def test_mods_are_rehydrated_from_the_archive_ids(tmp_path, source, log, make_settings):
    info, store, _client, settings = source

    class ModSteam(FakeSteam):
        def __init__(self, target):
            super().__init__(target)
            self.workshop_files = {111: ["mod.pak"], 222: ["other.pak"]}

    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    steam = ModSteam(target)
    # Replace the manifest with one that lists mods.
    manifest = store.read_manifest(info.backup_id)
    object.__setattr__(manifest, "mod_ids", (111, 222))
    store.put_manifest(manifest, replace=True)
    result = restore(settings, target, log, store, None, info.backup_id, apply=True, steam=steam)
    assert result["mods"]["skipped"] is False
    assert result["mods"]["ids"] == [111, 222]
    assert steam.workshop_calls == [(111, 222)]
    assert paths_at(tmp_path, "target").modlist.is_file()


@pytest.fixture
def age_keys(tmp_path):
    if shutil.which("age") is None or shutil.which("age-keygen") is None:
        pytest.skip("age and age-keygen are required")
    first = tmp_path / "one.key"
    second = tmp_path / "two.key"
    subprocess.run(["age-keygen", "-o", str(first)], check=True, capture_output=True)
    subprocess.run(["age-keygen", "-o", str(second)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(first)], check=True, capture_output=True, text=True).stdout.strip()
    return first, second, recipient


def encrypted_source(tmp_path, source, log, age_keys):
    info, _store, _client, settings = source
    key, other, recipient = age_keys
    encryption = EncryptionSettings(enabled=True, recipient=recipient, identity_file=str(key))
    cipher = AgeCipher(encryption, log)
    ciphertext = tmp_path / f"{info.path.name}.age"
    cipher.encrypt(info.path, ciphertext)
    client = FakeS3Client()
    store = S3Store(remote_settings(), log, client=client)
    digest = sha256_file(ciphertext)
    store.put_file(
        store.key(info.backup_id, ciphertext.name),
        ciphertext,
        sha256=digest,
        backup_id=info.backup_id,
    )
    store.put_manifest(
        RemoteManifest(
            backup_id=info.backup_id,
            created_at=info.created_at,
            reason=info.reason,
            archive_name=ciphertext.name,
            archive_sha256=info.sha256,
            archive_size=info.size,
            stored_sha256=digest,
            stored_size=ciphertext.stat().st_size,
            encryption={"scheme": "age-x25519", "recipient": recipient},
            build=info.build,
            mod_ids=info.mod_ids,
        )
    )
    settings.encryption = encryption
    return info, store, cipher, settings, key, other


def test_encrypted_backup_round_trip(tmp_path, source, log, make_settings, age_keys):
    info, store, cipher, settings, _key, _other = encrypted_source(tmp_path, source, log, age_keys)
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    result = restore(settings, target, log, store, cipher, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == ["original"]
    assert result["encrypted"] is True


def test_wrong_identity_never_touches_the_world(tmp_path, source, log, make_settings, age_keys):
    info, store, _cipher, settings, _key, other = encrypted_source(tmp_path, source, log, age_keys)
    wrong = AgeCipher(
        EncryptionSettings(enabled=True, recipient=settings.encryption.recipient, identity_file=str(other)),
        log,
    )
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")
    with pytest.raises(EncryptionError):
        restore(settings, target, log, store, wrong, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == ["current"]


def test_encrypted_backup_without_a_configured_identity_is_refused(tmp_path, source, log, make_settings, age_keys):
    info, store, _cipher, settings, _key, _other = encrypted_source(tmp_path, source, log, age_keys)
    settings.encryption = EncryptionSettings(enabled=False)
    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    with pytest.raises(EncryptionError, match="encrypted"):
        restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True)

# --------------------------------------------------------------------------
# Agent D: full queue round trip against fake_s3 (create, restore, corrupt)
# --------------------------------------------------------------------------
def queue_upload(paths, info, log, cipher=None):
    from cond.remotequeue import RemoteQueue, RemoteUploader

    client = FakeS3Client()
    remote = remote_settings()
    store = S3Store(remote, log, client=client)
    queue = RemoteQueue(paths.remote_queue, log)
    uploader = RemoteUploader(remote, paths, log, queue, store, cipher=cipher, poll=0.01)
    assert uploader.enqueue(info) is not None
    assert uploader.drain() == 1
    assert queue.stats()["uploaded"] == 1
    return store, client

def test_full_queue_round_trip_create_upload_restore_then_corrupt(tmp_path, make_settings, log):
    source = paths_at(tmp_path, "source")
    make_world(source, "original")
    settings = make_settings(backup_enabled=True)
    info = BackupManager(settings, source, log).create(reason="manual")
    assert info is not None
    store, client = queue_upload(source, info, log)

    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")
    result = restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True)
    assert result["dry_run"] is False
    assert read_world(target) == ["original"]

    # A corrupted stored object must be refused before any mutation.
    key = store.key(info.backup_id, info.path.name)
    client.objects[key]["data"] = client.objects[key]["data"][:-4] + b"xxxx"
    before = read_world(target)
    with pytest.raises(RemoteError, match="checksum mismatch"):
        restore(settings, target, log, store, None, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == before

def test_encrypted_queue_round_trip_fails_closed_on_the_wrong_key(tmp_path, make_settings, log, age_keys):
    key, other, recipient = age_keys
    source = paths_at(tmp_path, "source")
    make_world(source, "original")
    settings = make_settings(backup_enabled=True)
    settings.encryption = EncryptionSettings(enabled=True, recipient=recipient, identity_file=str(key))
    info = BackupManager(settings, source, log).create(reason="manual")
    assert info is not None
    cipher = AgeCipher(settings.encryption, log)
    store, _client = queue_upload(source, info, log, cipher=cipher)

    target = paths_at(tmp_path, "target")
    create_install(target, "100")
    make_world(target, "current")
    wrong = AgeCipher(
        EncryptionSettings(enabled=True, recipient=recipient, identity_file=str(other)), log
    )
    with pytest.raises(EncryptionError):
        restore(settings, target, log, store, wrong, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == ["current"]

    result = restore(settings, target, log, store, cipher, info.backup_id, apply=True, skip_mods=True)
    assert read_world(target) == ["original"]
    assert result["encrypted"] is True
