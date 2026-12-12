"""Storage reporting and conservative cleanup.

Nothing here is automatic. ``storage status`` is a read-only measurement; every
cleanup defaults to a dry run, refuses to touch a running server, and can only
select artifacts the runtime itself manages:

* staging directories left behind by an interrupted mod sync,
* inactive mod generations beyond the configured keep count,
* abandoned temporary/work directories from interrupted backups or restores.

It never deletes world databases, archives kept by retention, manual mods,
active generations or unknown files. Local retention remains the only owner of
archives; remote retention is a separate, opt-in operation.
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .envcfg import Settings
from .errors import StorageError
from .fsutil import dir_size, free_bytes, human_bytes, lock_is_held
from .log import Logger
from .paths import Paths

STAGING_GRACE_SECONDS = 6 * 3600
WORK_GRACE_SECONDS = 24 * 3600
_GEN_RE = re.compile(r"/gens/([^/]+)/")


@dataclass
class Candidate:
    kind: str
    path: str
    bytes: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def status(settings: Settings, paths: Paths, log: Logger) -> dict[str, Any]:
    archives = _archives(paths)
    archive_bytes = sum(size for _, size in archives)
    staging = _entries(paths.staging_dir)
    generations = _generations(paths)
    active = _active_generations(paths)
    generation_bytes = sum(size for _, size, _ in generations)

    volumes: dict[str, Any] = {}
    for name, path in (("data", paths.root), ("wine", paths.wine), ("backups", paths.backups)):
        free = free_bytes(path) if path.exists() else None
        total = _total_bytes(path)
        volumes[name] = {
            "free_bytes": free,
            "total_bytes": total,
            "free_human": human_bytes(free) if free is not None else None,
        }

    return {
        "schema": 1,
        "volumes": volumes,
        "backups": {
            "archives": len(archives),
            "bytes": archive_bytes,
            "human": human_bytes(archive_bytes),
            "retention": settings.backup_retention,
        },
        "staging": {
            "entries": len(staging),
            "bytes": sum(size for _, size in staging),
        },
        "generations": {
            "count": len(generations),
            "bytes": generation_bytes,
            "human": human_bytes(generation_bytes),
            "active": sorted(active),
            "keep": settings.keep_generations,
        },
        "game_install": {"bytes": dir_size(paths.root) if paths.root.is_dir() else 0},
        "wine_prefix": {"bytes": dir_size(paths.wine) if paths.wine.is_dir() else 0},
        "orphans": _orphans(paths, now=time.time()),
    }


def cleanup(
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    apply: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    moment = time.time() if now is None else now
    lifecycle = paths.locks_dir / "lifecycle.lock"
    if lock_is_held(lifecycle):
        raise StorageError(
            "the server is running",
            hint="stop the container before cleaning staging or generations",
        )
    if lock_is_held(paths.locks_dir / "backup.lock"):
        raise StorageError("a backup or restore is in progress", hint="try again when it has finished")

    candidates = _candidates(settings, paths, moment)
    removed: list[Candidate] = []
    if apply:
        for candidate in candidates:
            target = Path(candidate.path)
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            except OSError as error:
                log.warn("could not remove an artifact", path=str(target), reason=str(error))
                continue
            removed.append(candidate)
            log.info("storage cleanup removed", kind=candidate.kind, path=str(target), bytes=candidate.bytes)
    return {
        "schema": 1,
        "dry_run": not apply,
        "candidates": [candidate.as_dict() for candidate in candidates],
        "removed": [candidate.as_dict() for candidate in removed],
        "candidate_bytes": sum(candidate.bytes for candidate in candidates),
        "removed_bytes": sum(candidate.bytes for candidate in removed),
    }


# --------------------------------------------------------------------------
# measurement helpers
# --------------------------------------------------------------------------
def _archives(paths: Paths) -> list[tuple[Path, int]]:
    from .backup import ARCHIVE_RE

    found: list[tuple[Path, int]] = []
    if not paths.backups.is_dir():
        return found
    for entry in paths.backups.iterdir():
        if entry.is_file() and ARCHIVE_RE.match(entry.name):
            try:
                found.append((entry, entry.stat().st_size))
            except OSError:
                continue
    return found


def _entries(path: Path) -> list[tuple[Path, int]]:
    found: list[tuple[Path, int]] = []
    if not path.is_dir():
        return found
    for entry in path.iterdir():
        try:
            size = entry.stat(follow_symlinks=False).st_size
            if entry.is_dir():
                size = dir_size(entry)
        except OSError:
            continue
        found.append((entry, size))
    return found


def _generations(paths: Paths) -> list[tuple[Path, int, float]]:
    found: list[tuple[Path, int, float]] = []
    if not paths.gens_dir.is_dir():
        return found
    for entry in paths.gens_dir.iterdir():
        if not entry.is_dir():
            continue
        try:
            found.append((entry, dir_size(entry), entry.stat().st_mtime))
        except OSError:
            continue
    return found


def _active_generations(paths: Paths) -> set[str]:
    if not paths.modlist.is_file():
        return set()
    try:
        text = paths.modlist.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return {match.group(1) for match in _GEN_RE.finditer(text)}


def _total_bytes(path: Path) -> int | None:
    try:
        import shutil as _shutil

        return int(_shutil.disk_usage(path).total)
    except OSError:
        return None


def _orphans(paths: Paths, *, now: float) -> dict[str, Any]:
    found: list[dict[str, Any]] = []
    for prefix, kind in ((".work-", "backup-work"), (".tmp-", "backup-temp"), (".restore-", "restore-work")):
        if not paths.backups.is_dir():
            continue
        for entry in paths.backups.iterdir():
            if not entry.name.startswith(prefix):
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if now - mtime < WORK_GRACE_SECONDS:
                continue
            try:
                size = dir_size(entry) if entry.is_dir() else entry.stat().st_size
            except OSError:
                size = 0
            found.append({"kind": kind, "path": str(entry), "bytes": size})
    return {"count": len(found), "items": found}


def _candidates(settings: Settings, paths: Paths, now: float) -> list[Candidate]:
    candidates: list[Candidate] = []
    active = _active_generations(paths)
    from .modlock import protected_generations

    pinned = protected_generations(paths)

    # 1. Staging directories are always transient; keep recent ones.
    for entry, size in _entries(paths.staging_dir):
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if now - mtime >= STAGING_GRACE_SECONDS:
            candidates.append(
                Candidate("mod-staging", str(entry), size, "staging directory older than six hours")
            )

    # 2. Inactive generations beyond the keep count, never the referenced one.
    generations = sorted(_generations(paths), key=lambda item: item[2], reverse=True)
    keep = max(1, settings.keep_generations)
    for entry, size, _mtime in generations[keep:]:
        if entry.name in active or entry.name in pinned:
            continue
        candidates.append(
            Candidate("mod-generation", str(entry), size, f"inactive generation beyond the newest {keep}")
        )

    # 3. Abandoned work directories from interrupted operations.
    for orphan in _orphans(paths, now=now)["items"]:
        candidates.append(Candidate(orphan["kind"], orphan["path"], orphan["bytes"], "abandoned work directory"))

    return candidates
