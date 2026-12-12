"""S3-compatible object storage for offsite backups.

This module owns three things and nothing else:

* the *remote object contract* (keys, completion manifest, validation),
* one implementation of that contract on top of boto3 (AWS S3, Backblaze B2,
  Cloudflare R2, MinIO, RustFS and anything else that speaks the S3 API),
* the retention rules for objects that belong to this server's prefix.

It never reads a live database, never mutates a local volume, and never makes a
decision about what should be uploaded. :mod:`cond.remotequeue` schedules work;
:mod:`cond.recovery` restores it.

Object layout (one directory per backup, completion manifest written last)::

    <prefix>/<backup_id>/<archive>[.age]
    <prefix>/<backup_id>/manifest.json

Integrity is always our own SHA-256, recorded in object metadata and in the
completion manifest. An S3 ETag is never treated as a checksum.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .envcfg import RemoteSettings
from .errors import RemoteError
from .log import Logger

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = 1
CHUNK = 1024 * 1024
DEFAULT_PART_SIZE = 64 * 1024 * 1024
MAX_LIST_KEYS = 5000
MAX_MANIFEST_BYTES = 64 * 1024
ARCHIVE_SUFFIX = ".tar.gz"
BACKUP_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_CONDITIONAL_UNSUPPORTED = {"NotImplemented", "InvalidRequest", "InvalidArgument", "XNotImplemented", "MethodNotAllowed"}
_NOT_FOUND = {"404", "NoSuchKey", "NotFound"}
_NO_SUCH_BUCKET = {"NoSuchBucket", "NoSuchBucketPolicy"}


def backup_id_for(stamp: str, sha256: str) -> str:
    """Content-derived identity: timestamp plus a prefix of the archive hash."""
    return f"{stamp}-{sha256[:8]}"


def parse_backup_id(value: str) -> str:
    text = (value or "").strip()
    if not BACKUP_ID_RE.match(text):
        raise RemoteError(
            f"invalid backup id {value!r}",
            hint="use the id shown by `conand backups remote list` (YYYYMMDDTHHMMSSZ-xxxxxxxx)",
        )
    return text


def object_key(prefix: str, backup_id: str, name: str) -> str:
    """Build one validated key. Nothing from a remote listing reaches a path."""
    if not prefix or prefix.startswith("/") or prefix.endswith("/") or ".." in prefix.split("/"):
        raise RemoteError("the configured remote prefix is not safe to use")
    if not ARCHIVE_NAME_RE.match(name):
        raise RemoteError(f"refusing to build an object key from {name!r}")
    return f"{prefix}/{parse_backup_id(backup_id)}/{name}"


@dataclass(frozen=True)
class RemoteObject:
    key: str
    size: int
    sha256: str | None = None
    last_modified: str | None = None
    metadata: dict[str, str] | None = None


@dataclass(frozen=True)
class RemoteManifest:
    """Completion marker for one uploaded backup."""

    backup_id: str
    created_at: str
    reason: str
    archive_name: str
    archive_sha256: str
    archive_size: int
    stored_sha256: str
    stored_size: int
    encryption: dict[str, str] | None = None
    build: str | None = None
    mod_ids: tuple[int, ...] = ()
    version: str = __version__
    local_manifest_sha256: str | None = None
    schema: int = MANIFEST_SCHEMA

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "reason": self.reason,
            "archive_name": self.archive_name,
            "archive_sha256": self.archive_sha256,
            "archive_size": self.archive_size,
            "stored_sha256": self.stored_sha256,
            "stored_size": self.stored_size,
            "encryption": self.encryption,
            "build": self.build,
            "mod_ids": list(self.mod_ids),
            "version": self.version,
            "local_manifest_sha256": self.local_manifest_sha256,
        }

    def to_json(self) -> bytes:
        return (json.dumps(self.as_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> RemoteManifest:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise RemoteError(f"remote manifest is not valid JSON: {error}") from None
        if not isinstance(payload, dict):
            raise RemoteError("remote manifest is not an object")
        if int(payload.get("schema", 0)) != MANIFEST_SCHEMA:
            raise RemoteError(
                f"unsupported remote manifest schema {payload.get('schema')!r}",
                hint="this runtime can only read manifests written by the same or an older version",
            )
        backup_id = parse_backup_id(str(payload.get("backup_id") or ""))
        archive_name = str(payload.get("archive_name") or "")
        if not ARCHIVE_NAME_RE.match(archive_name):
            raise RemoteError(f"remote manifest names an unsafe archive {archive_name!r}")
        archive_sha = str(payload.get("archive_sha256") or "")
        stored_sha = str(payload.get("stored_sha256") or "")
        if not SHA256_RE.match(archive_sha) or not SHA256_RE.match(stored_sha):
            raise RemoteError("remote manifest has an invalid checksum")
        try:
            archive_size = int(payload.get("archive_size") or 0)
            stored_size = int(payload.get("stored_size") or 0)
        except (TypeError, ValueError):
            raise RemoteError("remote manifest has a non-numeric size") from None
        if archive_size <= 0 or stored_size <= 0:
            raise RemoteError("remote manifest has an invalid size")
        encryption = payload.get("encryption")
        if encryption is not None and not isinstance(encryption, dict):
            raise RemoteError("remote manifest has an invalid encryption block")
        mod_ids: list[int] = []
        for value in payload.get("mod_ids") or []:
            try:
                mod_ids.append(int(value))
            except (TypeError, ValueError):
                raise RemoteError("remote manifest has a non-numeric mod id") from None
        return cls(
            backup_id=backup_id,
            created_at=str(payload.get("created_at") or ""),
            reason=str(payload.get("reason") or ""),
            archive_name=archive_name,
            archive_sha256=archive_sha,
            archive_size=archive_size,
            stored_sha256=stored_sha,
            stored_size=stored_size,
            encryption=encryption,
            build=str(payload.get("build")) if payload.get("build") else None,
            mod_ids=tuple(mod_ids),
            version=str(payload.get("version") or "unknown"),
            local_manifest_sha256=payload.get("local_manifest_sha256"),
            schema=int(payload.get("schema", MANIFEST_SCHEMA)),
        )

    @property
    def encrypted(self) -> bool:
        return bool(self.encryption)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class S3Store:
    """One bucket + prefix, guarded by an explicitly configured endpoint."""

    def __init__(
        self,
        settings: RemoteSettings,
        log: Logger,
        *,
        client: Any | None = None,
        part_size: int = DEFAULT_PART_SIZE,
        clock=time.time,
    ) -> None:
        self.settings = settings
        self.log = log
        self._client = client
        # S3 requires at least 5 MiB per non-final part; the default (64 MiB)
        # respects that. Smaller values exist for deterministic tests only.
        self._part_size = max(1024, part_size)
        self._clock = clock
        self._conditional: bool | None = None

    # ---- configuration --------------------------------------------------
    def require(self) -> None:
        if not self.settings.configured:
            raise RemoteError(
                "remote backup is not configured",
                hint="set BACKUP_REMOTE_ENABLED, BACKUP_REMOTE_ENDPOINT, BACKUP_REMOTE_BUCKET and BACKUP_REMOTE_PREFIX",
            )

    def _credentials(self) -> dict[str, str]:
        settings = self.settings
        if not settings.access_key_file:
            return {}
        try:
            access = Path(settings.access_key_file).read_text(encoding="utf-8").strip()
            secret = Path(settings.secret_key_file).read_text(encoding="utf-8").strip()
        except OSError:
            raise RemoteError(
                "cannot read the configured credential files",
                hint="check the mount and the file permissions for PUID/PGID",
            ) from None
        if not access or not secret:
            raise RemoteError("a configured credential file is empty")
        credentials = {"aws_access_key_id": access, "aws_secret_access_key": secret}
        if settings.session_token_file:
            try:
                token = Path(settings.session_token_file).read_text(encoding="utf-8").strip()
            except OSError:
                raise RemoteError("cannot read BACKUP_REMOTE_SESSION_TOKEN_FILE") from None
            if token:
                credentials["aws_session_token"] = token
        return credentials

    def client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import boto3
            from botocore.config import Config
        except ImportError:  # pragma: no cover - the image always ships boto3
            raise RemoteError(
                "the S3 client library is not installed",
                hint="this image was built without boto3; rebuild it from the released tag",
            ) from None
        settings = self.settings
        config = Config(
            s3={"addressing_style": "path" if settings.path_style else "virtual"},
            signature_version="s3v4",
            retries={"max_attempts": settings.retries + 1, "mode": "standard"},
            connect_timeout=min(10.0, float(settings.timeout)),
            read_timeout=float(settings.timeout),
            max_pool_connections=4,
            user_agent_extra=f"conanexileslegacy-conand/{__version__}",
        )
        session = boto3.session.Session(region_name=settings.region, **self._credentials())
        verify: Any = settings.ca_bundle or True
        try:
            self._client = session.client(
                "s3",
                endpoint_url=settings.endpoint,
                config=config,
                verify=verify,
            )
        except (ValueError, TypeError) as error:
            raise RemoteError(f"cannot create the S3 client: {error}") from None
        self.log.info(
            "remote storage client ready",
            endpoint=settings.endpoint_host,
            bucket=settings.bucket,
            prefix=settings.prefix,
            path_style=settings.path_style,
        )
        return self._client

    # ---- keys -----------------------------------------------------------
    def key(self, backup_id: str, name: str) -> str:
        return object_key(self.settings.prefix, backup_id, name)

    def backup_prefix(self, backup_id: str) -> str:
        parse_backup_id(backup_id)
        return f"{self.settings.prefix}/{backup_id}/"

    def manifest_key(self, backup_id: str) -> str:
        return self.key(backup_id, MANIFEST_NAME)

    # ---- primitives -----------------------------------------------------
    def head(self, key: str) -> RemoteObject | None:
        client = self.client()
        try:
            response = client.head_object(Bucket=self.settings.bucket, Key=key)
        except Exception as error:
            if _error_code(error) in _NOT_FOUND:
                return None
            raise _remote_error(error, key) from None
        metadata = {str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()}
        return RemoteObject(
            key=key,
            size=int(response.get("ContentLength") or 0),
            sha256=metadata.get("conand-sha256"),
            last_modified=_iso(response.get("LastModified")),
            metadata=metadata,
        )

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        backup_id: str,
        kind: str = "archive",
    ) -> RemoteObject:
        """Upload one finalized file. Idempotent for identical bytes only."""
        self.require()
        size = path.stat().st_size
        metadata = {
            "conand-sha256": sha256,
            "conand-size": str(size),
            "conand-backup-id": backup_id,
            "conand-kind": kind,
            "conand-version": __version__,
        }
        started = time.monotonic()
        if size > self._part_size:
            self._put_multipart(key, path, metadata, sha256=sha256, size=size)
        else:
            self._put_single(key, path, metadata, sha256=sha256, size=size)
        remote = self.head(key)
        if remote is None:
            raise RemoteError(
                f"{key} is missing immediately after upload",
                hint="the provider acknowledged the write but the object is not readable; retry",
            )
        if remote.size != size or (remote.sha256 and remote.sha256 != sha256):
            raise RemoteError(
                f"{key} does not match what was uploaded",
                hint="the provider stored a different object; refusing to treat the upload as complete",
            )
        self.log.info(
            "remote object uploaded",
            key=key,
            bytes=size,
            seconds=round(time.monotonic() - started, 1),
            multipart=size > self._part_size,
        )
        return remote

    def _put_single(
        self, key: str, path: Path, metadata: dict[str, str], *, sha256: str, size: int
    ) -> None:
        def attempt(conditional: bool) -> Any:
            kwargs: dict[str, Any] = {
                "Bucket": self.settings.bucket,
                "Key": key,
                "Metadata": metadata,
                "ContentType": "application/octet-stream",
            }
            if conditional:
                kwargs["IfNoneMatch"] = "*"
            with open(path, "rb") as handle:
                kwargs["Body"] = handle
                return self.client().put_object(**kwargs)

        self._conditional_put(key, attempt, expected_sha256=sha256, expected_size=size)

    def _put_multipart(
        self,
        key: str,
        path: Path,
        metadata: dict[str, str],
        *,
        sha256: str,
        size: int,
    ) -> None:
        client = self.client()
        size = path.stat().st_size
        try:
            created = client.create_multipart_upload(
                Bucket=self.settings.bucket,
                Key=key,
                Metadata=metadata,
                ContentType="application/octet-stream",
            )
        except Exception as error:
            raise _remote_error(error, key) from None
        upload_id = created.get("UploadId")
        if not upload_id:
            raise RemoteError(f"{key}: the provider did not return a multipart upload id")
        parts: list[dict[str, Any]] = []
        try:
            with open(path, "rb") as handle:
                number = 1
                while True:
                    chunk = handle.read(self._part_size)
                    if not chunk:
                        break
                    response = client.upload_part(
                        Bucket=self.settings.bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=number,
                        Body=chunk,
                    )
                    parts.append({"ETag": response["ETag"], "PartNumber": number})
                    number += 1
            if not parts:
                raise RemoteError(f"{key}: refusing to complete an empty multipart upload")

            def complete(conditional: bool) -> Any:
                kwargs: dict[str, Any] = {
                    "Bucket": self.settings.bucket,
                    "Key": key,
                    "UploadId": upload_id,
                    "MultipartUpload": {"Parts": parts},
                }
                if conditional:
                    kwargs["IfNoneMatch"] = "*"
                return client.complete_multipart_upload(**kwargs)

            self._conditional_put(key, complete, expected_sha256=sha256, expected_size=size)
        except Exception as error:
            _abort_quiet(client, self.settings.bucket, key, upload_id)
            if isinstance(error, RemoteError):
                raise
            raise _remote_error(error, key) from None
        self.log.debug("multipart upload complete", key=key, parts=len(parts), bytes=size)

    def _conditional_put(
        self,
        key: str,
        attempt,
        *,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> None:
        """Run a conditional write, with an explicit fallback and loud logging.

        ``PreconditionFailed`` is only a hard failure when the object that won
        the race is *different*. A retry of the same bytes is the normal case
        after an ambiguous network result, so it is reported as success.
        """
        conditional = self._conditional is not False
        if not conditional:
            self._put_unconditional(key, attempt, expected_sha256=expected_sha256, expected_size=expected_size)
            return
        try:
            attempt(True)
            return
        except Exception as error:
            code = _error_code(error)
            if conditional and code == "PreconditionFailed":
                existing = self.head(key)
                if existing is not None:
                    same = (
                        existing.sha256 == expected_sha256
                        if existing.sha256 and expected_sha256
                        else expected_size is not None and existing.size == expected_size
                    )
                    if same:
                        self.log.info("remote object already complete", key=key)
                        return
                    raise RemoteError(
                        f"{key} already exists with different content",
                        hint="refusing to overwrite a different backup under the same key; "
                        "the local archive is unchanged",
                    ) from None
                raise RemoteError(
                    f"{key} already exists",
                    hint="a different object owns this key; the upload was not retried blindly",
                ) from None
            if _conditional_unsupported(error):
                self._conditional = False
                self.log.warn(
                    "the provider does not support conditional writes; falling back to "
                    "head-before-upload plus head-after-upload verification",
                    key=key,
                )
                self._put_unconditional(
                    key, attempt, expected_sha256=expected_sha256, expected_size=expected_size
                )
                return
            raise _remote_error(error, key) from None
        if self._conditional is None:
            self._conditional = True

    def _put_unconditional(
        self,
        key: str,
        attempt,
        *,
        expected_sha256: str | None,
        expected_size: int | None,
    ) -> None:
        """A provider without conditional writes still must not overwrite data."""
        existing = self.head(key)
        if existing is not None:
            same = (
                existing.sha256 == expected_sha256
                if existing.sha256 and expected_sha256
                else expected_size is not None and existing.size == expected_size
            )
            if same:
                self.log.info("remote object already complete", key=key)
                return
            raise RemoteError(
                f"{key} already exists and conditional writes are unavailable",
                hint="refusing to overwrite it; verify the existing object instead",
            )
        attempt(False)

    def get_bytes(self, key: str, *, max_bytes: int = MAX_MANIFEST_BYTES) -> bytes:
        client = self.client()
        try:
            response = client.get_object(Bucket=self.settings.bucket, Key=key)
        except Exception as error:
            if _error_code(error) in _NOT_FOUND:
                raise RemoteError(
                    f"{key} does not exist",
                    hint="list the remote backups before referencing one",
                ) from None
            raise _remote_error(error, key) from None
        body = response["Body"]
        try:
            data = body.read(max_bytes + 1)
        except Exception as error:
            detail = str(error).strip().splitlines()[0][:200] if str(error).strip() else type(error).__name__
            raise RemoteError(f"download of {key} failed: {detail}") from None
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if len(data) > max_bytes:
            raise RemoteError(f"{key} is larger than the {max_bytes}-byte limit")
        return data

    def get_file(self, key: str, destination: Path, *, max_bytes: int, expected_sha256: str | None = None) -> RemoteObject:
        """Download one object, bounded by its declared size."""
        client = self.client()
        try:
            response = client.get_object(Bucket=self.settings.bucket, Key=key)
        except Exception as error:
            if _error_code(error) in _NOT_FOUND:
                raise RemoteError(f"{key} does not exist") from None
            raise _remote_error(error, key) from None
        body = response["Body"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        written = 0
        temporary = destination.with_name(f".{destination.name}.part")
        try:
            with open(temporary, "wb") as handle:
                for chunk in body.iter_chunks(CHUNK):
                    written += len(chunk)
                    if written > max_bytes:
                        raise RemoteError(
                            f"{key} is larger than its declared size ({max_bytes} bytes)",
                            hint="the object does not match its manifest; refusing to use it",
                        )
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except RemoteError:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise
        except Exception as error:
            # A dropped connection must be an operational error and must not
            # leave a partial download on the volume.
            with contextlib.suppress(OSError):
                temporary.unlink()
            detail = str(error).strip().splitlines()[0][:200] if str(error).strip() else type(error).__name__
            raise RemoteError(
                f"download of {key} failed: {detail}",
                hint="the transfer was interrupted; retry the restore or pick another backup",
            ) from None
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256:
            temporary.unlink(missing_ok=True)
            raise RemoteError(
                f"checksum mismatch while downloading {key}",
                hint="the object is corrupt or was replaced; try another backup",
            )
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        return RemoteObject(key=key, size=written, sha256=actual, last_modified=_iso(response.get("LastModified")))

    def list_prefix(self, prefix: str) -> list[RemoteObject]:
        """List one prefix with bounded pagination. No bucket-wide listing."""
        client = self.client()
        found: list[RemoteObject] = []
        token: str | None = None
        pages = 0
        while True:
            pages += 1
            if pages > 100:  # pragma: no cover - defensive
                raise RemoteError("remote listing did not terminate")
            kwargs: dict[str, Any] = {"Bucket": self.settings.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            try:
                response = client.list_objects_v2(**kwargs)
            except Exception as error:
                raise _remote_error(error, prefix) from None
            for entry in response.get("Contents") or []:
                key = str(entry.get("Key") or "")
                if not key.startswith(prefix):
                    continue
                found.append(
                    RemoteObject(
                        key=key,
                        size=int(entry.get("Size") or 0),
                        last_modified=_iso(entry.get("LastModified")),
                    )
                )
                if len(found) > MAX_LIST_KEYS:
                    raise RemoteError(
                        f"the prefix {prefix} holds more than {MAX_LIST_KEYS} objects",
                        hint="check BACKUP_REMOTE_PREFIX; it must be unique to this server",
                    )
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")
            if not token:
                break
        return found

    def delete(self, key: str) -> None:
        try:
            self.client().delete_object(Bucket=self.settings.bucket, Key=key)
        except Exception as error:
            raise _remote_error(error, key) from None

    # ---- high-level helpers --------------------------------------------
    def put_manifest(self, manifest: RemoteManifest, *, replace: bool = False) -> RemoteObject:
        key = self.manifest_key(manifest.backup_id)
        payload = manifest.to_json()
        data = hashlib.sha256(payload).hexdigest()

        def attempt(conditional: bool) -> Any:
            kwargs: dict[str, Any] = {
                "Bucket": self.settings.bucket,
                "Key": key,
                "Body": payload,
                "ContentType": "application/json",
                "Metadata": {
                    "conand-sha256": data,
                    "conand-kind": "manifest",
                    "conand-backup-id": manifest.backup_id,
                },
            }
            if conditional and not replace:
                kwargs["IfNoneMatch"] = "*"
            return self.client().put_object(**kwargs)

        try:
            self._conditional_put(key, attempt, expected_sha256=data, expected_size=len(payload))
        except RemoteError as error:
            existing = self.read_manifest(manifest.backup_id, required=False)
            if existing is not None and existing.stored_sha256 == manifest.stored_sha256:
                self.log.info("remote manifest already complete", backup=manifest.backup_id)
                return RemoteObject(key=key, size=len(payload), sha256=data)
            raise error
        return RemoteObject(key=key, size=len(payload), sha256=data)

    def read_manifest(self, backup_id: str, *, required: bool = True) -> RemoteManifest | None:
        key = self.manifest_key(backup_id)
        try:
            data = self.get_bytes(key)
        except RemoteError as error:
            if required:
                raise
            self.log.debug("remote manifest not present", backup=backup_id, reason=error.message)
            return None
        manifest = RemoteManifest.from_json(data)
        if manifest.backup_id != backup_id:
            raise RemoteError(
                f"remote manifest {key} belongs to {manifest.backup_id}",
                hint="the prefix holds inconsistent data; do not restore it",
            )
        return manifest

    def verify_manifest(self, manifest: RemoteManifest, *, deep: bool = False, work: Path | None = None) -> dict[str, Any]:
        """Check that the declared objects exist and match their metadata."""
        key = self.key(manifest.backup_id, manifest.archive_name)
        remote = self.head(key)
        if remote is None:
            raise RemoteError(
                f"the archive object for {manifest.backup_id} is missing",
                hint="the completion manifest exists but its archive does not; treat this backup as incomplete",
            )
        if remote.size != manifest.stored_size:
            raise RemoteError(
                f"the archive object for {manifest.backup_id} has the wrong size "
                f"({remote.size} != {manifest.stored_size})"
            )
        if remote.sha256 and remote.sha256 != manifest.stored_sha256:
            raise RemoteError(
                f"the archive object for {manifest.backup_id} has the wrong checksum in its metadata"
            )
        result: dict[str, Any] = {
            "backup_id": manifest.backup_id,
            "archive_key": key,
            "size": remote.size,
            "checksum": "metadata" if remote.sha256 else "manifest-only",
            "deep": deep,
        }
        if deep:
            if work is None:
                raise RemoteError("a working directory is required for a deep verification")
            target = work / f"verify-{manifest.backup_id}{ARCHIVE_SUFFIX}{'.age' if manifest.encrypted else ''}"
            self.get_file(key, target, max_bytes=manifest.stored_size, expected_sha256=manifest.stored_sha256)
            result["checksum"] = "downloaded"
            result["downloaded_sha256"] = manifest.stored_sha256
            target.unlink(missing_ok=True)
        return result


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return str(code)
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status:
            return str(status)
    return ""


def _http_status(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if isinstance(status, int):
            return status
    return None


def _conditional_unsupported(error: Exception) -> bool:
    code = _error_code(error)
    if code in _CONDITIONAL_UNSUPPORTED:
        return True
    text = str(error).lower()
    return "if-none-match" in text or "conditional" in text or "not implemented" in text


def _remote_error(error: Exception, key: str) -> RemoteError:
    code = _error_code(error)
    status = _http_status(error)
    name = type(error).__name__
    if code == "403" or code == "AccessDenied":
        return RemoteError(
            f"remote storage denied access to {key}",
            hint="check the bucket policy and that the key has s3:PutObject, s3:GetObject, "
            "s3:ListBucket, s3:DeleteObject (and s3:AbortMultipartUpload) for this prefix",
        )
    if code in _NO_SUCH_BUCKET:
        return RemoteError(
            f"the bucket for {key} does not exist",
            hint="check BACKUP_REMOTE_BUCKET; the runtime never creates buckets",
        )
    if code in _NOT_FOUND:
        return RemoteError(f"{key} was not found in the bucket")
    if code in {"301", "PermanentRedirect"}:
        return RemoteError(
            "the provider redirected the request to another region",
            hint="set BACKUP_REMOTE_REGION to the bucket's region and BACKUP_REMOTE_ENDPOINT to its endpoint",
        )
    if code == "SlowDown" or status == 503:
        return RemoteError(
            "remote storage is throttling requests",
            hint="the upload stays queued and is retried with backoff",
        )
    if "SSL" in name or "Certificate" in name:
        return RemoteError(
            f"TLS verification failed for {key}",
            hint="install the endpoint's CA and set BACKUP_REMOTE_CA_BUNDLE; "
            "plain HTTP is only allowed with BACKUP_REMOTE_ALLOW_HTTP",
        )
    if name in {"EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"}:
        return RemoteError(
            f"cannot reach remote storage ({name})",
            hint="check BACKUP_REMOTE_ENDPOINT, DNS and the network; the operation stays queued",
        )
    detail = str(error).strip().splitlines()[0][:300] if str(error).strip() else name
    return RemoteError(f"remote storage operation failed ({code or name}): {detail}")


def _abort_quiet(client: Any, bucket: str, key: str, upload_id: str) -> None:
    with contextlib.suppress(Exception):
        client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    except AttributeError:
        return str(value)
