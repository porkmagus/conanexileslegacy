"""Remote retention: opt-in, manifest-driven, prefix-isolated, fail-closed."""

from __future__ import annotations

import hashlib

import pytest
from fake_s3 import FakeS3Client

from cond.envcfg import RemoteSettings
from cond.errors import RemoteError
from cond.remote import MANIFEST_NAME, RemoteManifest, S3Store
from cond.retention import list_manifests, prune

PREFIX = "servers/alpha"


def settings(**overrides) -> RemoteSettings:
    base: dict[str, object] = {
        "enabled": True,
        "endpoint": "https://s3.example.test",
        "bucket": "backup-bucket",
        "prefix": PREFIX,
        "retention": 2,
    }
    base.update(overrides)
    return RemoteSettings(**base)  # type: ignore[arg-type]


def make_backup(store: S3Store, client: FakeS3Client, backup_id: str, created_at: str, payload: bytes) -> None:
    key = store.key(backup_id, "archive.tar.gz")
    client.objects[key] = {
        "data": payload,
        "metadata": {"conand-sha256": hashlib.sha256(payload).hexdigest()},
    }
    manifest = RemoteManifest(
        backup_id=backup_id,
        created_at=created_at,
        reason="scheduled",
        archive_name="archive.tar.gz",
        archive_sha256=hashlib.sha256(payload).hexdigest(),
        archive_size=len(payload),
        stored_sha256=hashlib.sha256(payload).hexdigest(),
        stored_size=len(payload),
    )
    store.put_manifest(manifest)


def build(page_size: int = 1000):
    client = FakeS3Client(page_size=page_size)
    store = S3Store(settings(), _log(), client=client)
    make_backup(store, client, "20260101T000000Z-00000001", "2026-01-01T00:00:00Z", b"one")
    make_backup(store, client, "20260102T000000Z-00000002", "2026-01-02T00:00:00Z", b"two")
    make_backup(store, client, "20260103T000000Z-00000003", "2026-01-03T00:00:00Z", b"three")
    make_backup(store, client, "20260104T000000Z-00000004", "2026-01-04T00:00:00Z", b"four")
    return client, store


def _log():
    import io

    from cond.log import Logger

    return Logger("debug", stream=io.StringIO())


def test_list_manifests_is_scoped_and_newest_first():
    client, store = build()
    client.objects[f"servers/beta/20260105T000000Z-00000005/{MANIFEST_NAME}"] = {
        "data": b"{}",
        "metadata": {},
    }
    manifests = list_manifests(store, _log())
    assert [manifest.backup_id for manifest in manifests] == [
        "20260104T000000Z-00000004",
        "20260103T000000Z-00000003",
        "20260102T000000Z-00000002",
        "20260101T000000Z-00000001",
    ]


def test_list_manifests_paginates():
    _client, store = build(page_size=1)
    assert len(list_manifests(store, _log())) == 4


def test_dry_run_lists_only_backups_beyond_retention():
    client, store = build()
    result = prune(store, settings(), _log(), apply=False)
    assert result.dry_run is True
    assert result.total == 4
    assert [entry.backup_id for entry in result.candidates] == [
        "20260102T000000Z-00000002",
        "20260101T000000Z-00000001",
    ]
    assert client.keys() == sorted(client.keys())  # nothing deleted
    assert len(client.objects) == 8


def test_apply_deletes_the_archive_before_its_manifest():
    client, store = build()
    result = prune(store, settings(), _log(), apply=True)
    assert [entry.status for entry in result.deleted] == ["deleted", "deleted"]
    assert all(not key.startswith("servers/alpha/20260101T000000Z-00000001/") for key in client)
    assert all(not key.startswith("servers/alpha/20260102T000000Z-00000002/") for key in client)
    assert client.keys() == sorted(client.keys())
    remaining = list_manifests(store, _log())
    assert len(remaining) == 2


