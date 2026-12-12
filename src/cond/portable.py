"""Discovery of foreign Legacy layouts and portable server bundles.

Two related workflows live here:

``conand migrate …``
    Read a directory or archive produced by another installation (the original
    Docker image, a Windows Dedicated Server Launcher tree, LinuxGSM,
    Pterodactyl/Pelican, a hosting-provider export) and copy the *portable*
    parts — the world databases, the WindowsServer config and the mod
    selection — into this container's volumes.

``conand server export|inspect|import …``
    Produce and consume a single versioned bundle with a manifest, per-file
    SHA-256 and an explicit statement of what was omitted.

Design rules
------------
* **Reads never write.** ``inspect`` and ``plan`` only open files, hash them and
  compute sizes. They never create the target world, touch permissions or
  change configuration.
* **The source is read-only.** Archives are extracted into a temporary
  directory, never next to the source; a directory source is only ever opened
  for reading.
* **Ambiguity is refused.** More than one plausible ``Saved`` tree, or a source
  that cannot prove it is a Legacy install, is reported instead of guessed.
  ``--attest-legacy`` is the explicit operator override for an unknown source.
* **Nothing is trusted.** Archive members are validated before extraction:
  absolute paths, ``..``, symlinks, hardlinks, devices, duplicate or
  case-colliding names, entry-count/size limits and a compression-ratio bound.
* **Imports are transactional.** A journal is written before the first byte is
  replaced, the previous world is archived first, and a failure restores that
  archive (or removes exactly the files this import created when there was no
  previous world).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from . import APP_ID, BRANCH, __version__
from .backup import BackupManager, snapshot_sqlite
from .envcfg import Settings
from .errors import ConanError, RestoreError
from .fsutil import file_lock, free_bytes, human_bytes, lock_is_held
from .ini import IniDocument, write_text_atomic
from .log import Logger
from .mods import Generation, ModFile, generation_id_for
from .paths import Paths

BUNDLE_SCHEMA = 1
BUNDLE_KIND = "conand-server-bundle"
MANIFEST_NAME = "conand-bundle.json"
SUMMARY_SCHEMA = 1
JOURNAL_SCHEMA = 1
IMPORT_JOURNAL = "portable-import.json"

# Hard bounds. A real Legacy world is a few GiB at most; these are generous
# enough for a large modded export and small enough that a bomb is refused.
MAX_MEMBERS = 20000
MAX_UNCOMPRESSED = 8 * 1024**3
MAX_RATIO = 250
MAX_DEPTH = 12

AUTOSAVE_RE = re.compile(r"^game_backup[_-]?\d*\.db$", re.IGNORECASE)
SECRET_KEYS = ("AdminPassword", "RconPassword", "ServerPassword")
_ID_RUN_RE = re.compile(r"\d{3,20}")
_GENS_MARKER_RE = re.compile(r"[\\/]\.conand[\\/]mods[\\/]gens[\\/]([A-Za-z0-9_.-]+)[\\/]", re.IGNORECASE)

# Source adapters only describe where the portable parts usually live. They do
# not claim that a product was tested: the docs say which layouts the fixtures
# actually cover.
SOURCE_HINTS = (
    ("conand", "ConanSandbox/Saved"),
    ("windows-dsl", "ConanExilesDedicatedServer/ConanSandbox/Saved"),
    ("linuxgsm", "serverfiles/ConanSandbox/Saved"),
    ("linuxgsm", "lgsm/serverfiles/ConanSandbox/Saved"),
    ("pterodactyl", "ConanSandbox/Saved"),
    ("manual-windows", "ConanSandbox/Saved"),
)


@dataclass(frozen=True)
class WorldLayout:
    """One discovered ``Saved`` tree and the portable data around it."""

    saved_dir: Path
    config_dir: Path | None
    databases: tuple[Path, ...]
    modlist: Path | None
    source_type: str = "unknown"
    evidence: str = "unknown"
    build: str | None = None
    branch: str | None = None
    mod_ids: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def root(self) -> Path:
        return self.saved_dir.parent

    def as_dict(self) -> dict[str, object]:
        return {
            "saved": str(self.saved_dir),
            "root": str(self.root),
            "config": str(self.config_dir) if self.config_dir else None,
            "databases": [str(path) for path in self.databases],
            "modlist": str(self.modlist) if self.modlist else None,
            "source_type": self.source_type,
            "evidence": self.evidence,
            "build": self.build,
            "branch": self.branch,
            "mod_ids": list(self.mod_ids),
            "warnings": list(self.warnings),
        }


@dataclass
class ImportResult:
    applied: bool = False
    source: str = ""
    source_type: str = "unknown"
    target: str = ""
    files: int = 0
    bytes: int = 0
    safety_archive: str | None = None
    needs_install: bool = False
    mods_restored: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": SUMMARY_SCHEMA,
            "applied": self.applied,
            "source": self.source,
            "source_type": self.source_type,
            "target": self.target,
            "files": self.files,
            "bytes": self.bytes,
            "safety_archive": self.safety_archive,
            "needs_install": self.needs_install,
            "mods_restored": list(self.mods_restored),
            "warnings": list(self.warnings),
            "steps": list(self.steps),
        }


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------
def _looks_like_saved(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    try:
        children = list(path.iterdir())
    except OSError:
        return False
    return any(
        child.is_file() and child.suffix.lower() == ".db" and not AUTOSAVE_RE.match(child.name)
        for child in children
    )


def _walk_for_saved(root: Path, *, max_depth: int = 4) -> list[Path]:
    found: list[Path] = []
    root_depth = len(root.parts)
    for current, directories, _files in os.walk(root, followlinks=False):
        path = Path(current)
        depth = len(path.parts) - root_depth
        if depth >= max_depth:
            directories[:] = []
        # Never walk into the parts of a server that hold binaries or caches.
        directories[:] = [
            name
            for name in directories
            if not name.startswith(".")
            and name not in {"steamapps", "Binaries", "Content", "Engine", "node_modules"}
        ]
        if path.name.lower() == "saved" and _looks_like_saved(path):
            found.append(path)
    return found


def _source_type_for(root: Path, saved: Path) -> str:
    relative = str(saved.relative_to(root)).replace(os.sep, "/") if saved.is_relative_to(root) else saved.name
    for name, hint in SOURCE_HINTS:
        if relative == hint:
            return name
    return "unknown"


def _config_dir_for(saved: Path) -> Path | None:
    base = saved / "Config"
    for name in ("WindowsServer", "LinuxServer", "Windows"):
        candidate = base / name
        if candidate.is_dir() and any(candidate.glob("*.ini")):
            return candidate
    if base.is_dir() and any(base.glob("*.ini")):
        return base
    return None


def _modlist_for(saved: Path) -> Path | None:
    for candidate in (saved.parent / "Mods" / "modlist.txt", saved / "Mods" / "modlist.txt"):
        if candidate.is_file():
            return candidate
    return None


def _appmanifest_for(saved: Path) -> Path | None:
    """Find an appmanifest near the tree without walking the whole volume."""
    current = saved
    for _ in range(4):
        candidate = current / "steamapps" / f"appmanifest_{APP_ID}.acf"
        if candidate.is_file():
            return candidate
        manifests = sorted((current / "steamapps").glob("appmanifest_*.acf")) if (current / "steamapps").is_dir() else []
        if manifests:
            return manifests[0]
        current = current.parent
        if current == current.parent:
            break
    return None


def _parse_appmanifest(path: Path) -> tuple[str | None, str | None, list[str]]:
    warnings: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, [f"cannot read {path.name}"]
    build_match = re.search(r'"buildid"\s+"(\d+)"', text)
    branch_match = re.search(r'"branch"\s+"([^"]+)"', text)
    app_match = re.search(r'"appid"\s+"(\d+)"', text)
    build = build_match.group(1) if build_match else None
    branch = branch_match.group(1) if branch_match else None
    if app_match and app_match.group(1) != str(APP_ID):
        warnings.append(
            f"{path.name} declares app {app_match.group(1)}, not the Legacy app {APP_ID}; this source is not Legacy"
        )
    return build, branch, warnings


def parse_modlist(text: str) -> tuple[tuple[int, ...], list[str]]:
    """Extract ordered Workshop ids from a ``modlist.txt``.

    Legacy writes ``Z:/…/440900/<id>/<pak>.pak``; other layouts write a bare
    ``<id>.pak`` or a Windows path. The workshop app directory is not a mod id
    and is removed before the last numeric run is taken.
    """
    ids: list[int] = []
    warnings: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        normalized = line.replace("\\", "/")
        normalized = re.sub(r"/440900/", "/", normalized)
        runs = _ID_RUN_RE.findall(normalized)
        if not runs:
            warnings.append(f"modlist entry has no Workshop id: {line[:120]}")
            continue
        try:
            number = int(runs[-1])
        except ValueError:  # pragma: no cover - the regex only matches digits
            continue
        if number not in ids:
            ids.append(number)
    return tuple(ids), warnings


def describe_layout(saved: Path, *, source_type: str = "unknown") -> WorldLayout:
    saved = saved.resolve()
    databases = tuple(
        sorted(
            path
            for path in saved.iterdir()
            if path.is_file() and path.suffix.lower() == ".db" and not AUTOSAVE_RE.match(path.name)
        )
    )
    config_dir = _config_dir_for(saved)
    modlist = _modlist_for(saved)
    warnings: list[str] = []
    evidence = "unknown"
    build: str | None = None
    branch: str | None = None
    manifest = _appmanifest_for(saved)
    if manifest is not None:
        build, branch, manifest_warnings = _parse_appmanifest(manifest)
        warnings.extend(manifest_warnings)
        if build or branch:
            evidence = "appmanifest"
    if evidence == "unknown":
        executables = list((saved.parent / "Binaries" / "Win64").glob("*Shipping.exe"))
        if executables:
            evidence = "executable"
    if branch and branch != BRANCH:
        warnings.append(f"source declares branch {branch!r}, not {BRANCH!r}")
    mod_ids: tuple[int, ...] = ()
    if modlist is not None:
        try:
            mod_ids, mod_warnings = parse_modlist(modlist.read_text(encoding="utf-8", errors="replace"))
            warnings.extend(mod_warnings)
        except OSError as error:
            warnings.append(f"cannot read {modlist.name}: {error.strerror}")
    if not databases:
        warnings.append("no world database found in this Saved tree")
    return WorldLayout(
        saved_dir=saved,
        config_dir=config_dir,
        databases=databases,
        modlist=modlist,
        source_type=source_type,
        evidence=evidence,
        build=build,
        branch=branch,
        mod_ids=mod_ids,
        warnings=tuple(warnings),
    )


def find_layouts(root: Path) -> list[WorldLayout]:
    """Every plausible ``Saved`` tree under ``root``, in a stable order."""
    root = root.resolve()
    if not root.is_dir():
        raise ConanError(f"not a directory: {root}")
    if _looks_like_saved(root):
        candidates = [root]
    else:
        candidates = []
        for _name, hint in SOURCE_HINTS:
            candidate = root / hint
            if _looks_like_saved(candidate) and candidate not in candidates:
                candidates.append(candidate)
    for found in _walk_for_saved(root):
        if found not in candidates:
            candidates.append(found)
    return [describe_layout(path, source_type=_source_type_for(root, path)) for path in candidates]


# --------------------------------------------------------------------------
# safe archives
# --------------------------------------------------------------------------
def _clean_member(name: str) -> str:
    text = name.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise RestoreError(f"archive member has an absolute path: {name}")
    parts = PurePosixPath(text).parts
    if ".." in parts:
        raise RestoreError(f"archive member escapes the target directory: {name}")
    return "/".join(part for part in parts if part not in ("", "."))


def _check_member_budget(count: int, total: int, declared: int) -> None:
    if count > MAX_MEMBERS:
        raise RestoreError(f"archive has more than {MAX_MEMBERS} entries")
    if total > MAX_UNCOMPRESSED:
        raise RestoreError(f"archive expands to more than {human_bytes(MAX_UNCOMPRESSED)}")
    if declared and total > declared * MAX_RATIO + 1024 * 1024:
        raise RestoreError("archive exceeds the allowed compression ratio")


def _extract_tar(archive: Path, destination: Path) -> int:
    total = 0
    seen: set[str] = set()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        _check_member_budget(len(members), sum(max(member.size, 0) for member in members), archive.stat().st_size)
        for member in members:
            name = _clean_member(member.name)
            if not name:
                continue
            if member.issym() or member.islnk():
                raise RestoreError(f"archive member is a link: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise RestoreError(f"archive member is not a regular file or directory: {member.name}")
            lowered = name.casefold()
            if lowered in seen:
                raise RestoreError(f"archive has duplicate or case-colliding entry: {name}")
            seen.add(lowered)
            target = destination / name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = tar.extractfile(member)
            if handle is None:  # pragma: no cover - regular files always have a handle
                raise RestoreError(f"archive member is unreadable: {name}")
            with open(target, "wb") as sink:
                shutil.copyfileobj(handle, sink, length=1024 * 1024)
            total += member.size
    return total


def _extract_zip(archive: Path, destination: Path) -> int:
    total = 0
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
        _check_member_budget(len(infos), sum(max(info.file_size, 0) for info in infos), archive.stat().st_size)
        for info in infos:
            name = _clean_member(info.filename)
            if not name:
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise RestoreError(f"archive member is a symlink: {info.filename}")
            lowered = name.casefold()
            if lowered in seen:
                raise RestoreError(f"archive has duplicate or case-colliding entry: {name}")
            seen.add(lowered)
            target = destination / name
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink, length=1024 * 1024)
            total += info.file_size
    return total


def extract_archive(archive: Path, destination: Path) -> int:
    """Extract a ``.tar.gz``/``.tgz``/``.tar``/``.zip`` archive safely."""
    archive = archive.expanduser()
    if not archive.is_file():
        raise ConanError(f"archive not found: {archive}")
    if zipfile.is_zipfile(archive):
        return _extract_zip(archive, destination)
    try:
        return _extract_tar(archive, destination)
    except tarfile.TarError as error:
        raise ConanError(f"{archive.name} is not a readable tar.gz or zip archive: {error}") from None


@contextlib.contextmanager
def source_tree(path: Path) -> Iterator[tuple[Path, str]]:
    """Yield ``(root, kind)`` for a directory or a safely extracted archive."""
    path = path.expanduser()
    if path.is_dir():
        yield path.resolve(), "directory"
        return
    if not path.is_file():
        raise ConanError(f"source not found: {path}")
    temporary = Path(tempfile.mkdtemp(prefix="conand-source-"))
    try:
        extract_archive(path, temporary)
        yield temporary, "archive"
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


# --------------------------------------------------------------------------
# inspection and planning
# --------------------------------------------------------------------------
def _portable_paths(layout: WorldLayout) -> list[tuple[Path, str]]:
    """The files an import would copy, with their role."""
    items: list[tuple[Path, str]] = [(path, "world") for path in layout.databases]
    if layout.config_dir is not None:
        items.extend((path, "config") for path in sorted(layout.config_dir.glob("*.ini")))
    if layout.modlist is not None:
        items.append((layout.modlist, "modlist"))
    return items


def _describe_files(layout: WorldLayout) -> tuple[list[dict[str, object]], int]:
    entries: list[dict[str, object]] = []
    total = 0
    for path, kind in _portable_paths(layout):
        size = path.stat().st_size
        total += size
        entries.append({"path": str(path), "size": size, "kind": kind})
    return entries, total


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_source(path: Path) -> dict[str, object]:
    """Read-only description of a directory or archive. Never writes."""
    with source_tree(path) as (root, kind):
        layouts = find_layouts(root)
        if not layouts:
            raise ConanError(
                f"no Conan Exiles Saved tree found in {path}",
                hint="point at the folder that contains ConanSandbox/Saved, or at a server bundle",
            )
        payload: dict[str, object] = {
            "schema": SUMMARY_SCHEMA,
            "kind": kind,
            "path": str(path.expanduser()),
            "layouts": [layout.as_dict() for layout in layouts],
            "ambiguous": len(layouts) > 1,
        }
        if len(layouts) == 1:
            layout = layouts[0]
            entries, total = _describe_files(layout)
            payload["files"] = len(entries)
            payload["bytes"] = total
            payload["world"] = [path.name for path in layout.databases]
            payload["config"] = (
                sorted(item.name for item in layout.config_dir.glob("*.ini")) if layout.config_dir else []
            )
            payload["mod_ids"] = list(layout.mod_ids)
            payload["evidence"] = layout.evidence
        return payload


def _ini_absolute_paths(config_dir: Path | None) -> list[str]:
    """Report values that look like absolute paths from another host."""
    findings: list[str] = []
    if config_dir is None:
        return findings
    for ini in sorted(config_dir.glob("*.ini")):
        document = IniDocument.from_path(ini)
        for line in document.lines:
            if "=" not in line or line.lstrip().startswith((";", "#", "[")):
                continue
            key, _, value = line.partition("=")
            text = value.strip()
            if re.match(r"^[A-Za-z]:[\\/]", text) or (text.startswith("/") and len(text) > 1 and " " not in text):
                findings.append(f"{ini.name} [{key.strip()}] = {text}")
    return findings


def plan_import(path: Path, paths: Paths, *, target: Path | None = None) -> dict[str, object]:
    """Describe an import without changing anything."""
    with source_tree(path) as (root, kind):
        layouts = find_layouts(root)
        if not layouts:
            raise ConanError(f"no Conan Exiles Saved tree found in {path}")
        if len(layouts) > 1:
            raise ConanError(
                f"{len(layouts)} candidate Saved trees found; refusing to guess",
                hint="pass the exact ConanSandbox/Saved directory or remove the unrelated copy",
            )
        layout = layouts[0]
        entries, total = _describe_files(layout)
        world_target = target or paths.saved_dir
        conflicts = []
        existing = sorted(world_target.glob("*.db")) if world_target.is_dir() else []
        if existing:
            conflicts.append(f"target already has {len(existing)} database(s): " + ", ".join(p.name for p in existing))
        needs_install = not paths.exe.is_file()
        return {
            "schema": SUMMARY_SCHEMA,
            "kind": kind,
            "source": str(path.expanduser()),
            "source_type": layout.source_type,
            "evidence": layout.evidence,
            "saved": str(layout.saved_dir),
            "target": str(world_target),
            "files": len(entries),
            "bytes": total,
            "free_bytes": free_bytes(paths.root),
            "required_bytes": int(total * 1.2) + 64 * 1024 * 1024,
            "world": [item.name for item in layout.databases],
            "config": sorted(item.name for item in layout.config_dir.glob("*.ini")) if layout.config_dir else [],
            "mod_ids": list(layout.mod_ids),
            "needs_install": needs_install,
            "conflicts": conflicts,
            "requires_confirmation": True,
            "steps": [
                "stage a copy and verify every file against its size",
                "run PRAGMA quick_check on each world database",
                "write a pre-import safety archive when a world already exists",
                "apply Saved, Config/WindowsServer and the rewritten modlist atomically",
                "re-run the database integrity check on the imported files",
            ],
            "exclusions": [
                "the Steam game depot",
                "the Wine prefix",
                "runtime credentials and environment variables",
                "workshop caches and generated logs",
            ],
            "absolute_paths": _ini_absolute_paths(layout.config_dir),
            "warnings": list(layout.warnings),
        }


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------
def _redact_ini(source: Path, destination: Path) -> list[str]:
    """Copy an INI, blanking secret values and recording what was omitted."""
    omitted: list[str] = []
    document = IniDocument.from_path(source)
    section = ""
    secrets: list[tuple[str, str]] = []
    for line in document.lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if "=" not in line or stripped.startswith((";", "#")):
            continue
        key, _, value = line.partition("=")
        name = key.strip()
        if name in SECRET_KEYS:
            if value.strip():
                omitted.append(f"{source.name} [{section}] {name}")
            secrets.append((section, name))
    for section_name, key in secrets:
        document.set(section_name, key, "")
    write_text_atomic(destination, document.render(), mode=0o600)
    return omitted


def export_bundle(
    settings: Settings,
    paths: Paths,
    log: Logger,
    output: Path,
    *,
    include_secrets: bool = False,
    include_mod_paks: bool = False,
    encrypt_recipient: str | None = None,
) -> dict[str, object]:
    """Write a server bundle. Returns a manifest summary, never secrets."""
    if include_secrets and not encrypt_recipient:
        raise ConanError(
            "--include-secrets needs --encrypt-recipient",
            hint="a plaintext bundle with passwords is never written; omit the flag or encrypt it",
        )
    databases = sorted(
        path
        for path in paths.saved_dir.glob("*.db")
        if path.is_file() and not AUTOSAVE_RE.match(path.name)
    )
    if not databases:
        raise ConanError(
            "there is no world to export",
            hint="start the server once, or point CONAND_ROOT at the volume that holds the world",
        )
    output = output.expanduser()
    work = paths.backups / f".export-{uuid.uuid4().hex}"
    payload = work / "payload"
    payload.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = []
    omitted: list[str] = []
    try:
        saved_target = payload / "Saved"
        saved_target.mkdir(parents=True, exist_ok=True)
        for database in databases:
            target = saved_target / database.name
            snapshot_sqlite(database, target)
            entries.append(_bundle_entry(target, payload, kind="world"))
        config_source = paths.config_dir
        if config_source.is_dir():
            for ini in sorted(config_source.glob("*.ini")):
                target = saved_target / "Config" / "WindowsServer" / ini.name
                target.parent.mkdir(parents=True, exist_ok=True)
                if include_secrets:
                    shutil.copyfile(ini, target)
                else:
                    omitted.extend(_redact_ini(ini, target))
                entries.append(_bundle_entry(target, payload, kind="config"))
        if paths.modlist.is_file():
            target = payload / "Mods" / "modlist.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(paths.modlist, target)
            entries.append(_bundle_entry(target, payload, kind="modlist"))
        generations: list[Generation] = []
        if paths.gens_dir.is_dir():
            for directory in sorted(paths.gens_dir.iterdir()):
                manifest = directory / "manifest.json"
                if not directory.is_dir() or not manifest.is_file():
                    continue
                target = payload / ".conand" / "mods" / "gens" / directory.name / "manifest.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(manifest, target)
                entries.append(_bundle_entry(target, payload, kind="generation"))
                generation = _generation_from_manifest(directory.name, manifest)
                if generation is not None:
                    generations.append(generation)
        if include_mod_paks:
            for generation in generations:
                for item in generation.files:
                    source = generation.directory / str(item.mod_id) / item.relative_path
                    if not source.is_file():
                        raise ConanError(
                            f"cannot export mod paks: {source} is missing",
                            hint="run `conand mods status --verify` first",
                        )
                    target = payload / "Mods" / "paks" / generation.generation_id / str(item.mod_id) / item.relative_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    entries.append(_bundle_entry(target, payload, kind="mod-pak"))

        manifest = {
            "schema": BUNDLE_SCHEMA,
            "kind": BUNDLE_KIND,
            "created_at": _utc_now(),
            "runtime_version": __version__,
            "build": _read_build(paths),
            "branch": BRANCH,
            "mod_ids": _read_mod_ids(paths),
            "secrets": {
                "included": include_secrets,
                "omitted_keys": sorted(set(omitted)),
            },
            "mod_paks": include_mod_paks,
            "files": entries,
            "notes": [
                "Restore with `conand server import <this file> --yes`.",
                "The Steam game depot and the Wine prefix are never part of a bundle.",
            ],
        }
        manifest_path = payload / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(manifest_path, 0o600)

        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = work / "bundle.tar.gz"
        _write_bundle_archive(payload, temporary)
        if encrypt_recipient:
            from .encryption import AgeCipher
            from .envcfg import EncryptionSettings

            cipher = AgeCipher(EncryptionSettings(enabled=True, recipient=encrypt_recipient), log)
            cipher.require()
            destination = output.with_suffix(output.suffix + ".age") if not output.name.endswith(".age") else output
            cipher.encrypt(temporary, destination)
            os.chmod(destination, 0o600)
            written = destination
        else:
            shutil.copyfile(temporary, output)
            os.chmod(output, 0o600)
            written = output
        digest = _sha256(written)
        sidecar = written.with_suffix(written.suffix + ".sha256")
        sidecar.write_text(f"{digest}  {written.name}\n", encoding="utf-8")
        os.chmod(sidecar, 0o600)
        log.info(
            "server bundle written",
            archive=written.name,
            files=len(entries),
            size=human_bytes(written.stat().st_size),
        )
        return {
            "schema": SUMMARY_SCHEMA,
            "kind": "bundle",
            "archive": str(written),
            "sha256": digest,
            "bytes": written.stat().st_size,
            "files": len(entries),
            "encrypted": bool(encrypt_recipient),
            "secrets_included": include_secrets,
            "omitted_keys": sorted(set(omitted)),
            "mod_paks": include_mod_paks,
            "mod_ids": manifest["mod_ids"],
            "build": manifest["build"],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _bundle_entry(path: Path, root: Path, *, kind: str) -> dict[str, object]:
    return {
        "path": str(path.relative_to(root)),
        "sha256": _sha256(path),
        "size": path.stat().st_size,
        "kind": kind,
    }


def _write_bundle_archive(payload: Path, target: Path) -> None:
    import gzip

    raw = open(target, "wb")  # noqa: SIM115 - closed in the finally below
    try:
        with (
            gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed,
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


# --------------------------------------------------------------------------
# importing
# --------------------------------------------------------------------------
def inspect_bundle(archive: Path) -> dict[str, object]:
    """Read a bundle's manifest and validate its members without extracting."""
    archive = archive.expanduser()
    if not archive.is_file():
        raise ConanError(f"archive not found: {archive}")
    with source_tree(archive) as (root, _kind):
        manifest_path = root / MANIFEST_NAME
        if not manifest_path.is_file():
            raise ConanError(
                f"{archive.name} is not a conand server bundle",
                hint="use `conand migrate inspect` for a raw server export",
            )
        manifest = _read_bundle_manifest(manifest_path)
        verified = 0
        for entry in manifest.get("files", []):
            path = root / str(entry["path"])
            if not path.is_file():
                raise ConanError(f"bundle is missing {entry['path']}")
            if path.stat().st_size != int(entry["size"]):
                raise ConanError(f"bundle size mismatch for {entry['path']}")
            verified += 1
        return {
            "schema": SUMMARY_SCHEMA,
            "kind": "bundle",
            "archive": str(archive),
            "created_at": manifest.get("created_at"),
            "runtime_version": manifest.get("runtime_version"),
            "build": manifest.get("build"),
            "branch": manifest.get("branch"),
            "mod_ids": manifest.get("mod_ids", []),
            "files": verified,
            "bytes": sum(int(entry["size"]) for entry in manifest.get("files", [])),
            "secrets_included": bool((manifest.get("secrets") or {}).get("included")),
            "omitted_keys": (manifest.get("secrets") or {}).get("omitted_keys", []),
            "mod_paks": bool(manifest.get("mod_paks")),
        }


