"""Durable upload queue and the bounded worker that drains it.

A backup is useful offsite only if the upload survives a crash, a network
outage and a container restart. The queue is therefore a small JSON journal on
the persistent data volume, written under ``flock`` with an atomic rename, and
the worker is one ordinary thread that never touches the lifecycle lock.

States::

    pending ──► running ──► uploaded
                    │
                    └──► failed ──(manual sync)──► pending

An operation is identified by the archive's ``backup_id``. Re-enqueueing the
same completed archive is a no-op, and a retry of the same bytes under the same
key is idempotent in the object store (see :mod:`cond.remote`).
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .backup import ArchiveInfo
from .encryption import AgeCipher, recipient_fingerprint
from .envcfg import RemoteSettings
from .errors import ConanError, EncryptionError, RemoteError
from .fsutil import file_lock, free_gb
from .log import Logger
from .paths import Paths
from .remote import MANIFEST_NAME, RemoteManifest, S3Store, sha256_file

SCHEMA = 1
STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_UPLOADED = "uploaded"
STATE_FAILED = "failed"
ACTIVE_STATES = (STATE_PENDING, STATE_RUNNING, STATE_FAILED)

class _PermanentFailure(Exception):
    """A local input problem that retrying cannot fix."""


MAX_ATTEMPTS = 8
RETRY_BASE = 5.0
RETRY_MAX = 900.0
HISTORY_LIMIT = 200
LOCK_TIMEOUT = 30.0


@dataclass
class RemoteOp:
    op_id: str
    backup_id: str
    archive: str
    reason: str
    sha256: str
    size: int
    created_at: float
    state: str = STATE_PENDING
    attempts: int = 0
    next_attempt_at: float = 0.0
    last_error: str = ""
    stored_key: str = ""
    stored_sha256: str = ""
    stored_size: int = 0
    encryption: str | None = None
    completed_at: float | None = None
    # Recorded at enqueue time so the upload can write its manifest without
    # reopening (and re-inflating) the finished archive. Absent on journals
    # written by older versions, which fall back to reading the archive.
    build: str | None = None
    mod_ids: tuple[int, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["mod_ids"] = list(self.mod_ids)
        return data

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RemoteOp:
        return cls(
            op_id=str(payload["op_id"]),
            backup_id=str(payload["backup_id"]),
            archive=str(payload["archive"]),
            reason=str(payload.get("reason") or "manual"),
            sha256=str(payload["sha256"]),
            size=int(payload["size"]),
            created_at=float(payload.get("created_at") or 0.0),
            state=str(payload.get("state") or STATE_PENDING),
            attempts=int(payload.get("attempts") or 0),
            next_attempt_at=float(payload.get("next_attempt_at") or 0.0),
            last_error=str(payload.get("last_error") or "")[:400],
            stored_key=str(payload.get("stored_key") or ""),
            stored_sha256=str(payload.get("stored_sha256") or ""),
            stored_size=int(payload.get("stored_size") or 0),
            encryption=str(payload["encryption"]) if payload.get("encryption") else None,
            completed_at=float(payload["completed_at"]) if payload.get("completed_at") else None,
            build=str(payload["build"]) if payload.get("build") else None,
            mod_ids=tuple(int(item) for item in payload.get("mod_ids") or ()),
        )

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES


class RemoteQueue:
    """A journal of upload operations, safe for one process and many threads."""

    def __init__(
        self,
        path: Path,
        log: Logger,
        *,
        max_backlog: int = 20,
        clock: Callable[[], float] = time.time,
        history_limit: int = HISTORY_LIMIT,
    ) -> None:
        self.path = path
        self.log = log
        self.max_backlog = max(1, max_backlog)
        self.clock = clock
        self.history_limit = history_limit
        self._thread_lock = threading.RLock()

    # ---- persistence ----------------------------------------------------
    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def _locked(self):
        with self._thread_lock, file_lock(self.lock_path, timeout=LOCK_TIMEOUT):
            yield

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schema": SCHEMA, "ops": []}
        except (OSError, ValueError) as error:
            raise RemoteError(f"the remote queue journal is unreadable: {error}") from None
        if not isinstance(data, dict) or int(data.get("schema", 0)) != SCHEMA:
            raise RemoteError("the remote queue journal has an unsupported schema")
        ops = data.get("ops")
        if not isinstance(ops, list):
            raise RemoteError("the remote queue journal is malformed")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            # An ENOSPC here must not strand a temp file on the data volume.
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise

    def load(self, *, quarantine: bool = True) -> list[RemoteOp]:
        """Load and, if needed, quarantine a corrupt journal. Never raises.

        ``quarantine=False`` keeps the call strictly read-only: the journal is
        left exactly as it is and the caller sees an empty queue. View methods
        must use it so a status or list command never writes state.
        """
        with self._thread_lock:
            try:
                data = self._read()
            except RemoteError as error:
                if not quarantine:
                    self.log.error(
                        "remote queue journal is unreadable",
                        reason=error.message,
                        hint="run `conand backups remote sync` (or restart conand) to quarantine it",
                    )
                    return []
                self.log.error(
                    "remote queue journal is corrupt; starting a new one",
                    reason=error.message,
                    hint="pending uploads are lost, but the local archives are untouched",
                )
                corrupt = self.path.with_name(f"{self.path.name}.corrupt-{int(self.clock())}")
                with contextlib.suppress(OSError):
                    os.replace(self.path, corrupt)
                return []
            return [RemoteOp.from_dict(item) for item in data["ops"] if isinstance(item, dict)]

    def ops(self) -> list[RemoteOp]:
        return self.load()

    # ---- mutations ------------------------------------------------------
    def _mutate(self, change: Callable[[list[RemoteOp]], Any]) -> Any:
        with self._locked():
            data = self._read()
            ops = [RemoteOp.from_dict(item) for item in data["ops"] if isinstance(item, dict)]
            result = change(ops)
            data["ops"] = [op.as_dict() for op in self._trim(ops)]
            data["schema"] = SCHEMA
            self._write(data)
            return result

    def _trim(self, ops: list[RemoteOp]) -> list[RemoteOp]:
        completed = [op for op in ops if op.state == STATE_UPLOADED]
        if len(completed) <= self.history_limit:
            return ops
        keep = {op.op_id for op in sorted(completed, key=lambda op: op.completed_at or 0, reverse=True)[: self.history_limit]}
        return [op for op in ops if op.state != STATE_UPLOADED or op.op_id in keep]

    def enqueue(self, info: ArchiveInfo) -> RemoteOp | None:
        """Queue one finalized archive. Returns None when the backlog is full."""
        backup_id = info.backup_id
        if not backup_id:
            self.log.warn("backup has no id; it cannot be uploaded", archive=info.path.name)
            return None

        def change(ops: list[RemoteOp]) -> RemoteOp | None:
            for op in ops:
                same_content = op.sha256 == info.sha256 and op.size == info.size
                if (op.backup_id == backup_id or same_content) and op.state in (
                    STATE_PENDING,
                    STATE_RUNNING,
                    STATE_UPLOADED,
                ):
                    return op
            backlog = [op for op in ops if op.active]
            if len(backlog) >= self.max_backlog:
                return None
            op = RemoteOp(
                op_id=uuid.uuid4().hex,
                backup_id=backup_id,
                archive=str(info.path),
                reason=info.reason,
                sha256=info.sha256,
                size=info.size,
                created_at=self.clock(),
                next_attempt_at=self.clock(),
                build=info.build,
                mod_ids=tuple(info.mod_ids),
            )
            ops.append(op)
            return op

        try:
            op = self._mutate(change)
        except (ConanError, OSError) as error:
            self.log.error("cannot queue the remote upload", reason=str(error))
            return None
        if op is None:
            self.log.error(
                "remote upload backlog is full; the backup stays local",
                backlog=self.max_backlog,
                archive=info.path.name,
                hint="run `conand backups remote sync` or raise BACKUP_REMOTE_MAX_BACKLOG",
            )
            return None
        self.log.info("remote upload queued", backup=backup_id, archive=info.path.name, reason=info.reason)
        return op

    def next_due(self, now: float) -> RemoteOp | None:
        ops = self.load()
        due = [op for op in ops if op.state == STATE_PENDING and op.next_attempt_at <= now]
        if not due:
            return None
        return sorted(due, key=lambda op: (op.created_at, op.op_id))[0]

    def mark_running(self, op_id: str) -> int:
        """Move one operation to running and return its attempt number."""

        def change(ops: list[RemoteOp]) -> int:
            for op in ops:
                if op.op_id == op_id:
                    op.state = STATE_RUNNING
                    op.attempts += 1
                    return op.attempts
            return 0

        return self._mutate(change)

    def mark_uploaded(self, op_id: str, *, key: str, sha256: str, size: int, encryption: str | None) -> None:
        def change(ops: list[RemoteOp]) -> None:
            for op in ops:
                if op.op_id == op_id:
                    op.state = STATE_UPLOADED
                    op.stored_key = key
                    op.stored_sha256 = sha256
                    op.stored_size = size
                    op.encryption = encryption
                    op.completed_at = self.clock()
                    op.last_error = ""

        self._mutate(change)

    def mark_failed(self, op_id: str, message: str, *, retry_in: float | None = None) -> RemoteOp | None:
        def change(ops: list[RemoteOp]) -> RemoteOp | None:
            for op in ops:
                if op.op_id == op_id:
                    op.last_error = message[:400]
                    if retry_in is None:
                        op.state = STATE_FAILED
                    else:
                        op.state = STATE_PENDING
                        op.next_attempt_at = self.clock() + retry_in
                    return op
            return None

        return self._mutate(change)

    def retry_failed(self) -> int:
        """Make every failed operation due again (operator `remote sync`)."""

        def change(ops: list[RemoteOp]) -> int:
            count = 0
            for op in ops:
                if op.state == STATE_FAILED:
                    op.state = STATE_PENDING
                    op.attempts = 0
                    op.next_attempt_at = self.clock()
                    count += 1
            return count

        return self._mutate(change)

    def reconcile(self) -> int:
        """A transfer that was interrupted is pending again, not lost."""
        now = self.clock()

        def change(ops: list[RemoteOp]) -> int:
            count = 0
            for op in ops:
                if op.state == STATE_RUNNING:
                    op.state = STATE_PENDING
                    op.next_attempt_at = now
                    count += 1
            return count

        count = self._mutate(change)
        if count:
            self.log.warn("recovering interrupted remote uploads", operations=count)
        return count

    # ---- reporting ------------------------------------------------------
    def stats(self, now: float | None = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        ops = self.load(quarantine=False)
        pending = [op for op in ops if op.state == STATE_PENDING]
        running = [op for op in ops if op.state == STATE_RUNNING]
        failed = [op for op in ops if op.state == STATE_FAILED]
        uploaded = [op for op in ops if op.state == STATE_UPLOADED]
        oldest = min((op.created_at for op in pending + running), default=None)
        last = max((op.completed_at or 0 for op in uploaded), default=None)
        return {
            "pending": len(pending),
            "running": len(running),
            "failed": len(failed),
            "uploaded": len(uploaded),
            "depth": len(pending) + len(running),
            "oldest_pending_age": round(now - oldest, 1) if oldest is not None else None,
            "last_success_at": last,
            "last_error": failed[-1].last_error if failed else "",
        }

    def protected_paths(self) -> set[Path]:
        return {Path(op.archive) for op in self.load(quarantine=False) if op.active}


def retry_delay(attempts: int, *, rng: Callable[[], float] = random.random) -> float:
    """Exponential backoff with jitter, bounded by RETRY_MAX."""
    base = min(RETRY_MAX, RETRY_BASE * (2 ** max(0, attempts - 1)))
    return round(base * (0.5 + rng()), 2)


class RemoteUploader:
    """One worker thread that drains the queue. Failures never stop the game."""

    def __init__(
        self,
        settings: RemoteSettings,
        paths: Paths,
        log: Logger,
        queue: RemoteQueue,
        store: S3Store,
        cipher: AgeCipher | None = None,
        *,
        poll: float = 5.0,
        clock: Callable[[], float] = time.time,
        rng: Callable[[], float] = random.random,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_event: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        self.queue = queue
        self.store = store
        self.cipher = cipher
        self.poll = poll
        self.clock = clock
        self.rng = rng
        self.on_status = on_status
        self.on_event = on_event or (lambda kind, title, message: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_disk_warning = 0.0
        self._last_status = 0.0

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.queue.reconcile()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="remote-uploader", daemon=True)
        self._thread.start()
        self.log.info(
            "remote uploader started",
            endpoint=self.settings.endpoint_host,
            bucket=self.settings.bucket,
            prefix=self.settings.prefix,
            encryption="age" if self.cipher and self.cipher.enabled else "none",
        )
        self._publish_status()

    def stop(self, drain: float = 20.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(drain)
        if thread.is_alive():
            self.log.warn(
                "remote uploader is still busy at shutdown; the operation stays queued",
                drain_seconds=int(drain),
            )
        else:
            self.log.info("remote uploader stopped")
        self._thread = None
        self._publish_status()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.tick()
            except Exception as error:  # pragma: no cover - the worker must never die
                self.log.error("remote uploader tick failed", reason=repr(error))
                worked = False
            self._publish_status()
            if worked:
                continue
            self._stop.wait(self.poll)

    # ---- one unit of work ----------------------------------------------
    def tick(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        if not self.settings.configured:
            return False
        if self.settings.min_free_gb and free_gb(self.paths.backups) < self.settings.min_free_gb:
            if now - self._last_disk_warning > 900:
                self._last_disk_warning = now
                self.log.error(
                    "remote uploads paused: the backups volume is below BACKUP_REMOTE_MIN_FREE_GB",
                    free_gib=round(free_gb(self.paths.backups), 2),
                    required=self.settings.min_free_gb,
                    hint="free space or move /backups; pending uploads are kept, nothing is deleted",
                )
                self.on_event(
                    "resource",
                    "Remote uploads paused",
                    "The backups volume is below BACKUP_REMOTE_MIN_FREE_GB; uploads stay queued.",
                )
            return False
        op = self.queue.next_due(now)
        if op is None:
            return False
        # One transfer at a time across processes: the daemon and a manual
        # `conand backups remote sync` must never race on the same object.
        try:
            with file_lock(self.paths.locks_dir / "remote.lock", timeout=0.5):
                try:
                    op.attempts = self.queue.mark_running(op.op_id)
                except (ConanError, OSError) as error:
                    self.log.debug("could not claim the upload", reason=str(error))
                    return False
                try:
                    self._upload(op)
                except EncryptionError as error:
                    # Fail closed: the archive is never uploaded in plaintext.
                    self._fail(op, error, retry=True)
                except _PermanentFailure as error:
                    self._fail(op, error, retry=False)
                except TimeoutError as error:
                    # A lock or socket timeout is transient: the operation is
                    # queued again instead of being failed permanently.
                    self._fail(op, error, retry=True)
                except RemoteError as error:
                    self._fail(op, error, retry=True)
                except (OSError, ValueError) as error:
                    self._fail(op, error, retry=False)
                except Exception as error:  # defensive: never leave an operation "running"
                    self._fail(op, error, retry=False)
        except TimeoutError:
            self.log.debug("another process owns the remote transfer lock")
            return False
        return True

    def drain(self, *, limit: int = 100) -> int:
        """Process due work immediately (used by `conand backups remote sync`)."""
        processed = 0
        for _ in range(max(1, limit)):
            if not self.tick():
                break
            processed += 1
        return processed

    def _upload(self, op: RemoteOp) -> None:
        archive = Path(op.archive)
        if not archive.is_file():
            raise _PermanentFailure(
                f"the local archive for {op.backup_id} is gone; it was pruned before upload"
            )
        actual = sha256_file(archive)
        if actual != op.sha256:
            raise _PermanentFailure(f"{archive.name} changed after it was queued")
        if archive.stat().st_size != op.size:
            raise _PermanentFailure(f"{archive.name} changed size after it was queued")

        work = self.paths.remote_work
        upload_path = archive
        stored_sha = op.sha256
        encryption: str | None = None
        cipher_info = None
        created_dir = False
        try:
            if self.cipher is not None and self.cipher.enabled:
                work.mkdir(parents=True, exist_ok=True, mode=0o700)
                created_dir = True
                if work.stat().st_mode & 0o077:
                    os.chmod(work, 0o700)
                upload_path = work / f"{op.backup_id}-{archive.name}.age"
                with contextlib.suppress(FileNotFoundError):
                    upload_path.unlink()
                self.cipher.encrypt(archive, upload_path)
                stored_sha = sha256_file(upload_path)
                encryption = "age-x25519"
                cipher_info = self.cipher.info()
            key = self.store.key(op.backup_id, upload_path.name)
            self.store.put_file(key, upload_path, sha256=stored_sha, backup_id=op.backup_id)
            if op.build is not None or op.mod_ids:
                build, mod_ids = op.build, tuple(op.mod_ids)
            else:
                # Journals written before the facts were recorded: read them
                # from the archive manifest (one decompression pass).
                build, mod_ids = _archive_facts(archive)
            manifest = RemoteManifest(
                backup_id=op.backup_id,
                created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(op.created_at)),
                reason=op.reason,
                archive_name=upload_path.name,
                archive_sha256=op.sha256,
                archive_size=op.size,
                stored_sha256=stored_sha,
                stored_size=upload_path.stat().st_size,
                encryption=(
                    {
                        "scheme": "age-x25519",
                        "recipient": cipher_info.recipient if cipher_info else "",
                        "fingerprint": recipient_fingerprint(cipher_info.recipient) if cipher_info else "",
                    }
                    if encryption
                    else None
                ),
                build=build,
                mod_ids=mod_ids,
            )
            self.store.put_manifest(manifest)
            self.queue.mark_uploaded(
                op.op_id,
                key=key,
                sha256=stored_sha,
                size=manifest.stored_size,
                encryption=encryption,
            )
            self.log.info(
                "remote backup complete",
                backup=op.backup_id,
                key=key,
                bytes=manifest.stored_size,
                encrypted=bool(encryption),
            )
            self.on_event(
                "remote",
                "Offsite backup uploaded",
                f"Backup {op.backup_id} is verified in remote storage.",
            )
        finally:
            if encryption and upload_path != archive:
                with contextlib.suppress(OSError):
                    upload_path.unlink()
            if created_dir:
                with contextlib.suppress(OSError):
                    work.rmdir()

    def _fail(self, op: RemoteOp, error: Exception, *, retry: bool) -> None:
        message = getattr(error, "message", None) or str(error)
        hint = getattr(error, "hint", None) or ""
        retrying = bool(retry and op.attempts < MAX_ATTEMPTS)
        delay = retry_delay(op.attempts, rng=self.rng) if retrying else 0.0
        try:
            if retrying:
                self.queue.mark_failed(op.op_id, message, retry_in=delay)
            else:
                self.queue.mark_failed(op.op_id, message)
        except (ConanError, OSError) as record_error:
            # Recording the failure must never crash the worker; the startup
            # reconcile moves the operation out of "running" eventually.
            self.log.error(
                "could not record the upload failure in the journal",
                backup=op.backup_id,
                reason=str(record_error),
                hint="the operation is reconciled at the next start",
            )
            return
        if retrying:
            self.log.warn(
                "remote upload failed; retrying",
                backup=op.backup_id,
                attempt=op.attempts,
                retry_seconds=delay,
                reason=message,
                hint=hint,
            )
            self.on_event("remote", "Offsite upload failed", f"{message} Retrying automatically.")
            return
        self.log.error(
            "remote upload failed permanently",
            backup=op.backup_id,
            attempts=op.attempts,
            reason=message,
            hint=hint or "run `conand backups remote sync` after fixing the cause",
        )
        self.on_event(
            "remote",
            "Offsite upload failed",
            f"Backup {op.backup_id}: {message} It stays queued until `conand backups remote sync`.",
        )

    def enqueue(self, info: ArchiveInfo) -> RemoteOp | None:
        if not self.settings.queues(info.reason):
            return None
        return self.queue.enqueue(info)

    # ---- reporting ------------------------------------------------------
    def _publish_status(self) -> None:
        if self.on_status is None:
            return
        now = self.clock()
        if now - self._last_status < 2.0:
            return
        self._last_status = now
        stats = self.queue.stats(now)
        stats.update(
            {
                "enabled": self.settings.enabled,
                "bucket": self.settings.bucket,
                "prefix": self.settings.prefix,
                "endpoint": self.settings.endpoint_host,
                "encryption": bool(self.cipher and self.cipher.enabled),
                "retention": self.settings.retention,
            }
        )
        self.on_status(stats)

    def status(self) -> dict[str, Any]:
        stats = self.queue.stats(self.clock())
        stats.update(
            {
                "enabled": self.settings.enabled,
                "configured": self.settings.configured,
                "endpoint": self.settings.endpoint_host,
                "bucket": self.settings.bucket,
                "prefix": self.settings.prefix,
                "encryption": bool(self.cipher and self.cipher.enabled),
                "retention": self.settings.retention,
                "queue_reasons": list(self.settings.queue_reasons),
                "max_backlog": self.settings.max_backlog,
            }
        )
        return stats


def _archive_facts(archive: Path) -> tuple[str | None, tuple[int, ...]]:
    """Read build and mod ids from the archive manifest without extracting it."""
    try:
        import tarfile
        from tarfile import TarError

        with tarfile.open(archive, "r:gz") as tar:
            handle = tar.extractfile(MANIFEST_NAME)
            if handle is None:
                return None, ()
            payload = json.loads(handle.read(64 * 1024).decode("utf-8"))
            build = payload.get("build")
            mods = tuple(int(item) for item in payload.get("mod_ids") or [])
            return (str(build) if build else None), mods
    except (OSError, ValueError, KeyError, TypeError, TarError):
        return None, ()