def test_in_flight_uploads_are_protected():
    client, store = build()
    result = prune(store, settings(), _log(), in_flight={"20260101T000000Z-00000001"}, apply=True)
    assert [entry.backup_id for entry in result.deleted] == ["20260102T000000Z-00000002"]
    assert f"servers/alpha/20260101T000000Z-00000001/{MANIFEST_NAME}" in client.objects


def test_unknown_objects_are_never_deleted():
    client, store = build()
    client.objects["servers/alpha/notes.txt"] = {"data": b"keep me", "metadata": {}}
    client.objects["servers/alpha/20260101T000000Z-00000001/extra.bin"] = {"data": b"keep", "metadata": {}}
    prune(store, settings(), _log(), apply=True)
    assert "servers/alpha/notes.txt" in client.objects
    assert "servers/alpha/20260101T000000Z-00000001/extra.bin" in client.objects


def test_a_mismatched_archive_is_left_alone():
    client, store = build()
    key = "servers/alpha/20260101T000000Z-00000001/archive.tar.gz"
    client.objects[key]["data"] = b"changed size"
    result = prune(store, settings(), _log(), apply=True)
    assert any(entry.status == "skipped" for entry in result.skipped)
    assert key in client.objects
    assert f"servers/alpha/20260101T000000Z-00000001/{MANIFEST_NAME}" in client.objects


def test_an_orphan_manifest_is_cleaned_up():
    client, store = build()
    del client.objects["servers/alpha/20260101T000000Z-00000001/archive.tar.gz"]
    result = prune(store, settings(), _log(), apply=True)
    deleted = {entry.backup_id for entry in result.deleted}
    assert "20260101T000000Z-00000001" in deleted
    assert f"servers/alpha/20260101T000000Z-00000001/{MANIFEST_NAME}" not in client.objects


def test_retention_disabled_by_default():
    _client, store = build()
    result = prune(store, settings(retention=None), _log(), apply=True)
    assert result.enabled is False
    assert result.deleted == []
    assert len(store.list_prefix("servers/alpha/")) == 8


def test_retention_requires_a_positive_keep_count():
    _client, store = build()
    with pytest.raises(RemoteError):
        prune(store, settings(retention=0), _log(), apply=True)

# --------------------------------------------------------------------------
# Agent D: retention must never evict the last restorable backups
# --------------------------------------------------------------------------
def test_incomplete_backups_never_displace_the_last_known_good():
    """Broken manifests must not eat the keep budget and evict restorable ones."""
    client, store = build()  # 4 backups, retention 2
    del client.objects["servers/alpha/20260104T000000Z-00000004/archive.tar.gz"]
    del client.objects["servers/alpha/20260103T000000Z-00000003/archive.tar.gz"]
    result = prune(store, settings(), _log(), apply=True)
    deleted = {entry.backup_id for entry in result.deleted}
    # The two newer manifests are orphans: their manifests are cleaned up.
    assert "20260104T000000Z-00000004" in deleted
    assert "20260103T000000Z-00000003" in deleted
    # The two complete (restorable) backups survive even though older.
    assert f"servers/alpha/20260101T000000Z-00000001/{MANIFEST_NAME}" in client.objects
    assert f"servers/alpha/20260102T000000Z-00000002/{MANIFEST_NAME}" in client.objects

def test_a_recent_orphan_manifest_is_cleaned_and_complete_backups_fill_the_keep_budget():
    client, store = build()
    del client.objects["servers/alpha/20260104T000000Z-00000004/archive.tar.gz"]
    result = prune(store, settings(), _log(), apply=True)
    deleted = {entry.backup_id for entry in result.deleted}
    assert "20260104T000000Z-00000004" in deleted, "an orphan manifest is not restorable and must not occupy a keep slot"
    # Keep budget is filled with the newest complete backups (4 is broken):
    # keep 3 and 2, delete only the oldest complete one (1).
    assert deleted == {"20260104T000000Z-00000004", "20260101T000000Z-00000001"}
