"""Workshop mod management with atomic generations and change plans.

Why generations: Conan reads ``ConanSandbox/Mods/modlist.txt`` at startup and
loads exactly the ``.pak`` files listed there. Writing that file in place while
files are still being downloaded produces a half-prepared server, and a failed
download must not destroy the previous working mod set.

The manager therefore downloads every requested item into a staging directory,
materialises one immutable generation directory per complete set, and only then
replaces ``modlist.txt`` in a single atomic rename. The previous generation is
kept, so a bad update can be reverted by pointing the modlist back at it.

Selection semantics live in :mod:`cond.envcfg`; this module receives an already
validated :class:`~cond.envcfg.ModSelection`. A collection-backed selection
carries ``source="collection"`` and has its ids resolved by the caller before it
gets here, so this module never performs network metadata calls of its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .envcfg import ModSelection, Settings
from .errors import ModsError, SteamError
from .ini import write_text_atomic
from .log import Logger
from .paths import Paths
from .progress import StartupProgress
from .steam import SteamClient

MANIFEST_SCHEMA = 1
STATE_SCHEMA = 1

ACTION_ADDED = "added"
ACTION_REMOVED = "removed"
ACTION_REORDERED = "reordered"
ACTION_CHANGED = "changed"
ACTION_UNCHANGED = "unchanged"
ACTION_UNAVAILABLE = "unavailable"
ACTION_SKIPPED = "skipped"


@dataclass(frozen=True)
class ModFile:
    mod_id: int
    relative_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class StagedItem:
    """One Workshop item staged on disk, with a content digest of its paks."""

    mod_id: int
    files: tuple[ModFile, ...]

    @property
    def digest(self) -> str:
        digest = hashlib.sha256()
        for item in self.files:
            digest.update(f"{item.relative_path}:{item.sha256}\n".encode())
        return digest.hexdigest()

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(item.relative_path for item in self.files)


@dataclass(frozen=True)
class Generation:
    generation_id: str
    directory: Path
    files: tuple[ModFile, ...]
    ids: tuple[int, ...]

    def modlist_lines(self) -> list[str]:
        return [f"Z:{self.directory / str(item.mod_id) / item.relative_path}" for item in self.files]

    def items(self) -> dict[int, StagedItem]:
        grouped: dict[int, list[ModFile]] = {}
        order: list[int] = []
        for item in self.files:
            if item.mod_id not in grouped:
                grouped[item.mod_id] = []
                order.append(item.mod_id)
            grouped[item.mod_id].append(item)
        return {mod_id: StagedItem(mod_id, tuple(grouped[mod_id])) for mod_id in order}

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": MANIFEST_SCHEMA,
            "generation": self.generation_id,
            "ids": list(self.ids),
            "files": [
                {
                    "id": item.mod_id,
                    "path": item.relative_path,
                    "sha256": item.sha256,
                    "size": item.size,
                }
                for item in self.files
            ],
        }


@dataclass(frozen=True)
class PlannedChange:
    mod_id: int
    action: str
    detail: str = ""
    name: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.mod_id,
            "action": self.action,
            "detail": self.detail,
            "name": self.name,
        }


@dataclass
class ModPlan:
    """Deterministic comparison of the active generation with a staged set."""

    changes: tuple[PlannedChange, ...]
    source: str = "manual"
    collection_id: int | None = None
    verification: str = "content-hash"
    fingerprint_before: str | None = None
    fingerprint_after: str | None = None

    def _ids(self, *actions: str) -> tuple[int, ...]:
        return tuple(change.mod_id for change in self.changes if change.action in actions)

    @property
    def added(self) -> tuple[int, ...]:
        return self._ids(ACTION_ADDED)

    @property
    def removed(self) -> tuple[int, ...]:
        return self._ids(ACTION_REMOVED)

    @property
    def reordered(self) -> tuple[int, ...]:
        return self._ids(ACTION_REORDERED)

    @property
    def changed(self) -> tuple[int, ...]:
        return self._ids(ACTION_CHANGED)

    @property
    def unchanged(self) -> tuple[int, ...]:
        return self._ids(ACTION_UNCHANGED)

    @property
    def unavailable(self) -> tuple[int, ...]:
        return self._ids(ACTION_UNAVAILABLE, ACTION_SKIPPED)

    @property
    def has_changes(self) -> bool:
        return any(change.action != ACTION_UNCHANGED for change in self.changes)

    def as_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "collection_id": self.collection_id,
            "verification": self.verification,
            "fingerprint_before": self.fingerprint_before,
            "fingerprint_after": self.fingerprint_after,
            "has_changes": self.has_changes,
            "added": list(self.added),
            "removed": list(self.removed),
            "reordered": list(self.reordered),
            "changed": list(self.changed),
            "unchanged": list(self.unchanged),
            "unavailable": list(self.unavailable),
            "items": [change.as_dict() for change in self.changes],
        }


@dataclass
class ModSyncResult:
    generation: Generation | None
    plan: ModPlan | None = None
    selection: ModSelection | None = None
    skipped: tuple[int, ...] = ()
    state: str = "preserved"
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedMods:
    """A downloaded and hashed candidate that has not been activated.

    It exists so a check phase can do the expensive work once: the supervisor
    activates it later from the same staged bytes instead of downloading and
    hashing the pack a second time. It is only valid for the exact ordered ids
    it was prepared from and the build it was prepared on.
    """

    staging: Path
    ids: tuple[int, ...]
    fingerprint: str
    items: tuple[StagedItem, ...]
    skipped: tuple[int, ...]
    build: str | None = None
    created_at: float = 0.0

    def matches(self, selection: ModSelection, build: str | None) -> bool:
        return tuple(selection.ids) == self.ids and build == self.build


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Race-safe identity of one file's bytes: device, inode, size and both clocks.

    Size and mtime alone are not identity (they can be restored); ctime moves
    on every metadata change and cannot be set by an unprivileged process, so
    a matching tuple is sound evidence that the bytes are the ones hashed.
    """
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