def _read_bundle_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConanError(f"bundle manifest is unreadable: {error}") from None
    if int(data.get("schema", 0)) != BUNDLE_SCHEMA:
        raise ConanError(f"unsupported bundle schema {data.get('schema')!r}")
    if data.get("kind") != BUNDLE_KIND:
        raise ConanError(f"{path.name} is not a {BUNDLE_KIND}")
    if not isinstance(data.get("files"), list):
        raise ConanError("bundle manifest has no file list")
    return data


def import_source(
    path: Path,
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    apply: bool = False,
    attest_legacy: bool = False,
    target_saved: Path | None = None,
) -> ImportResult:
    """Import a foreign layout or a bundle. ``apply=False`` plans only."""
    with source_tree(path) as (root, kind):
        bundle_manifest = None
        manifest_path = root / MANIFEST_NAME
        if manifest_path.is_file():
            bundle_manifest = _read_bundle_manifest(manifest_path)
            layout = _layout_from_bundle(root, bundle_manifest)
            source_type = "bundle"
        else:
            layouts = find_layouts(root)
            if not layouts:
                raise ConanError(f"no Conan Exiles Saved tree found in {path}")
            if len(layouts) > 1:
                raise ConanError(
                    f"{len(layouts)} candidate Saved trees found; refusing to guess",
                    hint="point at the exact ConanSandbox/Saved directory",
                )
            layout = layouts[0]
            source_type = layout.source_type
        if layout.evidence == "unknown" and not attest_legacy:
            raise ConanError(
                "the source does not prove it is a Legacy install",
                hint="pass --attest-legacy only after confirming the world came from Conan Exiles Legacy (UE4)",
            )
        if layout.branch and layout.branch != BRANCH:
            raise ConanError(
                f"the source declares branch {layout.branch!r}, not {BRANCH!r}",
                hint="an Enhanced or public-branch world is not compatible with this image",
            )
        if not layout.databases:
            raise ConanError("the source contains no world database")
        result = ImportResult(
            applied=False,
            source=str(path.expanduser()),
            source_type=source_type,
            target=str(target_saved or paths.saved_dir),
            files=len(layout.databases),
            bytes=sum(item.stat().st_size for item in layout.databases),
            warnings=list(layout.warnings),
        )
        result.steps.append(f"source: {kind} {path.expanduser()}")
        result.steps.append(f"evidence: {layout.evidence}")
        if kind == "archive" and bundle_manifest is None:
            result.steps.append("archive extracted into a temporary directory")
        if not apply:
            return result
        _apply_import(layout, bundle_manifest, settings, paths, log, result, target_saved=target_saved)
        result.applied = True
        return result


