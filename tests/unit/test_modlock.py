"""Lockfiles: exact identity, pinned activation and rollback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeSteam

from cond.envcfg import ModLockSettings, ModSelection, Settings, load_settings
from cond.errors import ConfigError, ModsError
from cond.fsutil import file_lock
from cond.log import Logger
from cond.modlock import (
    compare,
    lock_from_generation,
    protected_generations,
    read_lock,
    rollback,
    verify_generation,
    write_lock,
)
from cond.mods import ModManager
from cond.paths import Paths
from cond.storage import cleanup


def _settings(**overrides) -> Settings:
    base = {
        "admin_password": "admin-secret-1",
        "backup_enabled": False,
        "mods": ModSelection(managed=True, ids=(111,)),
        "keep_generations": 2,
    }
    base.update(overrides)
    return Settings(**base)


def _manager(paths: Paths, steam: FakeSteam, log: Logger, settings: Settings | None = None) -> ModManager:
    return ModManager(settings or _settings(), paths, steam, log)


def _activate(manager: ModManager, ids: tuple[int, ...] = (111,)):
    return manager.sync(ModSelection(managed=True, ids=ids))


def test_lock_round_trip_is_deterministic(tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger) -> None:
    manager = _manager(paths, fake_steam, log)
    generation = _activate(manager)
    assert generation is not None
    lock = lock_from_generation(generation, build="987654", source="manual")

    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    write_lock(first, lock)
    write_lock(second, lock)
    assert first.read_bytes() == second.read_bytes()

    loaded = read_lock(first)
    assert loaded.generation == generation.generation_id
    assert loaded.ids == (111,)
    assert loaded.build == "987654"
    assert [(pak.mod_id, pak.path) for pak in loaded.paks] == [(entry.mod_id, entry.relative_path) for entry in generation.files]
    assert loaded.total_bytes == sum(entry.size for entry in generation.files)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update(schema=2),
        lambda data: data["paks"][0].update(path="/etc/passwd"),
        lambda data: data["paks"][0].update(path="../escape.pak"),
        lambda data: data["paks"][0].update(sha256="not-a-digest"),
        lambda data: data["paks"].append(dict(data["paks"][0])),
        lambda data: data.update(ids=["111"]),
    ],
)
def test_read_lock_rejects_invalid_documents(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger, mutate
) -> None:
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    data = lock_from_generation(generation).as_dict()
    mutate(data)
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ModsError):
        read_lock(path)


def test_compare_detects_changed_bytes_and_order(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    lock = lock_from_generation(generation)
    assert compare(lock, generation).matches is True

    changed = lock.as_dict()
    changed["paks"][0]["sha256"] = "0" * 64
    changed_path = tmp_path / "changed.json"
    changed_path.write_text(json.dumps(changed), encoding="utf-8")
    result = compare(read_lock(changed_path), generation)
    assert result.matches is False and result.changed

    reordered = lock.as_dict()
    reordered["ids"] = [222]
    reordered_path = tmp_path / "reordered.json"
    reordered_path.write_text(json.dumps(reordered), encoding="utf-8")
    assert compare(read_lock(reordered_path), generation).order_matches is False


def test_pinned_lock_accepts_matching_bytes_and_refuses_changes(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _manager(paths, fake_steam, log)
    generation = _activate(manager)
    assert generation is not None
    lock_path = write_lock(tmp_path / "pin.json", lock_from_generation(generation))
    pinned = _settings(mod_lock=ModLockSettings(path=str(lock_path)))

    # Same bytes: activation succeeds and stays on the same generation.
    again = ModManager(pinned, paths, fake_steam, log).sync(ModSelection(managed=True, ids=(111,)))
    assert again is not None and again.generation_id == generation.generation_id

    modlist_before = paths.modlist.read_bytes()

    def changed_download(ids: tuple[int, ...], install_dir: Path) -> None:
        content = install_dir / "steamapps" / "workshop" / "content" / "440900"
        for mod_id in ids:
            pak = content / str(mod_id) / "mod_111.pak"
            pak.parent.mkdir(parents=True, exist_ok=True)
            pak.write_bytes(b"upstream-changed-the-bytes")

    fake_steam.workshop_download = changed_download  # type: ignore[method-assign]
    with pytest.raises(ModsError, match="MOD_LOCK_FILE"):
        ModManager(pinned, paths, fake_steam, log).sync(ModSelection(managed=True, ids=(111,)))
    assert paths.modlist.read_bytes() == modlist_before


def test_rollback_activates_a_retained_generation(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _manager(paths, fake_steam, log)
    first = _activate(manager)
    assert first is not None
    fake_steam.workshop_files[111] = ["second.pak"]
    second = _activate(manager)
    assert second is not None and second.generation_id != first.generation_id

    restored = rollback(paths, log, first.generation_id)
    assert restored.generation_id == first.generation_id
    assert paths.modlist.read_text(encoding="utf-8") == "".join(
        f"Z:{first.directory / str(item.mod_id) / item.relative_path}\n" for item in first.files
    )


def test_rollback_refuses_a_running_server(paths: Paths, fake_steam: FakeSteam, log: Logger) -> None:
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    with file_lock(paths.locks_dir / "lifecycle.lock"), pytest.raises(ModsError, match="running"):
        rollback(paths, log, generation.generation_id)


def test_rollback_refuses_unknown_or_tampered_generations(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    with pytest.raises(ModsError, match="not retained"):
        rollback(paths, log, "abcdef123456")

    pak = generation.directory / "111" / "mod_111.pak"
    pak.write_bytes(b"tampered")
    with pytest.raises(ModsError, match=r"size mismatch|hash mismatch"):
        verify_generation(paths, generation.generation_id)


def test_locked_generation_survives_pruning_and_cleanup(
    tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=1))
    first = _activate(manager)
    assert first is not None
    lock_path = write_lock(paths.modlocks_dir / f"{first.generation_id}.json", lock_from_generation(first))

    fake_steam.workshop_files[111] = ["second.pak"]
    second = _activate(manager)
    assert second is not None and second.generation_id != first.generation_id
    assert first.directory.is_dir(), "prune must keep a locked generation"

    assert protected_generations(paths) == {first.generation_id}
    report = cleanup(_settings(keep_generations=1), paths, log, apply=False)
    listed = {Path(item["path"]).name for item in report["candidates"]}
    assert first.generation_id not in listed
    assert lock_path.is_file()


def test_envcfg_pins_the_selection_from_the_lockfile(tmp_path: Path, paths: Paths, fake_steam: FakeSteam, log: Logger) -> None:
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    lock_path = write_lock(tmp_path / "pin.json", lock_from_generation(generation))
    settings = load_settings({"ADMIN_PASSWORD": "admin-secret-1", "MOD_LOCK_FILE": str(lock_path)})
    assert settings.mods.managed is True
    assert settings.mods.source == "lock"
    assert settings.mods.ids == (111,)
    assert settings.mod_lock.enabled is True


def test_envcfg_rejects_lockfile_with_other_selection_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mutually exclusive"):
        load_settings(
            {"ADMIN_PASSWORD": "admin-secret-1", "MOD_LOCK_FILE": str(tmp_path / "missing.json"), "MOD_IDS": "111"}
        )
    with pytest.raises(ConfigError, match="MOD_LOCK_FILE"):
        load_settings({"ADMIN_PASSWORD": "admin-secret-1", "MOD_LOCK_FILE": str(tmp_path / "missing.json")})


def test_verify_generation_rejects_symlinked_entries(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    """Even a byte-identical symlink is not a retained pak file."""
    generation = _activate(_manager(paths, fake_steam, log))
    assert generation is not None
    pak = generation.directory / "111" / "mod_111.pak"
    original = pak.read_bytes()
    copy = paths.root / "copy.pak"
    copy.write_bytes(original)
    pak.unlink()
    pak.symlink_to(copy)

    with pytest.raises(ModsError, match="regular"):
        verify_generation(paths, generation.generation_id)
    with pytest.raises(ModsError, match="regular"):
        rollback(paths, log, generation.generation_id)
