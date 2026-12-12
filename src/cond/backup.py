"""World backups, retention and offline restore.

The world lives in SQLite databases under ``ConanSandbox/Saved``. Copying a
live ``game.db`` with ``cp`` can capture a torn write; this module uses
SQLite's own backup API, which takes a consistent snapshot of a database that
another process has open. Every produced file is hashed into a manifest, the
archive gets a sidecar SHA-256, and a restore refuses to run unless the archive
verifies, the server is stopped, and a fresh safety copy has been written.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .envcfg import Settings
from .errors import BackupError, RestoreError
from .fsutil import file_lock, free_bytes, human_bytes, lock_is_held
from .log import Logger
from .mods import sha256_file
from .paths import Paths
from .remote import backup_id_for

SCHEMA = 1
ARCHIVE_RE = re.compile(r"^conanexiles-(?P<stamp>\d{8}T\d{6}Z)-(?P<reason>[a-z][a-z0-9-]*)\.tar\.gz$")
AUTOSAVE_RE = re.compile(r"^game_backup[_-]?\d*\.db$")
MANIFEST_NAME = "manifest.json"


class BackupIOError(BackupError, OSError):
    """An I/O failure while writing a backup.

    It is both a :class:`BackupError` (so the CLI reports it like every other
    operational failure, with a stable exit code) and an :class:`OSError`
    (so callers matching the underlying errno semantics keep working).
    """


@dataclass
class ArchiveInfo:
    path: Path
    reason: str
    created_at: str
    size: int
    sha256: str
    build: str | None
    files: int
    mod_ids: tuple[int, ...] = ()
    backup_id: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "reason": self.reason,
            "created_at": self.created_at,
            "size": self.size,
            "sha256": self.sha256,
            "build": self.build,
            "files": self.files,
            "mod_ids": list(self.mod_ids),
            "backup_id": self.backup_id,
        }


class BackupManager:
    def __init__(self, settings: Settings, paths: Paths, log: Logger) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        # Depth is per thread: two threads must queue on the file lock, while a
        # restore that calls create() for its safety copy must not deadlock.
        self._local = threading.local()
        # Set by the daemon/CLI when remote backups are configured: pending
        # uploads must survive local retention until they are verified.
        self.protect_provider: Callable[[], set[Path]] | None = None

    # ---- discovery -------------------------------------------------------
    def _world_databases(self) -> list[Path]:
        saved = self.paths.saved_dir
        if not saved.is_dir():
            return []
        databases = []
        for path in sorted(saved.iterdir()):
            if not path.is_file() or path.suffix.lower() != ".db":
                continue
            if AUTOSAVE_RE.match(path.name):
                continue
            databases.append(path)
        return databases

    def has_world(self) -> bool:
        return bool(self._world_databases())

    # ---- create ----------------------------------------------------------
    def create(self, reason: str = "scheduled", *, protected: set[Path] | None = None) -> ArchiveInfo | None:
        """Write one archive. Serialised with a lock so CLI and schedule never overlap."""
        if getattr(self._local, "depth", 0):
            return self._create_locked(reason, protected)
        with file_lock(self.paths.locks_dir / "backup.lock", timeout=1800):
            self._local.depth = getattr(self._local, "depth", 0) + 1
            try:
                return self._create_locked(reason, protected)
            finally:
                self._local.depth -= 1

    def _create_locked(self, reason: str, protected: set[Path] | None) -> ArchiveInfo | None:
        try:
            return self._create_final(reason, protected)
        except (BackupError, RestoreError):
            raise
        except OSError as error:
            # ENOSPC, EACCES, EROFS and friends must arrive as an operational
            # error with a hint, never as a raw traceback at the CLI.
            raise BackupIOError(
                f"backup failed: {error.strerror or error}",
                hint="check the free space and permissions of the /backups volume",
            ) from None

    def _create_final(self, reason: str, protected: set[Path] | None) -> ArchiveInfo | None:
        databases = self._world_databases()
        if not databases:
            self.log.info("backup skipped: no world database yet", reason=reason)
            return None

        estimate = sum(path.stat().st_size for path in databases)
        needed = int(estimate * 1.2) + 64 * 1024 * 1024
        available = free_bytes(self.paths.backups)
        if available < needed:
            raise BackupError(
                f"not enough free space for a backup: need {human_bytes(needed)}, have {human_bytes(available)}",
                hint="prune old archives or grow the /backups volume",
            )

        work = self.paths.backups / f".work-{uuid.uuid4().hex}"
        payload = work / "payload"
        payload.mkdir(parents=True, exist_ok=True)
        try:
            entries = self._stage_payload(payload)
            # Re-check now that the staged size is known: the archive grows to
            # at most ~1% beyond the payload even for incompressible data, so
            # refusing here stops an ENOSPC halfway through the gzip stream.
            staged = sum(int(str(entry["size"])) for entry in entries)
            reserve = max(16 * 1024 * 1024, staged // 100)
            if free_bytes(self.paths.backups) < reserve:
                raise BackupError(
                    f"not enough free space to write the backup archive: need {human_bytes(reserve)} free after staging",
                    hint="prune old archives or grow the /backups volume",
                )
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            final = self.paths.backups / f"conanexiles-{stamp}-{reason}.tar.gz"
            counter = 1
            while final.exists():
                final = self.paths.backups / f"conanexiles-{stamp}-{reason}-{counter}.tar.gz"
                counter += 1
            # The identity is derived from the payload entries and the chosen
            # file name, both known before the archive is written. Identical
            # content in the same second normally yields the same id, but a
            # second backup of that second gets a distinct name and therefore a
            # distinct id - two real backups can never share a remote prefix.
            identity = hashlib.sha256(
                (json.dumps(entries, sort_keys=True, separators=(",", ":")) + final.name).encode("utf-8")
            ).hexdigest()
            backup_id = backup_id_for(stamp, identity)
            manifest = {
                "schema": SCHEMA,
                "backup_id": backup_id,
                "created_at": _utc_stamp(),
                "reason": reason,
                "build": _read_build(self.paths),
                "mod_ids": _read_mod_ids(self.paths),
                "files": entries,
            }
            manifest_path = payload / MANIFEST_NAME
            manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary = self.paths.backups / f".tmp-{uuid.uuid4().hex}.tar.gz"
            sidecar = final.with_suffix(final.suffix + ".sha256")
            sidecar_temporary = self.paths.backups / f".tmp-{uuid.uuid4().hex}.sha256"
            try:
                self._write_archive(payload, temporary)
                digest = sha256_file(temporary)
                sidecar_temporary.write_text(f"{digest}  {final.name}\n", encoding="utf-8")
                os.chmod(sidecar_temporary, 0o600)
                # Publication order: the archive first (a crash here leaves a
                # restorable archive without a sidecar), then the sidecar. Any
                # error during publication removes everything again, so a
                # failed backup is never half-finalized.
                try:
                    _replace_or_copy(temporary, final)
                    os.chmod(final, 0o600)
                    os.replace(sidecar_temporary, sidecar)
                except OSError as error:
                    for path in (final, sidecar, sidecar_temporary, temporary):
                        with _suppress_errors():
                            path.unlink()
                    raise BackupError(
                        f"backup finalization failed: {error.strerror or error}",
                        hint="nothing was left half-written; fix the /backups volume and run the backup again",
                    ) from None
            except BaseException:
                # A failed write must not leave a half-written archive behind.
                for path in (temporary, sidecar_temporary):
                    with _suppress_errors():
                        path.unlink()
                raise
            info = ArchiveInfo(
                path=final,
                reason=reason,
                created_at=manifest["created_at"],
                size=final.stat().st_size,
                sha256=digest,
                build=manifest["build"],
                files=len(entries),
                mod_ids=tuple(manifest["mod_ids"]),
                backup_id=backup_id,
            )
            self.log.info(
                "backup created",
                archive=final.name,
                size=human_bytes(info.size),
                files=info.files,
                reason=reason,
            )
            self.prune(protected=protected)
            return info
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _stage_payload(self, payload: Path) -> list[dict[str, object]]:
        entries: list[dict[str, object]] = []
        saved_target = payload / "Saved"
        saved_target.mkdir(parents=True, exist_ok=True)

        for database in self._world_databases():
            destination = saved_target / database.name
            method = _snapshot_sqlite(database, destination)
            entries.append(_entry(destination, payload, note=method))

        config_root = self.paths.saved_dir / "Config"
        if config_root.is_dir():
            for source in sorted(config_root.rglob("*.ini")):
                relative = source.relative_to(self.paths.saved_dir)
                destination = saved_target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                entries.append(_entry(destination, payload))

        if self.paths.modlist.is_file():
            destination = payload / "Mods" / "modlist.txt"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.paths.modlist, destination)
            entries.append(_entry(destination, payload))

        if self.paths.gens_dir.is_dir():
            for generation in sorted(self.paths.gens_dir.iterdir()):
                manifest = generation / MANIFEST_NAME
                if manifest.is_file():
                    destination = payload / ".conand" / "mods" / "gens" / generation.name / MANIFEST_NAME
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(manifest, destination)
                    entries.append(_entry(destination, payload))
        return entries

    def _write_archive(self, payload: Path, target: Path) -> None:
        import gzip

        # Level is configurable because compression is the backup's CPU hotspot.
        # The default stays 9: the format, checksums and restore path are
        # unchanged, and a lower level is an explicit operator tradeoff.
        level = getattr(self.settings, "backup_compression_level", 9)
        raw = open(target, "wb")  # noqa: SIM115 - closed in the finally below
        try:
            with (
                gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, compresslevel=level) as compressed,
                tarfile.open(fileobj=compressed, mode="w") as archive,
            ):
                for path in sorted(payload.rglob("*")):
                    if path.name == MANIFEST_NAME and path.parent == payload:
                        continue
                    archive.add(path, arcname=str(path.relative_to(payload)), recursive=False)
                archive.add(payload / MANIFEST_NAME, arcname=MANIFEST_NAME, recursive=False)
            raw.flush()
            os.fsync(raw.fileno())
        finally:
            raw.close()

    # ---- retention -------------------------------------------------------
    def archives(self) -> list[Path]:
        if not self.paths.backups.is_dir():
            return []
        found = [path for path in self.paths.backups.iterdir() if path.is_file() and ARCHIVE_RE.match(path.name)]
        return sorted(found, key=lambda path: path.name, reverse=True)

    def prune(self, *, protected: set[Path] | None = None) -> None:
        keep = max(1, self.settings.backup_retention)
        keep_paths = {path.resolve() for path in (protected or set())}
        if self.protect_provider is not None:
            try:
                keep_paths |= {path.resolve() for path in self.protect_provider()}
            except OSError:  # pragma: no cover - a broken provider must not stop a backup
                self.log.warn("cannot read the pending-upload set; pruning with local rules only")
        archives = self.archives()
        for path in archives[keep:]:
            if path.resolve() in keep_paths:
                continue
            self.log.info("backup pruned", archive=path.name)
            with _suppress_errors():
                path.unlink()
            sidecar = path.with_suffix(path.suffix + ".sha256")
            with _suppress_errors():
                sidecar.unlink()
        # Remove abandoned work directories and temp files from interrupted runs.
        cutoff = time.time() - 86400
        for entry in self.paths.backups.iterdir() if self.paths.backups.is_dir() else []:
            if entry.name.startswith((".work-", ".restore-", ".tmp-")) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    with _suppress_errors():
                        entry.unlink()

    # ---- verification ----------------------------------------------------
    def verify(self, archive: Path) -> ArchiveInfo:
        archive = archive.expanduser()
        if not archive.is_file():
            raise BackupError(f"archive not found: {archive}")
        sidecar = archive.with_suffix(archive.suffix + ".sha256")
        if not sidecar.is_file():
            raise BackupError(
                f"missing checksum sidecar for {archive.name}",
                hint="the archive cannot be trusted without its .sha256 file",
            )
        try:
            expected = sidecar.read_text(encoding="utf-8").split()[0].strip()
        except OSError as error:
            raise BackupError(
                f"cannot read {sidecar.name}: {error.strerror}",
                hint="the archive was written by another user; run conand as the service user "
                "(docker compose exec --user conan …) or let conand drop privileges itself",
            ) from None
        try:
            actual = sha256_file(archive)
        except OSError as error:
            raise BackupError(f"cannot read {archive.name}: {error.strerror}") from None
        if expected != actual:
            raise BackupError(
                f"checksum mismatch for {archive.name}",
                hint="the archive is corrupt or was modified",
            )
        with tarfile.open(archive, "r:gz") as tar:
            manifest = _read_manifest(tar)
            for entry in manifest.get("files", []):
                name = str(entry["path"])
                try:
                    member = tar.getmember(name)
                except KeyError:
                    raise BackupError(f"{name} is missing inside the archive") from None
                if member.size != int(entry["size"]):
                    raise BackupError(f"{name} size mismatch inside archive")
        match = ARCHIVE_RE.match(archive.name)
        backup_id = str(manifest.get("backup_id") or "")
        if not backup_id:
            stamp = match.group("stamp") if match else "unknown"
            backup_id = backup_id_for(stamp, actual) if match else ""
        return ArchiveInfo(
            path=archive,
            reason=match.group("reason") if match else "unknown",
            created_at=str(manifest.get("created_at", "unknown")),
            size=archive.stat().st_size,
            sha256=actual,
            build=manifest.get("build"),
            files=len(manifest.get("files", [])),
            mod_ids=tuple(int(item) for item in manifest.get("mod_ids", [])),
            backup_id=backup_id,
        )

    # ---- restore ---------------------------------------------------------
    def restore(self, archive: Path, *, allow_unverified: bool = False, safety_copy: bool = True) -> ArchiveInfo:
        """Restore ``archive``.

        ``safety_copy=False`` is only for rolling back a failed import that has
        already written its own pre-import archive: snapshotting a half-written
        world would either fail or record a corrupt state as the new "previous"
        world.
        """
        with file_lock(self.paths.locks_dir / "backup.lock", timeout=1800):
            self._local.depth = getattr(self._local, "depth", 0) + 1
            try:
                return self._restore_locked(archive, allow_unverified, safety_copy=safety_copy)
            finally:
                self._local.depth -= 1

    def _restore_locked(self, archive: Path, allow_unverified: bool, *, safety_copy: bool = True) -> ArchiveInfo:
        info = self._verify_for_restore(archive, allow_unverified)
        lifecycle = self.paths.locks_dir / "lifecycle.lock"
        if lock_is_held(lifecycle):
            raise RestoreError(
                "the server is running",
                hint="stop the container (docker compose stop) before restoring",
            )
        needed = info.size * 3
        if free_bytes(self.paths.backups) < needed:
            raise RestoreError("not enough free space to extract and verify the archive")

        extraction = self.paths.backups / f".restore-{uuid.uuid4().hex}"
        extraction.mkdir(parents=True, exist_ok=True)
        try:
            self._extract_archive(info.path, extraction)
            if not (extraction / MANIFEST_NAME).is_file():
                raise RestoreError("archive has no manifest")
            self._integrity_check_tree(extraction)

            if self.has_world() and safety_copy:
                self.log.info("restore: writing pre-restore safety copy")
                safety = self.create(reason="pre-restore", protected={info.path})
                if safety is None:
                    raise RestoreError("could not create a pre-restore safety copy; aborting")
            self._apply(extraction)
            self.log.info("restore complete", archive=info.path.name)
            return info
        finally:
            shutil.rmtree(extraction, ignore_errors=True)

    def _verify_for_restore(self, archive: Path, allow_unverified: bool) -> ArchiveInfo:
        try:
            return self.verify(archive)
        except BackupError as error:
            if not allow_unverified:
                raise
            self.log.warn("restore continuing without a valid checksum", reason=error.message)
            with tarfile.open(archive, "r:gz") as tar:
                manifest = _read_manifest(tar)
            return ArchiveInfo(
                path=archive,
                reason="unverified",
                created_at=str(manifest.get("created_at", "unknown")),
                size=archive.stat().st_size,
                sha256="unverified",
                build=manifest.get("build"),
                files=len(manifest.get("files", [])),
                backup_id=str(manifest.get("backup_id") or ""),
            )

    def _integrity_check_tree(self, root: Path) -> None:
        for database in sorted((root / "Saved").glob("*.db")):
            _sqlite_quick_check(database, RestoreError)

    def _extract_archive(self, archive: Path, extraction: Path) -> None:
        """Validate and extract the archive in one streaming pass.

        The old flow indexed the whole tar, re-inflated it to read the
        manifest and then decompressed it again for the members. Reading the
        members in order does the same work once (measured ~2.6x faster on a
        537 MB archive). Each member is still validated before it is written,
        nothing is installed into the world until the whole pass has
        succeeded, and the extracted bytes are bounded by the free space on
        the volume.
        """
        written = 0
        with tarfile.open(archive, "r|gz") as tar:
            for member in tar:
                _check_member(member)
                target = extraction / member.name
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:  # pragma: no cover - defensive
                    raise RestoreError(f"archive member is unreadable: {member.name}")
                if free_bytes(extraction) < 64 * 1024 * 1024:
                    raise RestoreError(
                        "not enough free space while extracting the archive",
                        hint="free space on /backups; the world was not touched",
                    )
                with open(target, "wb") as handle:
                    while True:
                        chunk = source.read(1 << 20)
                        if not chunk:
                            break
                        handle.write(chunk)
                        written += len(chunk)
                os.chmod(target, 0o640)
        self.log.debug("archive extracted in one streaming pass", bytes=written)

    def _apply(self, extraction: Path) -> None:
        saved_source = extraction / "Saved"
        jobs: list[tuple[Path, Path]] = []
        if saved_source.is_dir():
            for source in sorted(saved_source.rglob("*")):
                if not source.is_file():
                    continue
                relative = source.relative_to(saved_source)
                jobs.append((source, self.paths.saved_dir / relative))
        modlist_source = extraction / "Mods" / "modlist.txt"
        if modlist_source.is_file():
            jobs.append((modlist_source, self.paths.modlist))
        self._install_files(jobs)
        for database in self._world_databases():
            _sqlite_quick_check(database, RestoreError)

    def _install_files(self, jobs: list[tuple[Path, Path]]) -> None:
        """Stage every file first, then swap the staged copies in.

        The copy is the step that can hit ENOSPC; staging all files before
        the first swap means such a failure leaves the world exactly as it
        was instead of a mix of old and new files. Each swap is a
        same-directory rename and therefore atomic per file.
        """
        staged: list[tuple[Path, Path]] = []
        try:
            for source, destination in jobs:
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary = destination.with_name(f".restore-{destination.name}")
                with _suppress_errors():
                    temporary.unlink()
                shutil.copyfile(source, temporary)
                os.chmod(temporary, 0o640)
                with open(temporary, "rb") as handle:
                    os.fsync(handle.fileno())
                staged.append((temporary, destination))
            for temporary, destination in staged:
                if destination.suffix.lower() == ".db":
                    for suffix in ("-wal", "-shm"):
                        stale = destination.with_name(destination.name + suffix)
                        with _suppress_errors():
                            stale.unlink()
                _replace_or_copy(temporary, destination)
        except OSError as error:
            raise RestoreError(
                f"restore failed: {error.strerror or error}",
                hint="the world files that were not yet swapped in are unchanged",
            ) from None
        finally:
            for temporary, _destination in staged:
                with _suppress_errors():
                    temporary.unlink()

    def _install_file(self, source: Path, destination: Path) -> None:
        self._install_files([(source, destination)])


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _replace_or_copy(source: Path, target: Path) -> None:
    """Move ``source`` onto ``target`` with a rename, tolerating a real EXDEV.

    Both paths normally live in the same directory, where the rename is
    atomic. When the kernel reports a cross-device link (for example when a
    work directory was redirected onto another filesystem), the bytes are
    copied into the target directory first and the copy is renamed instead.
    """
    try:
        os.replace(source, target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    temporary = target.with_name(f".{target.name}.xcopy")
    with _suppress_errors():
        temporary.unlink()
    shutil.copyfile(source, temporary)
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, target)
    with _suppress_errors():
        source.unlink()

def _snapshot_sqlite(source: Path, destination: Path) -> str:
    """Copy a database with SQLite's backup API. Returns the method used."""
    attempts = (
        ("sqlite-backup-ro", True),
        ("sqlite-backup", False),
    )
    for method, read_only in attempts:
        try:
            uri = f"file:{source}?mode=ro" if read_only else str(source)
            connection = sqlite3.connect(uri, uri=read_only, timeout=30)
        except sqlite3.Error:
            continue
        try:
            target = sqlite3.connect(str(destination))
            try:
                connection.backup(target, pages=1024, sleep=0.05)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
            _sqlite_quick_check(destination, BackupError)
            return method
        except sqlite3.Error:
            with _suppress_errors():
                destination.unlink()
            continue
        finally:
            connection.close()

    # Non-SQLite file, or a database that could not be opened: a plain copy is
    # only safe when no write-ahead log is present.
    wal = source.with_name(source.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise BackupError(
            f"cannot take a consistent snapshot of {source.name}: it is live and locked",
            hint="stop the server for this backup, or check the volume's permissions",
        )
    shutil.copyfile(source, destination)
    return "file-copy"


def snapshot_sqlite(source: Path, destination: Path) -> str:
    """Copy one database consistently. Public entry point for bundles."""
    return _snapshot_sqlite(source, destination)


def _sqlite_quick_check(path: Path, error_type: type[Exception]) -> None:
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    except sqlite3.Error as error:
        raise error_type(f"cannot open {path.name}: {error}") from None
    try:
        row = connection.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as error:
        raise error_type(f"integrity check failed for {path.name}: {error}") from None
    finally:
        connection.close()
    if not row or row[0] != "ok":
        raise error_type(f"integrity check failed for {path.name}: {row[0] if row else 'no result'}")


def _entry(path: Path, root: Path, note: str | None = None) -> dict[str, object]:
    entry: dict[str, object] = {
        "path": str(path.relative_to(root)),
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
    }
    if note:
        entry["method"] = note
    return entry


def _read_manifest(tar: tarfile.TarFile) -> dict:
    try:
        member = tar.getmember(MANIFEST_NAME)
    except KeyError:
        raise BackupError("archive is not a conand backup (no manifest.json)") from None
    handle = tar.extractfile(member)
    if handle is None:  # pragma: no cover - defensive
        raise BackupError("manifest is unreadable")
    try:
        data = json.loads(handle.read().decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise BackupError(f"manifest is not valid JSON: {error}") from None
    if int(data.get("schema", 0)) != SCHEMA:
        raise BackupError(f"unsupported backup schema {data.get('schema')!r}")
    return data


def _validate_members(tar: tarfile.TarFile) -> None:
    for member in tar.getmembers():
        _check_member(member)

def _check_member(member: tarfile.TarInfo) -> None:
    name = member.name
    if name.startswith("/") or name.startswith("\\"):
        raise RestoreError(f"archive member has an absolute path: {name}")
    parts = PurePosixPath(name).parts
    if ".." in parts:
        raise RestoreError(f"archive member escapes the target directory: {name}")
    if not (member.isfile() or member.isdir()):
        raise RestoreError(f"archive member is not a regular file or directory: {name}")


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_build(paths: Paths) -> str | None:
    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def _read_mod_ids(paths: Paths) -> list[int]:
    if not paths.modlist.is_file():
        return []
    ids: list[int] = []
    try:
        for line in paths.modlist.read_text(encoding="utf-8").splitlines():
            match = re.search(r"/gens/[^/]+/(\d+)/", line)
            if match:
                number = int(match.group(1))
                if number not in ids:
                    ids.append(number)
    except OSError:
        return []
    return ids


class _suppress_errors:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)
