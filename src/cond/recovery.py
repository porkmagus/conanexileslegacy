"""Recovery planning and remote restore.

A remote restore is a local restore with a download in front of it. The existing
:class:`cond.backup.BackupManager` still performs every mutation: it verifies the
archive, validates tar members, checks SQLite integrity, refuses to run while the
server is up, and writes a pre-restore safety archive first.

What this module adds:

* fetching and validating the completion manifest before downloading anything,
* bounded download and authenticated decryption (when configured),
* the plaintext checksum from the manifest (the ciphertext hash alone proves
  nothing about the world),
* an explicit plan that separates "restored from the archive" from
  "re-downloaded from Steam",
* mod rehydration through the existing generation manager.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backup import BackupManager
from .encryption import AgeCipher
from .envcfg import ModSelection, Settings
from .errors import EncryptionError, RestoreError
from .fsutil import free_bytes, human_bytes
from .log import Logger
from .mods import ModManager
from .paths import Paths
from .remote import S3Store, sha256_file
from .steam import SteamClient

#: Extra room for the extracted tree and the pre-restore safety copy.
SPACE_FACTOR = 3
SPACE_SLACK = 64 * 1024 * 1024


@dataclass
class RecoveryPlan:
    backup_id: str
    manifest: dict[str, Any]
    install_ready: bool
    encrypted: bool
    steps: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    redownloaded: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "manifest": self.manifest,
            "install_ready": self.install_ready,
            "encrypted": self.encrypted,
            "steps": list(self.steps),
            "restored_from_archive": list(self.restored),
            "redownloaded_from_steam": list(self.redownloaded),
            "warnings": list(self.warnings),
        }


def install_ready(paths: Paths) -> bool:
    if not paths.manifest.is_file() or not paths.exe.is_file() or not paths.marker.is_file():
        return False
    try:
        marked = paths.marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return marked == _manifest_build(paths)


def _manifest_build(paths: Paths) -> str | None:
    import re

    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def plan(
    settings: Settings,
    paths: Paths,
    log: Logger,
    store: S3Store,
    backup_id: str,
    *,
    verify_objects: bool = True,
) -> RecoveryPlan:
    """Read the manifest and describe exactly what a restore would do."""
    store.require()
    manifest = store.read_manifest(backup_id)
    assert manifest is not None
    if verify_objects:
        store.verify_manifest(manifest)

    ready = install_ready(paths)
    result = RecoveryPlan(
        backup_id=manifest.backup_id,
        manifest=manifest.as_dict(),
        install_ready=ready,
        encrypted=manifest.encrypted,
    )
    if ready:
        result.restored.append("world databases, INI configuration and modlist from the archive")
        result.redownloaded.append("nothing: the Legacy install on this volume is already verified")
    else:
        result.restored.append("world databases, INI configuration and modlist from the archive")
        result.redownloaded.append("Legacy server depot through the normal Steam install (about 4.5 GB)")
        result.redownloaded.append("Wine prefix is recreated by the runtime on first launch")
    if manifest.mod_ids:
        result.restored.append(f"mod selection metadata for {len(manifest.mod_ids)} Workshop item(s)")
        result.redownloaded.append(
            f"{len(manifest.mod_ids)} Workshop .pak set(s) through the existing generation manager"
        )
        result.warnings.append(
            "Workshop items are re-downloaded from Steam: an item that was updated, removed or made "
            "private since the backup cannot be reproduced exactly"
        )
    result.warnings.append(
        "hand-managed mods and files outside Saved/, modlist.txt and managed generations are not in the archive"
    )
    if manifest.encrypted:
        result.steps.append("require the age identity that matches this backup's recipient")
    result.steps.extend(
        [
            "stop the container if it is running (docker compose stop)",
            f"download {manifest.archive_name} and verify SHA-256 {manifest.archive_sha256[:12]}…",
            "decrypt (if encrypted) and verify the archive manifest and SQLite integrity",
            "write a pre-restore safety archive if a world already exists",
            "install the archive into Saved/ and modlist.txt atomically",
        ]
    )
    if not ready:
        result.steps.append("install the Legacy server depot before the restore (--install)")
    if manifest.mod_ids:
        result.steps.append("rehydrate Workshop mods and activate a new generation")
    result.steps.append("start the container normally; the runtime launches the restored world")
    return result


def restore(
    settings: Settings,
    paths: Paths,
    log: Logger,
    store: S3Store,
    cipher: AgeCipher | None,
    backup_id: str,
    *,
    apply: bool = False,
    install: bool = False,
    skip_mods: bool = False,
    manager: BackupManager | None = None,
    steam: SteamClient | None = None,
) -> dict[str, Any]:
    recovery = plan(settings, paths, log, store, backup_id)
    if not apply:
        payload = recovery.as_dict()
        payload["dry_run"] = True
        payload["will_modify"] = False
        return payload

    manager = manager or BackupManager(settings, paths, log)
    manifest = store.read_manifest(backup_id)
    assert manifest is not None

    if manifest.encrypted:
        if cipher is None or not cipher.enabled:
            raise EncryptionError(
                "this backup is encrypted but encryption is not configured",
                hint="set BACKUP_ENCRYPTION_ENABLED and BACKUP_ENCRYPTION_IDENTITY_FILE",
            )
        if not settings.encryption.identity_file:
            raise EncryptionError(
                "restoring an encrypted backup requires BACKUP_ENCRYPTION_IDENTITY_FILE",
            )
    else:
        cipher = None

    _check_space(paths, manifest.stored_size, manifest.archive_size)

    work = paths.remote_work
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(work, 0o700)
    suffix = ".age" if manifest.encrypted else ""
    download = work / f"{manifest.backup_id}-{manifest.archive_name}{suffix}"
    archive = work / manifest.archive_name
    sidecar = archive.with_suffix(archive.suffix + ".sha256")
    installed = False
    try:
        log.info(
            "remote restore: downloading",
            backup=manifest.backup_id,
            bytes=manifest.stored_size,
            encrypted=manifest.encrypted,
        )
        store.get_file(
            store.key(manifest.backup_id, manifest.archive_name),
            download,
            max_bytes=manifest.stored_size,
            expected_sha256=manifest.stored_sha256,
        )
        if manifest.encrypted:
            assert cipher is not None
            log.info("remote restore: decrypting", backup=manifest.backup_id)
            cipher.decrypt(download, archive)
            actual = sha256_file(archive)
            if actual != manifest.archive_sha256:
                raise EncryptionError(
                    "the decrypted archive does not match the manifest checksum",
                    hint="the ciphertext or the manifest was modified; refusing to restore",
                )
            if archive.stat().st_size != manifest.archive_size:
                raise RestoreError("the decrypted archive has the wrong size")
        else:
            os.replace(download, archive)

        # The local verifier trusts a sidecar; write the manifest's checksum.
        sidecar.write_text(f"{manifest.archive_sha256}  {archive.name}\n", encoding="utf-8")
        os.chmod(sidecar, 0o600)
        verified = manager.verify(archive)

        if not install_ready(paths):
            if not install:
                raise RestoreError(
                    "the Legacy server is not installed on this volume",
                    hint="run `conand install` first, or pass --install to let the restore do it",
                )
            client = steam or SteamClient(settings, paths, log)
            available = client.app_info().available_build
            log.info("remote restore: installing the Legacy depot", build=available)
            client.install_or_update(available)
            client.verify_installation(available)
            _mark_verified(paths, available)
            installed = True

        log.info("remote restore: applying", backup=manifest.backup_id)
        manager.restore(archive)

        mods = _rehydrate_mods(settings, paths, log, manifest.mod_ids, skip_mods=skip_mods, steam=steam)
        safety = _newest_archive(paths, "pre-restore")
        result = recovery.as_dict()
        result.update(
            {
                "dry_run": False,
                "will_modify": True,
                "restored_archive": verified.as_dict(),
                "pre_restore_archive": safety.name if safety is not None else None,
                "installed": installed,
                "mods": mods,
            }
        )
        return result
    finally:
        for path in {download, archive, sidecar}:
            with contextlib.suppress(OSError):
                path.unlink()
        with contextlib.suppress(OSError):
            work.rmdir()


def _check_space(paths: Paths, stored_size: int, archive_size: int) -> None:
    needed = stored_size + archive_size * SPACE_FACTOR + SPACE_SLACK
    available = free_bytes(paths.backups)
    if available < needed:
        raise RestoreError(
            f"not enough free space to download, decrypt and restore: need {human_bytes(needed)}, "
            f"have {human_bytes(available)}",
            hint="free space on /backups or restore a smaller backup",
        )


def _rehydrate_mods(
    settings: Settings,
    paths: Paths,
    log: Logger,
    mod_ids: tuple[int, ...],
    *,
    skip_mods: bool,
    steam: SteamClient | None,
) -> dict[str, Any]:
    if skip_mods:
        return {"skipped": True}
    if not mod_ids:
        return {"skipped": True, "reason": "the archive lists no managed mods"}
    if settings.mods.managed and settings.mods.source == "collection":
        return {
            "skipped": True,
            "reason": "MOD_COLLECTION_ID is configured; the collection is resolved on the next start",
        }
    selection = settings.mods if settings.mods.managed else ModSelection(managed=True, ids=mod_ids)
    if not selection.ids:
        return {"skipped": True, "reason": "the configured selection is empty"}
    client = steam or SteamClient(settings, paths, log)
    generation = ModManager(settings, paths, client, log).sync(selection)
    if generation is None:
        raise RestoreError("the world was restored but the mod set could not be rebuilt")
    log.info(
        "remote restore: mods rehydrated",
        generation=generation.generation_id,
        paks=len(generation.files),
    )
    return {
        "skipped": False,
        "generation": generation.generation_id,
        "paks": len(generation.files),
        "ids": list(generation.ids),
    }


def _mark_verified(paths: Paths, build: str) -> None:
    from .ini import write_text_atomic

    write_text_atomic(paths.marker, build + "\n", mode=0o640)


def _newest_archive(paths: Paths, reason: str) -> Path | None:
    from .backup import ARCHIVE_RE

    if not paths.backups.is_dir():
        return None
    candidates = [
        entry
        for entry in paths.backups.iterdir()
        if entry.is_file() and (match := ARCHIVE_RE.match(entry.name)) and match.group("reason") == reason
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda entry: entry.stat().st_mtime)


__all__ = ["RecoveryPlan", "install_ready", "plan", "restore"]
