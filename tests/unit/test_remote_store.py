"""The remote object contract: keys, ordering, integrity, idempotency."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fake_s3 import FakeS3Client

from cond.envcfg import RemoteSettings
from cond.errors import RemoteError
from cond.remote import (
    MANIFEST_NAME,
    RemoteManifest,
    S3Store,
    backup_id_for,
    object_key,
    parse_backup_id,
)

BACKUP_ID = "20260101T120000Z-0123abcd"


def settings(**overrides) -> RemoteSettings:
    base: dict[str, object] = {
        "enabled": True,
        "endpoint": "https://s3.example.test",
        "bucket": "backup-bucket",
        "prefix": "servers/alpha",
        "region": "us-east-1",
    }
    base.update(overrides)
    return RemoteSettings(**base)  # type: ignore[arg-type]


def archive(tmp_path: Path, content: bytes = b"archive-bytes", name: str = "conanexiles-20260101T120000Z-scheduled.tar.gz") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def store_for(client: FakeS3Client, **overrides) -> S3Store:
    return S3Store(settings(**overrides), _log(), client=client, part_size=8)


def _log():
    import io

    from cond.log import Logger

    return Logger("debug", stream=io.StringIO())


def manifest_for(path: Path, *, encrypted: bool = False) -> RemoteManifest:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stored = path.with_suffix(path.suffix + ".age")
    stored.write_bytes(b"ciphertext-" + path.read_bytes())
    stored_digest = hashlib.sha256(stored.read_bytes()).hexdigest()
    return RemoteManifest(
        backup_id=BACKUP_ID,
        created_at="2026-01-01T12:00:00Z",
        reason="scheduled",
        archive_name=stored.name if encrypted else path.name,
        archive_sha256=digest,
        archive_size=path.stat().st_size,
        stored_sha256=stored_digest if encrypted else digest,
        stored_size=stored.stat().st_size if encrypted else path.stat().st_size,
        encryption={"scheme": "age-x25519", "recipient": "age1test", "fingerprint": "abc"} if encrypted else None,
        build="24269196",
        mod_ids=(111, 222),
    )


# --------------------------------------------------------------------------
# identifiers and keys
# --------------------------------------------------------------------------
def test_backup_id_is_stable_and_validated():
    assert backup_id_for("20260101T120000Z", "a" * 64) == "20260101T120000Z-aaaaaaaa"
    assert parse_backup_id(BACKUP_ID) == BACKUP_ID
    for bad in ("", "2026", "../../etc", "20260101T120000Z-ZZZZZZZZ", BACKUP_ID + "/x"):
        with pytest.raises(RemoteError):
            parse_backup_id(bad)


def test_object_key_rejects_traversal_and_unsafe_names():
    assert object_key("servers/alpha", BACKUP_ID, "a.tar.gz") == f"servers/alpha/{BACKUP_ID}/a.tar.gz"
    with pytest.raises(RemoteError):
        object_key("../x", BACKUP_ID, "a.tar.gz")
    with pytest.raises(RemoteError):
        object_key("servers/alpha", BACKUP_ID, "../escape")
    with pytest.raises(RemoteError):
        object_key("servers/alpha", BACKUP_ID, ".hidden")
    with pytest.raises(RemoteError):
        object_key("servers/alpha", BACKUP_ID, "sub/dir.tar.gz")


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------
def test_manifest_round_trip(tmp_path):
    entry = manifest_for(archive(tmp_path))
    decoded = RemoteManifest.from_json(entry.to_json())
    assert decoded == entry
    assert decoded.encrypted is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("archive_name", "../../etc/passwd"),
        ("archive_sha256", "not-a-hash"),
        ("stored_sha256", "0" * 63),
        ("schema", 99),
        ("archive_size", -1),
        ("mod_ids", ["x"]),
    ],
)
def test_manifest_rejects_invalid_fields(tmp_path, field, value):
    entry = manifest_for(archive(tmp_path))
    payload = entry.as_dict()
    payload[field] = value
    with pytest.raises(RemoteError):
        RemoteManifest.from_json(json.dumps(payload).encode())


def test_manifest_rejects_non_json():
    with pytest.raises(RemoteError):
        RemoteManifest.from_json(b"<html>")


# --------------------------------------------------------------------------
# uploads
# --------------------------------------------------------------------------
def test_put_file_records_our_checksum_not_an_etag(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    remote = store.put_file(store.key(BACKUP_ID, path.name), path, sha256=digest, backup_id=BACKUP_ID)
    key = f"servers/alpha/{BACKUP_ID}/{path.name}"
    assert client.data(key) == path.read_bytes()
    assert client.metadata(key)["conand-sha256"] == digest
    assert client.metadata(key)["conand-backup-id"] == BACKUP_ID
    assert remote.sha256 == digest


def test_identical_retry_is_idempotent(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    key = store.key(BACKUP_ID, path.name)
    store.put_file(key, path, sha256=digest, backup_id=BACKUP_ID)
    store.put_file(key, path, sha256=digest, backup_id=BACKUP_ID)
    assert client.data(key) == path.read_bytes()


def test_a_different_object_under_the_same_key_is_rejected(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path, b"first")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    key = store.key(BACKUP_ID, path.name)
    store.put_file(key, path, sha256=digest, backup_id=BACKUP_ID)
    original = path.read_bytes()

    other = archive(tmp_path, b"second", "other.tar.gz")
    other_digest = hashlib.sha256(other.read_bytes()).hexdigest()
    with pytest.raises(RemoteError, match="different content"):
        store.put_file(key, other, sha256=other_digest, backup_id=BACKUP_ID)
    assert client.data(key) == original


def test_provider_without_conditional_writes_falls_back(tmp_path):
    client = FakeS3Client(no_conditional=True)
    store = store_for(client)
    path = archive(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    original = path.read_bytes()
    key = store.key(BACKUP_ID, path.name)
    store.put_file(key, path, sha256=digest, backup_id=BACKUP_ID)
    store.put_file(key, path, sha256=digest, backup_id=BACKUP_ID)  # idempotent fallback
    assert store._conditional is False

    other = archive(tmp_path, b"different", "other.tar.gz")
    with pytest.raises(RemoteError, match="conditional writes are unavailable"):
        store.put_file(key, other, sha256=hashlib.sha256(other.read_bytes()).hexdigest(), backup_id=BACKUP_ID)
    assert client.data(key) == original


def test_large_file_uses_multipart_and_is_assembled(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    payload = bytes(range(256)) * 20
    path = archive(tmp_path, payload, "large.tar.gz")
    digest = hashlib.sha256(payload).hexdigest()
    store.put_file(store.key(BACKUP_ID, path.name), path, sha256=digest, backup_id=BACKUP_ID)
    key = f"servers/alpha/{BACKUP_ID}/large.tar.gz"
    assert client.data(key) == payload
    assert client.calls.count("upload_part") == 5
    assert client.metadata(key)["conand-sha256"] == digest


def test_multipart_failure_aborts_the_upload(tmp_path):
    client = FakeS3Client()
    client.failures = [("upload_part", "SlowDown")]
    store = store_for(client)
    path = archive(tmp_path, bytes(range(256)) * 20, "large.tar.gz")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(RemoteError, match="throttl"):
        store.put_file(store.key(BACKUP_ID, path.name), path, sha256=digest, backup_id=BACKUP_ID)
    assert client.aborted == [f"servers/alpha/{BACKUP_ID}/large.tar.gz"]
    assert client.keys() == []


def test_upload_is_verified_after_the_write(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    real_head = client.head_object
    state = {"calls": 0}

    def lying_head(*, Bucket, Key):
        state["calls"] += 1
        response = real_head(Bucket=Bucket, Key=Key)
        response["ContentLength"] += 1
        return response

    client.head_object = lying_head  # type: ignore[method-assign]
    with pytest.raises(RemoteError, match="does not match"):
        store.put_file(store.key(BACKUP_ID, path.name), path, sha256=digest, backup_id=BACKUP_ID)


# --------------------------------------------------------------------------
# manifests and verification
# --------------------------------------------------------------------------
def test_completion_manifest_is_written_after_the_archive(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    manifest = manifest_for(path)
    store.put_file(store.key(BACKUP_ID, path.name), path, sha256=manifest.archive_sha256, backup_id=BACKUP_ID)
    assert store.read_manifest(BACKUP_ID, required=False) is None
    store.put_manifest(manifest)
    keys = client.keys()
    assert keys[-1] == f"servers/alpha/{BACKUP_ID}/{MANIFEST_NAME}"
    assert store.read_manifest(BACKUP_ID) == manifest


def test_manifest_put_is_idempotent_and_collision_safe(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    manifest = manifest_for(path)
    store.put_manifest(manifest)
    store.put_manifest(manifest)

    other = manifest_for(path)
    object.__setattr__(other, "stored_sha256", "f" * 64)
    with pytest.raises(RemoteError):
        store.put_manifest(other)


def test_verify_manifest_checks_size_and_metadata(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    manifest = manifest_for(path)
    store.put_file(store.key(BACKUP_ID, path.name), path, sha256=manifest.archive_sha256, backup_id=BACKUP_ID)
    result = store.verify_manifest(manifest)
    assert result["size"] == len(path.read_bytes())
    assert result["checksum"] == "metadata"

    client.objects[store.key(BACKUP_ID, path.name)]["data"] += b"x"
    with pytest.raises(RemoteError, match="wrong size"):
        store.verify_manifest(manifest)


def test_deep_verification_downloads_and_hashes(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    path = archive(tmp_path)
    manifest = manifest_for(path)
    store.put_file(store.key(BACKUP_ID, path.name), path, sha256=manifest.archive_sha256, backup_id=BACKUP_ID)
    result = store.verify_manifest(manifest, deep=True, work=tmp_path)
    assert result["checksum"] == "downloaded"
    assert not list(tmp_path.glob("verify-*"))


def test_missing_archive_is_reported_not_ignored(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    manifest = manifest_for(archive(tmp_path))
    with pytest.raises(RemoteError, match="missing"):
        store.verify_manifest(manifest)


# --------------------------------------------------------------------------
# listing and downloads
# --------------------------------------------------------------------------
def test_listing_paginates_and_stays_inside_the_prefix():
    client = FakeS3Client(page_size=1)
    store = store_for(client)
    for index in range(3):
        client.objects[f"servers/alpha/{BACKUP_ID}/part-{index}"] = {"data": b"x", "metadata": {}}
    client.objects["servers/beta/other"] = {"data": b"x", "metadata": {}}
    objects = store.list_prefix("servers/alpha/")
    assert len(objects) == 3
    assert all(obj.key.startswith("servers/alpha/") for obj in objects)


def test_download_is_bounded_by_the_declared_size(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    key = f"servers/alpha/{BACKUP_ID}/a.tar.gz"
    client.objects[key] = {"data": b"0123456789", "metadata": {}}
    target = tmp_path / "download.tar.gz"
    with pytest.raises(RemoteError, match="declared size"):
        store.get_file(key, target, max_bytes=5)
    assert not target.exists()


def test_download_checksum_mismatch_leaves_nothing_behind(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    key = f"servers/alpha/{BACKUP_ID}/a.tar.gz"
    client.objects[key] = {"data": b"payload", "metadata": {}}
    target = tmp_path / "download.tar.gz"
    with pytest.raises(RemoteError, match="checksum mismatch"):
        store.get_file(key, target, max_bytes=100, expected_sha256="0" * 64)
    assert not target.exists()


def test_a_dropped_transfer_is_wrapped_and_leaves_no_partial_file(tmp_path):
    client = FakeS3Client()
    store = store_for(client)
    key = f"servers/alpha/{BACKUP_ID}/a.tar.gz"
    client.objects[key] = {"data": b"0123456789", "metadata": {}}

    class DroppedBody:
        def iter_chunks(self, size=1024):
            yield b"0123"
            raise OSError("connection reset by peer")

        def close(self):
            pass

    def broken(**_kwargs):
        return {"Body": DroppedBody(), "ContentLength": 10}

    client.get_object = broken  # type: ignore[method-assign]
    target = tmp_path / "download.tar.gz"
    with pytest.raises(RemoteError, match="download"):
        store.get_file(key, target, max_bytes=100)
    assert not target.exists()
    assert not [entry for entry in tmp_path.iterdir() if entry.name.endswith(".part")]


def test_bounded_manifest_read():
    client = FakeS3Client()
    store = store_for(client)
    key = f"servers/alpha/{BACKUP_ID}/{MANIFEST_NAME}"
    client.objects[key] = {"data": b"x" * 1024, "metadata": {}}
    with pytest.raises(RemoteError, match="larger than"):
        store.get_bytes(key, max_bytes=100)


# --------------------------------------------------------------------------
# error mapping
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("403", "denied access"),
        ("AccessDenied", "denied access"),
        ("301", "redirected"),
        ("PermanentRedirect", "redirected"),
        ("SlowDown", "throttling"),
        ("NoSuchBucket", "does not exist"),
    ],
)
def test_provider_errors_become_actionable(tmp_path, code, expected):
    client = FakeS3Client()
    store = store_for(client)
    client.failures = [("put_object", code)]
    path = archive(tmp_path)
    with pytest.raises(RemoteError, match=expected):
        store.put_file(store.key(BACKUP_ID, path.name), path, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), backup_id=BACKUP_ID)


def test_unreachable_endpoint_is_reported(tmp_path):
    client = FakeS3Client()
    store = store_for(client)

    def boom(**kwargs):
        raise ConnectionError("connection refused")

    client.put_object = boom  # type: ignore[method-assign]
    path = archive(tmp_path)
    with pytest.raises(RemoteError):
        store.put_file(store.key(BACKUP_ID, path.name), path, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), backup_id=BACKUP_ID)