def _hash_stable(path: Path) -> tuple[str, int]:
    """Hash a regular file, capturing its identity around the read.

    The digest is only returned when the file's identity did not change while
    it was read; a moving file is retried once and then refused, so every
    digest describes stable bytes. Symlinks are never hashed: a link is not
    bytes this runtime produced and must not reach a generation.
    """
    for _attempt in range(2):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ModsError(f"{path.name} is not a regular file")
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        after = path.lstat()
        if not stat.S_ISREG(after.st_mode):
            raise ModsError(f"{path.name} is not a regular file")
        if _file_identity(info) == _file_identity(after):
            return digest.hexdigest(), after.st_size
    raise ModsError(
        f"{path.name} keeps changing while it is hashed",
        hint="the active modlist is untouched; retry the sync",
    )

def _regular_paks(item_dir: Path) -> list[Path]:
    """Deterministically enumerate real ``.pak`` files under ``item_dir``.

    One traversal, one lstat per entry. Symlinked files and symlinked
    directories are never followed, so linked entries cannot smuggle outside
    bytes into a generation.
    """
    found: list[Path] = []
    if not item_dir.is_dir() or item_dir.is_symlink():
        return found
    pending = [item_dir]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.name.lower().endswith(".pak") and entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
    found.sort(key=lambda path: str(path.relative_to(item_dir)))
    return found

def _copy_with_digest(source: Path, tmp: Path) -> str:
    """One read pass over ``source``: write the copy and its digest together."""
    digest = hashlib.sha256()
    with open(source, "rb") as src, open(tmp, "wb") as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
            dst.write(chunk)
    return digest.hexdigest()

def _verified_target(target: Path, entry: ModFile) -> bool:
    """True when an existing target is provably the recorded bytes.

    Metadata is never authorisation: only a content hash matching the digest
    taken from freshly staged bytes may reuse a file in place. Anything else —
    missing, wrong size, a symlink, or a same-size modification — is rewritten.
    """
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != entry.size:
            return False
        digest, _size = _hash_stable(target)
    except FileNotFoundError:
        return False
    except ModsError:
        return False
    return digest == entry.sha256

