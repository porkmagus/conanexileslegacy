"""Versioned mod lockfiles and rollback to a retained generation.

A lockfile is *data*: an ordered list of Workshop ids plus the exact identity of
every ``.pak`` that was active when it was taken. It never contains shell
fragments, host paths or credentials, and it is never executed.

Three different things are deliberately kept apart:

*intent* — the ordered id list (``conand mods export --ids-only``). Steam may
resolve those ids to different bytes later.
*observation* — the lock (``conand mods lock``). It records what was actually
on disk: generation id, pak names, sizes and SHA-256.
*bytes* — a portable bundle with ``--include-mod-paks``. Only retained bytes can
reproduce an exact generation; Steam does not promise historic downloads.

Pinned mode (``MOD_LOCK_FILE``) verifies the staged set against the lock
**before** activation. A mismatch is a hard error that keeps the previous
generation active; it never silently unlocks.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .errors import ModsError
from .fsutil import lock_is_held
from .ini import write_text_atomic
from .log import Logger
from .mods import Generation, ModFile, StagedItem, generation_id_for, sha256_file
from .paths import Paths

LOCK_SCHEMA = 1
LOCK_KIND = "conand-mod-lock"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_GENERATION_RE = re.compile(r"^[0-9a-f]{6,64}$")


@dataclass(frozen=True)
class LockPak:
    mod_id: int
    path: str
    sha256: str
    size: int

    def as_dict(self) -> dict[str, object]:
        return {"id": self.mod_id, "path": self.path, "sha256": self.sha256, "size": self.size}

    @property
    def key(self) -> tuple[int, str]:
        return (self.mod_id, self.path)


@dataclass(frozen=True)
class ModLock:
    generation: str
    ids: tuple[int, ...]
    paks: tuple[LockPak, ...]
    build: str | None = None
    source: str = "manual"
    collection_id: int | None = None
    created_at: str = ""
    runtime_version: str = __version__
    schema: int = LOCK_SCHEMA

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "kind": LOCK_KIND,
            "created_at": self.created_at or _utc_now(),
            "runtime_version": self.runtime_version,
            "game_build": self.build,
            "generation": self.generation,
            "source": {"kind": self.source, "collection_id": self.collection_id},
            "ids": list(self.ids),
            "paks": [pak.as_dict() for pak in self.paks],
        }

    def render(self) -> str:
        return json.dumps(self.as_dict(), indent=2, sort_keys=True) + "\n"

    @property
    def total_bytes(self) -> int:
        return sum(pak.size for pak in self.paks)


@dataclass
class LockComparison:
    matches: bool
    order_matches: bool
    changed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    expected_generation: str = ""
    actual_generation: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "matches": self.matches,
            "order_matches": self.order_matches,
            "changed": list(self.changed),
            "missing": list(self.missing),
            "extra": list(self.extra),
            "expected_generation": self.expected_generation,
            "actual_generation": self.actual_generation,
        }

    @property
    def problems(self) -> list[str]:
        lines: list[str] = []
        if not self.order_matches:
            lines.append("the load order differs from the lockfile")
        for name in self.missing:
            lines.append(f"{name} is in the lockfile but not staged")
        for name in self.changed:
            lines.append(f"{name} has different bytes than the lockfile records")
        for name in self.extra:
            lines.append(f"{name} is staged but not recorded in the lockfile")
        return lines


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def lock_from_generation(
    generation: Generation,
    *,
    build: str | None = None,
    source: str = "manual",
    collection_id: int | None = None,
) -> ModLock:
    paks = tuple(
        LockPak(
            mod_id=item.mod_id,
            path=item.relative_path,
            sha256=item.sha256,
            size=item.size,
        )
        for item in generation.files
    )
    return ModLock(
        generation=generation.generation_id,
        ids=generation.ids or tuple(dict.fromkeys(item.mod_id for item in generation.files)),
        paks=paks,
        build=build,
        source=source,
        collection_id=collection_id,
        created_at=_utc_now(),
    )


def read_lock(path: Path) -> ModLock:
    """Parse and validate a lockfile. Every field is bounded and checked."""
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ModsError(f"lockfile not found: {path}") from None
    except (OSError, ValueError) as error:
        raise ModsError(f"cannot read lockfile {path}: {error}") from None
    if not isinstance(data, dict):
        raise ModsError("lockfile must be a JSON object")
    if int(data.get("schema", 0)) != LOCK_SCHEMA:
        raise ModsError(f"unsupported lockfile schema {data.get('schema')!r}")
    if data.get("kind") != LOCK_KIND:
        raise ModsError(f"{path.name} is not a {LOCK_KIND}")
    generation = str(data.get("generation") or "")
    if generation != "empty" and not _GENERATION_RE.match(generation):
        raise ModsError("lockfile generation id is not a digest")
    ids_raw = data.get("ids")
    if not isinstance(ids_raw, list) or not all(isinstance(item, int) and item > 0 for item in ids_raw):
        raise ModsError("lockfile ids must be a list of positive integers")
    paks_raw = data.get("paks")
    if not isinstance(paks_raw, list):
        raise ModsError("lockfile paks must be a list")
    paks: list[LockPak] = []
    seen: set[tuple[int, str]] = set()
    for entry in paks_raw:
        if not isinstance(entry, dict):
            raise ModsError("lockfile pak entries must be objects")
        try:
            mod_id = int(entry["id"])
            relative = str(entry["path"])
            digest = str(entry["sha256"])
            size = int(entry["size"])
        except (KeyError, TypeError, ValueError):
            raise ModsError("lockfile pak entry is missing id, path, sha256 or size") from None
        if mod_id <= 0 or size < 0:
            raise ModsError("lockfile pak entry has an invalid id or size")
        if relative.startswith(("/", "\\")) or ".." in relative.replace("\\", "/").split("/") or re.match(
            r"^[A-Za-z]:", relative
        ):
            raise ModsError(f"lockfile pak path is not a relative path: {relative!r}")
        if not _SHA_RE.match(digest):
            raise ModsError(f"lockfile pak sha256 is not a digest: {relative}")
        key = (mod_id, relative)
        if key in seen:
            raise ModsError(f"lockfile lists {relative} twice for mod {mod_id}")
        seen.add(key)
        paks.append(LockPak(mod_id=mod_id, path=relative, sha256=digest, size=size))
    source = data.get("source") or {}
    if not isinstance(source, dict):
        raise ModsError("lockfile source must be an object")
    collection_raw = source.get("collection_id")
    collection_id = int(collection_raw) if isinstance(collection_raw, int) and collection_raw > 0 else None
    return ModLock(
        generation=generation,
        ids=tuple(int(item) for item in ids_raw),
        paks=tuple(paks),
        build=str(data["game_build"]) if data.get("game_build") else None,
        source=str(source.get("kind") or "manual"),
        collection_id=collection_id,
        created_at=str(data.get("created_at") or ""),
        runtime_version=str(data.get("runtime_version") or __version__),
    )


def write_lock(path: Path, lock: ModLock) -> Path:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, lock.render(), mode=0o640)
    return path


def compare(lock: ModLock, generation: Generation | None) -> LockComparison:
    """Compare a lock against the generation that is active now."""
    if generation is None:
        return LockComparison(
            matches=False,
            order_matches=False,
            missing=[f"{pak.mod_id}/{pak.path}" for pak in lock.paks],
            expected_generation=lock.generation,
            actual_generation=None,
        )
    actual_ids = generation.ids or tuple(dict.fromkeys(item.mod_id for item in generation.files))
    actual = {(item.mod_id, item.relative_path): item for item in generation.files}
    expected = {pak.key: pak for pak in lock.paks}
    missing = [f"{key[0]}/{key[1]}" for key in expected if key not in actual]
    extra = [f"{key[0]}/{key[1]}" for key in actual if key not in expected]
    changed = [
        f"{key[0]}/{key[1]}"
        for key, pak in expected.items()
        if key in actual and (actual[key].sha256 != pak.sha256 or actual[key].size != pak.size)
    ]
    order_matches = actual_ids == lock.ids
    return LockComparison(
        matches=not missing and not extra and not changed and order_matches,
        order_matches=order_matches,
        changed=changed,
        missing=missing,
        extra=extra,
        expected_generation=lock.generation,
        actual_generation=generation.generation_id,
    )


def verify_staged(lock: ModLock, items: tuple[StagedItem, ...]) -> LockComparison:
    """Compare a lock against freshly staged items, before any activation."""
    ids = tuple(item.mod_id for item in items)
    actual = {
        (item.mod_id, entry.relative_path): entry for item in items for entry in item.files
    }
    expected = {pak.key: pak for pak in lock.paks}
    missing = [f"{key[0]}/{key[1]}" for key in expected if key not in actual]
    extra = [f"{key[0]}/{key[1]}" for key in actual if key not in expected]
    changed = [
        f"{key[0]}/{key[1]}"
        for key, pak in expected.items()
        if key in actual and (actual[key].sha256 != pak.sha256 or actual[key].size != pak.size)
    ]
    order_matches = ids == lock.ids
    generation = generation_id_for(tuple(entry for item in items for entry in item.files)) if items else "empty"
    return LockComparison(
        matches=not missing and not extra and not changed and order_matches,
        order_matches=order_matches,
        changed=changed,
        missing=missing,
        extra=extra,
        expected_generation=lock.generation,
        actual_generation=generation,
    )


def verify_generation(paths: Paths, generation_id: str, *, hash_files: bool = True) -> Generation:
    """Load and verify a retained generation before it is activated again."""
    if not _GENERATION_RE.match(generation_id):
        raise ModsError(f"{generation_id!r} is not a generation id")
    directory = paths.gens_dir / generation_id
    manifest = directory / "manifest.json"
    if not manifest.is_file():
        raise ModsError(
            f"generation {generation_id} is not retained on this volume",
            hint="only a retained generation can be rolled back to; re-apply the mods instead",
        )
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
        ids = tuple(int(item) for item in data.get("ids", []))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ModsError(f"generation {generation_id} has an unreadable manifest: {error}") from None
    if not files:
        raise ModsError(f"generation {generation_id} records no pak files")
    computed = generation_id_for(files)
    if computed != generation_id:
        raise ModsError(
            f"generation {generation_id} does not match its own content hash ({computed})",
            hint="the manifest was modified; do not activate it",
        )
    for item in files:
        path = directory / str(item.mod_id) / item.relative_path
        if path.is_symlink():
            raise ModsError(
                f"generation {generation_id} entry {item.relative_path} is not a regular file",
                hint="a linked entry is not retained pak content; re-apply the mods instead",
            )
        if not path.is_file():
            raise ModsError(f"generation {generation_id} is missing {item.relative_path}")
        if path.stat().st_size != item.size:
            raise ModsError(f"generation {generation_id} has a size mismatch for {item.relative_path}")
        if hash_files and sha256_file(path) != item.sha256:
            raise ModsError(f"generation {generation_id} has a hash mismatch for {item.relative_path}")
    return Generation(
        generation_id=generation_id,
        directory=directory,
        files=files,
        ids=ids or tuple(dict.fromkeys(item.mod_id for item in files)),
    )


def rollback(paths: Paths, log: Logger, generation_id: str, *, before_activate: Any = None) -> Generation:
    """Point ``modlist.txt`` back at a retained, verified generation.

    The game must be stopped: this never hot-swaps files under a running
    process. ``before_activate`` runs after verification and before the switch,
    which is where the CLI writes its pre-change backup.
    """
    if lock_is_held(paths.locks_dir / "lifecycle.lock"):
        raise ModsError(
            "the server is running",
            hint="stop the container before rolling the mod generation back",
        )
    generation = verify_generation(paths, generation_id)
    if before_activate is not None:
        before_activate()
    lines = [
        f"Z:{generation.directory / str(item.mod_id) / item.relative_path}" for item in generation.files
    ]
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(paths.modlist, "".join(f"{line}\n" for line in lines), mode=0o640)
    log.info("mods: generation restored", generation=generation.generation_id, paks=len(generation.files))
    return generation


# --------------------------------------------------------------------------
# discovery of retained locks (cleanup protection)
# --------------------------------------------------------------------------
def stored_locks(paths: Paths) -> list[tuple[Path, ModLock]]:
    found: list[tuple[Path, ModLock]] = []
    directory = paths.modlocks_dir
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.json")):
        try:
            found.append((path, read_lock(path)))
        except ModsError:
            continue
    return found


def protected_generations(paths: Paths) -> set[str]:
    """Generation ids that cleanup must never delete."""
    protected = {lock.generation for _path, lock in stored_locks(paths)}
    protected.discard("")
    return protected


def lock_dir_age(paths: Paths, generation_id: str, *, now: float | None = None) -> float | None:
    """Age in seconds of the newest lock that pins ``generation_id``."""
    moment = time.time() if now is None else now
    ages = [
        moment - path.stat().st_mtime
        for path, lock in stored_locks(paths)
        if lock.generation == generation_id and path.exists()
    ]
    return min(ages) if ages else None


def _sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()