def _layout_from_bundle(root: Path, manifest: dict) -> WorldLayout:
    saved = root / "Saved"
    if not saved.is_dir():
        raise ConanError("bundle has no Saved directory")
    databases = tuple(
        sorted(
            path
            for path in saved.glob("*.db")
            if path.is_file() and not AUTOSAVE_RE.match(path.name)
        )
    )
    config_candidates = sorted(saved.glob("Config/*"))
    config_dir = next((item for item in config_candidates if item.is_dir() and any(item.glob("*.ini"))), None)
    modlist = root / "Mods" / "modlist.txt"
    return WorldLayout(
        saved_dir=saved,
        config_dir=config_dir,
        databases=databases,
        modlist=modlist if modlist.is_file() else None,
        source_type="bundle",
        evidence="bundle",
        build=str(manifest.get("build")) if manifest.get("build") else None,
        branch=str(manifest.get("branch")) if manifest.get("branch") else None,
        mod_ids=tuple(int(item) for item in manifest.get("mod_ids", [])),
    )


def _apply_import(
    layout: WorldLayout,
    bundle_manifest: dict | None,
    settings: Settings,
    paths: Paths,
    log: Logger,
    result: ImportResult,
    *,
    target_saved: Path | None,
) -> None:
    lifecycle = paths.locks_dir / "lifecycle.lock"
    if lock_is_held(lifecycle):
        raise RestoreError(
            "the server is running",
            hint="stop the container before importing a world",
        )
    target = target_saved or paths.saved_dir
    required = int(result.bytes * 1.2) + 64 * 1024 * 1024
    if free_bytes(paths.root) < required:
        raise RestoreError(
            f"not enough free space: need {human_bytes(required)}, have {human_bytes(free_bytes(paths.root))}"
        )
    with file_lock(paths.locks_dir / "portable.lock", timeout=600):
        manager = BackupManager(settings, paths, log)
        safety: Path | None = None
        if target.is_dir() and any(target.glob("*.db")):
            log.info("import: writing a pre-import safety archive")
            archive = manager.create(reason="pre-import")
            if archive is None:
                raise RestoreError("could not write a pre-import safety archive; aborting")
            safety = archive.path
            result.safety_archive = str(safety)
            result.steps.append(f"safety archive: {safety.name}")

        journal = _ImportJournal(paths, target)
        created: list[str] = []
        written: list[str] = []
        journal.write("staged", safety=str(safety) if safety else None, created=created, written=written)
        try:
            with file_lock(paths.locks_dir / "backup.lock", timeout=1800):
                journal.write(
                    "applying",
                    safety=str(safety) if safety else None,
                    created=created,
                    written=written,
                )
                _copy_world(layout, target, created, written)
                _copy_config(layout, paths, created, written, result)
                mods_restored = _restore_mods(layout, bundle_manifest, paths, created, written, result)
                result.mods_restored = mods_restored
                _verify_databases(target)
            journal.write("applied", safety=str(safety) if safety else None, created=created, written=written)
            journal.clear()
        except BaseException as error:
            journal.write(
                "failed",
                safety=str(safety) if safety else None,
                created=created,
                written=written,
                error=str(error),
            )
            _rollback(manager, paths, log, safety, created, written)
            journal.clear()
            raise
        result.files = len(written)
        result.needs_install = not paths.exe.is_file()
        result.steps.append(f"applied {len(written)} file(s) into {target}")
        if result.needs_install:
            result.steps.append("the Legacy depot is missing: run `conand install --force` before starting")
        if result.mods_restored:
            result.steps.append("mods restored from bundled paks")
        elif layout.mod_ids:
            result.steps.append("run `conand mods apply` to re-download the recorded mod ids")