def _place_verified(source: Path, target: Path, entry: ModFile) -> None:
    """Copy ``source`` over ``target``, proving the copied bytes by digest.

    The digest is computed during the copy, so it covers exactly the bytes that
    land; a mismatch means the staged file changed after it was verified and
    fails the sync with the previous generation untouched. Staging trees are
    mutable, so their files are copied, never hardlinked into a generation.
    """
    tmp = target.with_name(target.name + ".tmp")
    try:
        digest = _copy_with_digest(source, tmp)
        if digest != entry.sha256:
            raise ModsError(
                f"staged bytes for {entry.mod_id}/{entry.relative_path} changed after they were verified",
                hint="the active modlist is untouched; retry the sync",
            )
        os.replace(tmp, target)
    except OSError as error:
        tmp.unlink(missing_ok=True)
        raise ModsError(
            f"cannot write {entry.mod_id}/{entry.relative_path} into the generation: {error.strerror or error}",
            hint="check free disk space on the mods volume; the active modlist is untouched",
        ) from error
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def _write_text_if_changed(path: Path, body: str, *, mode: int) -> bool:
    """Atomically write ``body`` unless the file already holds exactly it."""
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == body:
            return False
    except OSError:
        pass
    write_text_atomic(path, body, mode=mode)
    return True


def _item_digest(files: tuple[ModFile, ...]) -> str:
    return StagedItem(0, files).digest


def build_plan(
    active: Generation | None,
    items: tuple[StagedItem, ...],
    *,
    source: str = "manual",
    collection_id: int | None = None,
    names: dict[int, str] | None = None,
    skipped: tuple[int, ...] = (),
    verification: str = "content-hash",
) -> ModPlan:
    """Compare the active generation with staged items, in load order."""
    names = names or {}
    old_items = active.items() if active is not None else {}
    old_order = list(active.ids) if active is not None else list(old_items)
    # A manifest whose ids list is incomplete still has a deterministic order:
    # first appearance in the file list.
    for mod_id in old_items:
        if mod_id not in old_order:
            old_order.append(mod_id)
    new_order = [item.mod_id for item in items]
    new_items = {item.mod_id: item for item in items}

    common_old = [mod_id for mod_id in old_order if mod_id in new_items]
    common_new = [mod_id for mod_id in new_order if mod_id in old_items]
    moved = {
        mod_id
        for index, mod_id in enumerate(common_new)
        if index >= len(common_old) or common_old[index] != mod_id
    }

    changes: list[PlannedChange] = []
    for item in items:
        name = names.get(item.mod_id, "")
        if item.mod_id not in old_items:
            changes.append(PlannedChange(item.mod_id, ACTION_ADDED, "new Workshop item", name))
        elif old_items[item.mod_id].digest != item.digest:
            changes.append(
                PlannedChange(item.mod_id, ACTION_CHANGED, "pak content hash changed", name)
            )
        elif item.mod_id in moved:
            changes.append(PlannedChange(item.mod_id, ACTION_REORDERED, "load order changed", name))
        else:
            changes.append(PlannedChange(item.mod_id, ACTION_UNCHANGED, "", name))
    for mod_id in old_order:
        if mod_id not in new_items:
            name = names.get(mod_id, "")
            detail = "no longer selected"
            if mod_id in skipped:
                changes.append(PlannedChange(mod_id, ACTION_UNAVAILABLE, detail, name))
            else:
                changes.append(PlannedChange(mod_id, ACTION_REMOVED, detail, name))

    return ModPlan(
        changes=tuple(changes),
        source=source,
        collection_id=collection_id,
        verification=verification,
        fingerprint_before=active.generation_id if active is not None else None,
        fingerprint_after=_generation_id(items),
    )


def _generation_id(items: tuple[StagedItem, ...]) -> str:
    digest = hashlib.sha256()
    for item in items:
        for entry in item.files:
            digest.update(f"{item.mod_id}/{entry.relative_path}:{entry.sha256}\n".encode())
    return digest.hexdigest()[:12]


def generation_id_for(files: tuple[ModFile, ...]) -> str:
    """Identity of a generation from its flattened file list, in load order.

    The lockfile and a portable bundle both carry the file list, so both can
    recompute the id the staging path would have produced without staging.
    """
    digest = hashlib.sha256()
    for entry in files:
        digest.update(f"{entry.mod_id}/{entry.relative_path}:{entry.sha256}\n".encode())
    return digest.hexdigest()[:12]


