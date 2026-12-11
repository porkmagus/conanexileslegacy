"""Workshop mod management with atomic generations.

Why generations: Conan reads ``ConanSandbox/Mods/modlist.txt`` at startup and
loads exactly the ``.pak`` files listed there. Writing that file in place while
files are still being downloaded produces a half-prepared server, and a failed
download must not destroy the previous working mod set.

The manager therefore downloads every requested item into a staging directory,
materialises one immutable generation directory per complete set, and only then
replaces ``modlist.txt`` in a single atomic rename. The previous generation is
kept, so a bad update can be reverted by pointing the modlist back at it.

``MOD_IDS`` semantics
---------------------
* unset        -> preserve whatever modlist is on disk (manual mode)
* empty string -> manage an empty modlist (explicit removal)
* list         -> download, verify, activate that exact ordered list
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .envcfg import ModSelection, Settings
from .errors import ModsError
from .ini import write_text_atomic
from .log import Logger
from .paths import Paths
from .steam import SteamClient

MANIFEST_SCHEMA = 1


@dataclass(frozen=True)
class ModFile:
    mod_id: int
    relative_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class Generation:
    generation_id: str
    directory: Path
    files: tuple[ModFile, ...]
    ids: tuple[int, ...]

    def modlist_lines(self) -> list[str]:
        return [f"Z:{self.directory / str(item.mod_id) / item.relative_path}" for item in self.files]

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


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ModManager:
    def __init__(self, settings: Settings, paths: Paths, steam: SteamClient, log: Logger) -> None:
        self.settings = settings
        self.paths = paths
        self.steam = steam
        self.log = log

    # ---- public API ------------------------------------------------------
    def sync(self, selection: ModSelection) -> Generation | None:
        """Apply ``selection``. Returns the active generation, or None when preserving."""
        if not selection.managed:
            self.log.info("mods: MOD_IDS unset, preserving the existing modlist")
            return None
        if selection.empty:
            self._activate([])
            self.log.info("mods: managed empty list activated (managed mods removed)")
            return Generation("empty", self.paths.gens_dir / "empty", (), ())

        started = time.time()
        staging = self.paths.staging_dir / f"stage-{int(started)}-{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            self.log.info("mods: downloading", count=len(selection.ids))
            self.steam.workshop_download(selection.ids, staging)
            generation = self._materialise(selection.ids, staging)
            self._activate(generation.modlist_lines())
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        shutil.rmtree(staging, ignore_errors=True)
        self._prune()
        elapsed = round(time.time() - started, 1)
        self.log.info(
            "mods: generation activated",
            generation=generation.generation_id,
            paks=len(generation.files),
            seconds=elapsed,
        )
        return generation

    def active_generation(self) -> Generation | None:
        """Read back the generation referenced by the live modlist, if any."""
        if not self.paths.modlist.exists():
            return None
        try:
            lines = [line.strip() for line in self.paths.modlist.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return None
        generations = {str(path) for line in lines for path in [self._generation_from_line(line)] if path}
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

    def _collect_paks(self, ids: tuple[int, ...], staging: Path) -> list[tuple[int, Path, str]]:
        content_root = staging / "steamapps" / "workshop" / "content" / "440900"
        collected: list[tuple[int, Path, str]] = []
        for mod_id in ids:
            item_dir = content_root / str(mod_id)
            paks = sorted(
                (path for path in item_dir.rglob("*") if path.is_file() and path.suffix.lower() == ".pak"),
                key=lambda path: str(path.relative_to(item_dir)),
            )
            if not paks:
                raise ModsError(
                    f"Workshop item {mod_id} produced no .pak file",
                    hint="private or removed items cannot be downloaded anonymously; "
                    "remove the id or host the mod manually",
                )
            for pak in paks:
                collected.append((mod_id, pak, str(pak.relative_to(item_dir))))
        return collected

    def fingerprint(self, ids: tuple[int, ...], staging: Path) -> str:
        """Identity of the mod set staged on disk, without materialising it."""
        digest = hashlib.sha256()
        for mod_id, pak, relative in self._collect_paks(ids, staging):
            digest.update(f"{mod_id}/{relative}:{sha256_file(pak)}\n".encode())
        return digest.hexdigest()[:12]

    def _materialise(self, ids: tuple[int, ...], staging: Path) -> Generation:
        collected = self._collect_paks(ids, staging)
        files: list[ModFile] = []
        for mod_id, pak, relative in collected:
            files.append(
                ModFile(
                    mod_id=mod_id,
                    relative_path=relative,
                    sha256=sha256_file(pak),
                    size=pak.stat().st_size,
                )
            )

        digest = hashlib.sha256()
        for item in files:
            digest.update(f"{item.mod_id}/{item.relative_path}:{item.sha256}\n".encode())
        generation_id = digest.hexdigest()[:12]

        directory = self.paths.gens_dir / generation_id
        directory.mkdir(parents=True, exist_ok=True)
        for (mod_id, pak, relative), entry in zip(collected, files, strict=True):
            target = directory / str(mod_id) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size == entry.size:
                continue
            tmp = target.with_name(target.name + ".tmp")
            try:
                os.link(pak, tmp)
            except OSError:
                shutil.copyfile(pak, tmp)
            os.replace(tmp, target)

        generation = Generation(generation_id=generation_id, directory=directory, files=tuple(files), ids=ids)
        write_text_atomic(
            directory / "manifest.json",
            json.dumps(generation.as_dict(), indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )
        return generation

    def _activate(self, lines: list[str]) -> None:
        self.paths.mods_dir.mkdir(parents=True, exist_ok=True)
        body = "".join(f"{line}\n" for line in lines)
        write_text_atomic(self.paths.modlist, body, mode=0o640)

    def _prune(self) -> None:
        """Delete old generations, keeping the newest ``MOD_KEEP_GENERATIONS``."""
        if not self.paths.gens_dir.exists():
            return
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
            if path in retained:
                continue
            self.log.info("mods: pruning generation", generation=path.name)
            shutil.rmtree(path, ignore_errors=True)