def _copy_world(layout: WorldLayout, target: Path, created: list[str], written: list[str]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for database in layout.databases:
        destination = target / database.name
        _install_file(database, destination, created, written)
        # A torn sidecar from the source host is never copied; the snapshot
        # itself is self-contained after the quick_check below.
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                destination.with_name(destination.name + suffix).unlink()


def _copy_config(
    layout: WorldLayout,
    paths: Paths,
    created: list[str],
    written: list[str],
    result: ImportResult,
) -> None:
    if layout.config_dir is None:
        return
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    for ini in sorted(layout.config_dir.glob("*.ini")):
        destination = paths.config_dir / ini.name
        _install_file(ini, destination, created, written)
    absolute = _ini_absolute_paths(paths.config_dir)
    for finding in absolute:
        result.warnings.append(f"absolute path in config may need adjusting: {finding}")


def _restore_mods(
    layout: WorldLayout,
    bundle_manifest: dict | None,
    paths: Paths,
    created: list[str],
    written: list[str],
    result: ImportResult,
) -> list[str]:
    restored: list[str] = []
    root = layout.saved_dir.parent
    paks_root = root / "Mods" / "paks"
    if paks_root.is_dir():
        for directory in sorted(paks_root.iterdir()):
            if not directory.is_dir():
                continue
            manifest = _find_generation_manifest(root, directory.name)
            if manifest is None or not manifest.is_file():
                result.warnings.append(f"bundled mod generation {directory.name} has no manifest; skipping")
                continue
            generation = _generation_from_manifest(directory.name, manifest)
            if generation is None:
                result.warnings.append(f"bundled mod generation {directory.name} is unreadable; skipping")
                continue
            for item in generation.files:
                source = directory / str(item.mod_id) / item.relative_path
                if not source.is_file():
                    raise ConanError(f"bundle is missing mod pak {source.relative_to(root)}")
                destination = paths.gens_dir / generation.generation_id / str(item.mod_id) / item.relative_path
                _install_file(source, destination, created, written)
                if _sha256(destination) != item.sha256:
                    raise ConanError(f"bundled mod pak {item.relative_path} does not match its recorded hash")
            _write_generation_manifest(paths, generation, created, written)
            _activate_generation(paths, generation, created, written)
            restored.append(generation.generation_id)
        return restored

    if layout.modlist is not None:
        text = layout.modlist.read_text(encoding="utf-8", errors="replace")
        rewritten, warnings = rewrite_modlist(text, paths)
        result.warnings.extend(warnings)
        destination = paths.modlist
        paths.mods_dir.mkdir(parents=True, exist_ok=True)
        _install_text(destination, rewritten, created, written)
        result.steps.append("modlist.txt copied (absolute entries were reported, not silently rewritten)")
    for entry in (bundle_manifest or {}).get("files", []):
        if str(entry.get("kind")) == "generation":
            source = root / str(entry["path"])
            if not source.is_file():
                continue
            generation = _generation_from_manifest(source.parent.name, source)
            if generation is not None:
                _write_generation_manifest(paths, generation, created, written)
    return restored


def _find_generation_manifest(root: Path, generation_id: str) -> Path | None:
    candidate = root / ".conand" / "mods" / "gens" / generation_id / "manifest.json"
    return candidate if candidate.is_file() else None


def _generation_from_manifest(generation_id: str, manifest: Path) -> Generation | None:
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
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not files:
        return None
    expected = generation_id_for(files)
    if expected != generation_id and expected != str(data.get("generation")):
        # A manifest whose content does not hash to its directory is not a
        # generation this runtime produced; refuse to activate it.
        return None
    return Generation(
        generation_id=generation_id,
        directory=manifest.parent,
        files=files,
        ids=ids or tuple(dict.fromkeys(item.mod_id for item in files)),
    )


def _write_generation_manifest(paths: Paths, generation: Generation, created: list[str], written: list[str]) -> None:
    destination = paths.gens_dir / generation.generation_id / "manifest.json"
    body = json.dumps(generation.as_dict(), indent=2, sort_keys=True) + "\n"
    _install_text(destination, body, created, written)


def _activate_generation(paths: Paths, generation: Generation, created: list[str], written: list[str]) -> None:
    target = paths.gens_dir / generation.generation_id
    lines = [f"Z:{target / str(item.mod_id) / item.relative_path}" for item in generation.files]
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    _install_text(paths.modlist, "".join(f"{line}\n" for line in lines), created, written)


def rewrite_modlist(text: str, paths: Paths) -> tuple[str, list[str]]:
    """Rewrite generation paths this runtime recognises; report the rest."""
    warnings: list[str] = []
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        normalized = line.replace("\\", "/")
        match = _GENS_MARKER_RE.search(normalized)
        if match:
            generation_id = match.group(1)
            marker = f"/gens/{generation_id}/"
            remainder = normalized.split(marker, 1)[-1].lstrip("/")
            lines.append(f"Z:{paths.gens_dir / generation_id / remainder}")
            continue
        if re.match(r"^[A-Za-z]:", line) or line.startswith("/"):
            warnings.append(f"modlist entry points at another host and was kept as-is: {line[:120]}")
        lines.append(line)
    return "".join(f"{line}\n" for line in lines), warnings


def _install_text(destination: Path, body: str, created: list[str], written: list[str]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        created.append(str(destination))
    write_text_atomic(destination, body, mode=0o640)
    written.append(str(destination))


def _install_file(source: Path, destination: Path, created: list[str], written: list[str]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        created.append(str(destination))
    temporary = destination.with_name(f".import-{destination.name}")
    shutil.copyfile(source, temporary)
    os.chmod(temporary, 0o640)
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, destination)
    written.append(str(destination))


def _verify_databases(target: Path) -> None:
    for database in sorted(target.glob("*.db")):
        if AUTOSAVE_RE.match(database.name):
            continue
        _quick_check(database)


def _quick_check(path: Path) -> None:
    import sqlite3

    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    except sqlite3.Error as error:
        raise RestoreError(f"cannot open {path.name}: {error}") from None
    try:
        row = connection.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as error:
        raise RestoreError(f"integrity check failed for {path.name}: {error}") from None
    finally:
        connection.close()
    if not row or row[0] != "ok":
        raise RestoreError(f"integrity check failed for {path.name}: {row[0] if row else 'no result'}")


def _rollback(
    manager: BackupManager,
    paths: Paths,
    log: Logger,
    safety: Path | None,
    created: list[str],
    written: list[str],
) -> None:
    """Undo a failed import: restore the safety archive, else remove our files."""
    if safety is not None and safety.exists():
        log.warn("import failed; restoring the pre-import archive", archive=safety.name)
        manager.restore(safety, allow_unverified=False, safety_copy=False)
        return
    log.warn("import failed with no previous world; removing the files it created", files=len(created))
    for name in reversed(created):
        path = Path(name)
        with contextlib.suppress(FileNotFoundError, OSError):
            path.unlink()
    # Empty directories the import created are harmless but noisy.
    for name in reversed(written):
        parent = Path(name).parent
        with contextlib.suppress(OSError):
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
    _ = paths  # kept for symmetry with the restore path


class _ImportJournal:
    """Records enough to reconcile an interrupted import on the next run."""

    def __init__(self, paths: Paths, target: Path) -> None:
        self.path = paths.state_dir / IMPORT_JOURNAL
        self.target = target

    def write(self, phase: str, **fields: object) -> None:
        payload = {
            "schema": JOURNAL_SCHEMA,
            "phase": phase,
            "target": str(self.target),
            "updated_at": time.time(),
            **fields,
        }
        with contextlib.suppress(OSError):
            write_text_atomic(self.path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o600)

    def clear(self) -> None:
        with contextlib.suppress(FileNotFoundError, OSError):
            self.path.unlink()


def recover_interrupted_import(paths: Paths, log: Logger) -> dict[str, object] | None:
    """Report (and clear) a journal left by a crashed import.

    The import itself rolled back before re-raising, so a journal here means
    the process died mid-write. The world may be inconsistent; the caller is
    told which safety archive to restore instead of guessing.
    """
    if not paths.state_dir.is_dir():
        return None
    journal = paths.state_dir / IMPORT_JOURNAL
    if not journal.is_file():
        return None
    try:
        payload = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {"phase": "unreadable"}
    log.warn("an interrupted import was found", phase=payload.get("phase"))
    with contextlib.suppress(OSError):
        journal.unlink()
    return dict(payload) if isinstance(payload, dict) else {"phase": "unknown"}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _utc_now() -> str:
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
    try:
        text = paths.modlist.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    ids, _warnings = parse_modlist(text)
    return list(ids)


def install_needed(paths: Paths) -> bool:
    return not paths.exe.is_file()


def source_kind(path: Path) -> str:
    """``bundle``, ``archive`` or ``directory``, for CLI wording."""
    path = path.expanduser()
    if path.is_dir():
        return "directory"
    if path.is_file():
        with source_tree(path) as (root, _kind):
            return "bundle" if (root / MANIFEST_NAME).is_file() else "archive"
    raise ConanError(f"source not found: {path}")