class ModManager:
    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        steam: SteamClient,
        log: Logger,
        *,
        download_lock: threading.Lock | None = None,
        progress: StartupProgress | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.steam = steam
        self.log = log
        # Shared with the daemon's update path: SteamCMD invocations share state
        # and must never run concurrently, even from the background worker.
        self._download_lock = download_lock
        # Optional live progress. The Steam client reports per-item events
        # through its own reporter; this is only used for phase-level lines.
        self.progress = progress

    def download_only(self, ids: tuple[int, ...], staging: Path) -> None:
        """Run one Workshop download under the shared SteamCMD lock."""
        self._download(ids, staging)

    def _download(self, ids: tuple[int, ...], staging: Path) -> None:
        if self._download_lock is None:
            self.steam.workshop_download(ids, staging)
            return
        with self._download_lock:
            self.steam.workshop_download(ids, staging)

    # ---- public API ------------------------------------------------------
    def sync(self, selection: ModSelection) -> Generation | None:
        """Apply ``selection``. Returns the active generation, or None when preserving."""
        return self.sync_with_plan(selection).generation

    def sync_with_plan(self, selection: ModSelection) -> ModSyncResult:
        if not selection.managed:
            self.log.info("mods: MOD_IDS unset, preserving the existing modlist")
            return ModSyncResult(generation=None, selection=selection)
        if selection.empty:
            self._activate([])
            self.log.info("mods: managed empty list activated (managed mods removed)")
            generation = Generation("empty", self.paths.gens_dir / "empty", (), ())
            self._write_state(result="activated", generation=generation, plan=None)
            return ModSyncResult(generation=generation, selection=selection, state="empty")

        started = time.time()
        staging = self._staging("stage")
        try:
            staged, skipped = self._stage(selection.ids, staging)
            generation, plan = self._finish(selection, staged, skipped, staging)
        except Exception as error:
            self._write_state(result="failed", generation=None, plan=None, error=str(error))
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._write_state(result="activated", generation=generation, plan=plan)
        elapsed = round(time.time() - started, 1)
        self.log.info(
            "mods: generation activated",
            generation=generation.generation_id,
            paks=len(generation.files),
            seconds=elapsed,
            source=selection.source,
        )
        return ModSyncResult(
            generation=generation,
            plan=plan,
            selection=selection,
            skipped=skipped,
            state="activated",
        )

    def plan(self, selection: ModSelection) -> ModPlan:
        """Stage the requested set and return the change plan without activating it."""
        if not selection.managed:
            raise ModsError(
                "no managed mod selection to plan",
                hint="set MOD_IDS or MOD_COLLECTION_ID first",
            )
        staging = self._staging("plan")
        try:
            staged, skipped = self._stage(selection.ids, staging)
            active = self.active_generation()
            return build_plan(
                active,
                staged,
                source=selection.source,
                collection_id=selection.collection_id,
                skipped=skipped,
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def active_generation(self) -> Generation | None:
        """Read back the generation referenced by the live modlist, if any."""
        return read_active_generation(self.paths)

    def fingerprint(self, ids: tuple[int, ...], staging: Path) -> str:
        """Identity of the mod set staged on disk, without materialising it."""
        staged, _skipped = self.scan_staging(ids, staging)
        return _generation_id(staged)

    def prepare(
        self,
        selection: ModSelection,
        staging: Path,
        *,
        build: str | None = None,
    ) -> PreparedMods:
        """Hash an already-downloaded candidate without activating it.

        The caller downloads into ``staging`` (it owns the Steam command); this
        applies exactly the same policy checks an activation would, so a
        prepared candidate is what ``sync`` would have produced.
        """
        if not selection.managed or not selection.ids:
            raise ModsError("no managed mod selection to prepare")
        items, missing = self.scan_staging(selection.ids, staging)
        self._apply_stage_policy(missing, items)
        return PreparedMods(
            staging=staging,
            ids=selection.ids,
            fingerprint=_generation_id(items),
            items=items,
            skipped=missing,
            build=build,
            created_at=time.time(),
        )

    def sync_prepared(self, selection: ModSelection, prepared: PreparedMods) -> ModSyncResult:
        """Activate a candidate that was prepared earlier, without downloading again."""
        if not selection.managed or tuple(selection.ids) != prepared.ids:
            raise ModsError(
                "the prepared mod set no longer matches the configured selection",
                hint="it will be discarded and downloaded again",
            )
        if not prepared.staging.is_dir():
            raise ModsError("the prepared staging directory is gone")
        generation, plan = self._finish(selection, prepared.items, prepared.skipped, prepared.staging)
        self._write_state(result="activated", generation=generation, plan=plan)
        self.log.info(
            "mods: prepared candidate activated",
            generation=generation.generation_id,
            paks=len(generation.files),
            source=selection.source,
        )
        return ModSyncResult(
            generation=generation,
            plan=plan,
            selection=selection,
            skipped=prepared.skipped,
            state="activated",
        )

    def scan_staging(self, ids: tuple[int, ...], staging: Path) -> tuple[tuple[StagedItem, ...], tuple[int, ...]]:
        """Scan staged paks, returning ``(items, missing_ids)`` without raising.

        Each pak is walked once, stat-ed once and hashed once; the digest is
        taken under an identity check so it describes stable bytes. Entries
        that are not regular files (symlinks, devices) are not paks and are
        never staged.
        """
        content_root = staging / "steamapps" / "workshop" / "content" / "440900"
        items: list[StagedItem] = []
        missing: list[int] = []
        for mod_id in ids:
            item_dir = content_root / str(mod_id)
            paks = _regular_paks(item_dir)
            if not paks:
                missing.append(mod_id)
                continue
            files = []
            for pak in paks:
                digest, size = _hash_stable(pak)
                files.append(
                    ModFile(
                        mod_id=mod_id,
                        relative_path=str(pak.relative_to(item_dir)),
                        sha256=digest,
                        size=size,
                    )
                )
            items.append(StagedItem(mod_id=mod_id, files=tuple(files)))
        return tuple(items), tuple(missing)

    # ---- diagnostics -----------------------------------------------------
    def diagnostics(self, *, verify_hashes: bool = False, names: dict[int, str] | None = None) -> dict[str, Any]:
        selection = self.settings.mods
        active = self.active_generation()
        names = names or {}
        entries: list[dict[str, object]] = []
        total_bytes = 0
        ids = list(active.ids) if active is not None and active.ids else list(selection.ids)
        active_items = active.items() if active is not None else {}
        directory = active.directory if active is not None else None
        for order, mod_id in enumerate(ids, start=1):
            item = active_items.get(mod_id)
            files = list(item.files) if item is not None else []
            missing: list[str] = []
            mismatched: list[str] = []
            checked = "not-materialised"
            if item is not None and directory is not None:
                checked = "recorded"
                for entry in files:
                    path = directory / str(mod_id) / entry.relative_path
                    if not path.is_file():
                        missing.append(entry.relative_path)
                        continue
                    if path.stat().st_size != entry.size:
                        mismatched.append(entry.relative_path)
                        continue
                    if verify_hashes and sha256_file(path) != entry.sha256:
                        mismatched.append(entry.relative_path)
                if missing:
                    checked = "missing"
                elif mismatched:
                    checked = "mismatch"
                elif verify_hashes:
                    checked = "verified"
            entries.append(
                {
                    "order": order,
                    "id": mod_id,
                    "name": names.get(mod_id, ""),
                    "files": len(files),
                    "bytes": sum(entry.size for entry in files),
                    "verification": checked,
                    "missing": missing,
                    "mismatched": mismatched,
                    "load_order": order,
                    "known_wrong_app": False,
                    "unavailable": False,
                }
            )
            total_bytes += sum(entry.size for entry in files)
        for mod_id in selection.ids:
            if mod_id not in ids:
                entries.append(
                    {
                        "order": len(entries) + 1,
                        "id": mod_id,
                        "name": names.get(mod_id, ""),
                        "files": 0,
                        "bytes": 0,
                        "verification": "not-materialised",
                        "missing": [],
                        "mismatched": [],
                        "load_order": len(entries) + 1,
                        "known_wrong_app": False,
                        "unavailable": False,
                    }
                )
        return {
            "mode": "managed" if selection.managed else "preserved",
            "source": selection.source,
            "collection_id": selection.collection_id,
            "generation": active.generation_id if active is not None else None,
            "generation_ids": list(active.ids) if active is not None else [],
            "directory": str(active.directory) if active is not None else None,
            "load_order": [entry["id"] for entry in entries],
            "mods": entries,
            "total_bytes": total_bytes,
            "last_check": read_mods_state(self.paths),
        }

    # ---- internals -------------------------------------------------------
    @staticmethod
    def _generation_from_line(line: str) -> str | None:
        """Extract the generation directory from a ``Z:/…`` modlist entry."""
        text = line[2:] if line.upper().startswith("Z:") else line
        marker = "/.conand/mods/gens/"
        if marker not in text:
            return None
        prefix, _, remainder = text.partition(marker)
        generation = remainder.split("/", 1)[0]
        if not generation:
            return None
        return f"{prefix}{marker}{generation}"

    def _staging(self, prefix: str) -> Path:
        path = self.paths.staging_dir / f"{prefix}-{int(time.time())}-{os.getpid()}"
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _stage(self, ids: tuple[int, ...], staging: Path) -> tuple[tuple[StagedItem, ...], tuple[int, ...]]:
        if not ids:
            return (), ()
        self.log.info("mods: downloading", count=len(ids))
        failure: SteamError | None = None
        try:
            self._download(ids, staging)
        except SteamError as error:
            failure = error
        staged, missing = self.scan_staging(ids, staging)
        # Preserve the original precedence: a real Steam failure wins unless the
        # operator opted into running the usable subset.
        if missing and failure is not None and not (self.settings.mod_skip_unavailable and staged):
            raise failure
        self._apply_stage_policy(missing, staged)
        return staged, missing

    def _apply_stage_policy(self, missing: tuple[int, ...], staged: tuple[StagedItem, ...]) -> None:
        """Shared by the download path and a pre-downloaded candidate."""
        if missing:
            if not (self.settings.mod_skip_unavailable and staged):
                raise ModsError(
                    "Workshop items did not produce any .pak files: " + ", ".join(map(str, missing)),
                    hint=(
                        "private or removed items cannot be downloaded anonymously; remove the "
                        "ids, or set MOD_SKIP_UNAVAILABLE=true to run the remaining items"
                    ),
                )
            self.log.warn(
                "mods: skipping unavailable Workshop items",
                items=", ".join(map(str, missing)),
            )
        if not staged and not self.settings.mod_allow_empty:
            raise ModsError(
                "no usable Workshop items were staged",
                hint="refusing to clear the active set; fix the ids or set MOD_ALLOW_EMPTY=true",
            )

    def _finish(
        self,
        selection: ModSelection,
        staged: tuple[StagedItem, ...],
        skipped: tuple[int, ...],
        staging: Path,
    ) -> tuple[Generation, ModPlan]:
        self._verify_pin(staged)
        active = self.active_generation()
        plan = build_plan(
            active,
            staged,
            source=selection.source,
            collection_id=selection.collection_id,
            skipped=skipped,
        )
        generation = self._materialise(staged, staging)
        self._activate(generation.modlist_lines())
        self._prune()
        return generation, plan

    def _verify_pin(self, staged: tuple[StagedItem, ...]) -> None:
        """Refuse to activate bytes that do not match ``MOD_LOCK_FILE``.

        The check runs after staging and before the first file is materialised,
        so a mismatch cannot disturb the generation that is currently active.
        """
        if not self.settings.mod_lock.enabled:
            return
        from .modlock import read_lock, verify_staged

        lock = read_lock(Path(self.settings.mod_lock.path))
        comparison = verify_staged(lock, staged)
        if comparison.matches:
            self.log.info("mods: staged set matches the pinned lockfile", generation=lock.generation)
            return
        problems = "; ".join(comparison.problems[:5]) or "unexplained mismatch"
        raise ModsError(
            f"the staged Workshop items do not match MOD_LOCK_FILE ({problems})",
            hint=(
                "the active generation is untouched; if the upstream change is wanted, "
                "take a new lock with `conand mods lock` and pin that file"
            ),
        )

    def _materialise(self, items: tuple[StagedItem, ...], staging: Path) -> Generation:
        """Copy the staged bytes into the content-addressed generation directory.

        An existing target is reused only after its content hash proves it is
        the recorded bytes; a same-size modification is replaced, never
        accepted. Copies are digest-verified as they are written, and a
        generation that is already complete costs no writes at all.
        """
        files = tuple(entry for item in items for entry in item.files)
        generation_id = _generation_id(items)
        directory = self.paths.gens_dir / generation_id
        directory.mkdir(parents=True, exist_ok=True)
        parents: set[Path] = set()
        for item in items:
            for entry in item.files:
                target = directory / str(entry.mod_id) / entry.relative_path
                if target.parent not in parents:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    parents.add(target.parent)
                if _verified_target(target, entry):
                    continue
                source = (
                    staging
                    / "steamapps"
                    / "workshop"
                    / "content"
                    / "440900"
                    / str(item.mod_id)
                    / entry.relative_path
                )
                if not source.is_file() or source.is_symlink():  # pragma: no cover - materialise runs right after staging
                    raise ModsError(f"staged file for {entry.mod_id} disappeared")
                _place_verified(source, target, entry)

        generation = Generation(
            generation_id=generation_id,
            directory=directory,
            files=files,
            ids=tuple(item.mod_id for item in items),
        )
        _write_text_if_changed(
            directory / "manifest.json",
            json.dumps(generation.as_dict(), indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )
        return generation

    def _activate(self, lines: list[str]) -> None:
        self.paths.mods_dir.mkdir(parents=True, exist_ok=True)
        body = "".join(f"{line}\n" for line in lines)
        _write_text_if_changed(self.paths.modlist, body, mode=0o640)

    def _prune(self) -> None:
        """Delete old generations, keeping the newest ``MOD_KEEP_GENERATIONS``.

        A generation referenced by a retained lockfile is never pruned: it is
        the rollback target, and deleting it would silently break that promise.
        """
        if not self.paths.gens_dir.exists():
            return
        from .modlock import protected_generations

        pinned = protected_generations(self.paths)
        active = self.active_generation()
        entries = sorted(
            (path for path in self.paths.gens_dir.iterdir() if path.is_dir()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        keep = max(1, self.settings.keep_generations)
        retained: list[Path] = []
        if active is not None:
            retained.append(active.directory)
        for path in entries:
            if len(retained) >= keep:
                break
            if path not in retained:
                retained.append(path)
        for path in entries:
            if path in retained or path.name in pinned:
                continue
            self.log.info("mods: pruning generation", generation=path.name)
            shutil.rmtree(path, ignore_errors=True)

    def _write_state(
        self,
        *,
        result: str,
        generation: Generation | None,
        plan: ModPlan | None,
        error: str | None = None,
    ) -> None:
        payload = {
            "schema": STATE_SCHEMA,
            "updated_at": time.time(),
            "source": self.settings.mods.source,
            "collection_id": self.settings.mods.collection_id,
            "result": result,
            "generation": generation.generation_id if generation is not None else None,
            "ids": list(generation.ids) if generation is not None else [],
            "plan": plan.as_dict() if plan is not None else None,
            "error": error,
        }
        try:
            write_text_atomic(
                self.paths.mods_state,
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                mode=0o640,
            )
        except OSError as write_error:  # pragma: no cover - diagnostics are best effort
            self.log.debug("cannot write mods state", error=str(write_error))


def read_active_generation(paths: Paths) -> Generation | None:
    """Read the generation referenced by the live modlist, if any."""
    if not paths.modlist.exists():
        return None
    try:
        lines = [
            line.strip() for line in paths.modlist.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    except OSError:
        return None
    generations = {str(path) for line in lines for path in [ModManager._generation_from_line(line)] if path}
    if len(generations) != 1:
        return None
    directory = Path(generations.pop())
    manifest = directory / "manifest.json"
    if not manifest.exists():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        files = tuple(
            ModFile(
                mod_id=int(item["id"]),
                relative_path=str(item["path"]),
                sha256=str(item["sha256"]),
                size=int(item["size"]),
            )
            for item in data.get("files", [])
        )
        return Generation(
            generation_id=str(data.get("generation", directory.name)),
            directory=directory,
            files=files,
            ids=tuple(int(item) for item in data.get("ids", [])),
        )
    except (OSError, ValueError, KeyError):
        return None


def read_mods_state(paths: Paths) -> dict[str, object] | None:
    if not paths.mods_state.is_file():
        return None
    try:
        data = json.loads(paths.mods_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_mods_failure(
    paths: Paths,
    message: str,
    *,
    source: str,
    collection_id: int | None = None,
) -> None:
    """Persist a failure that happened before :class:`ModManager` could stage."""
    payload = {
        "schema": STATE_SCHEMA,
        "updated_at": time.time(),
        "source": source,
        "collection_id": collection_id,
        "result": "failed",
        "generation": None,
        "ids": [],
        "plan": None,
        "error": message,
    }
    try:
        write_text_atomic(
            paths.mods_state,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )
    except OSError:  # pragma: no cover - diagnostics are best effort
        return
