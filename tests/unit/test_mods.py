"""Workshop mod staging, generations and atomic activation."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import FakeSteam

from cond.envcfg import ModSelection
from cond.errors import ModsError
from cond.mods import ModManager
from cond.paths import Paths


def manager(paths: Paths, steam: FakeSteam, settings, log) -> ModManager:
    return ModManager(settings, paths, steam, log)


def test_unset_mod_ids_preserves_the_existing_modlist(paths: Paths, fake_steam, make_settings, log):
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text("Z:/conanexiles/ConanSandbox/Mods/Manual.pak\n", encoding="utf-8")
    before = paths.modlist.read_bytes()
    mods = manager(paths, fake_steam, make_settings(), log)
    assert mods.sync(ModSelection(managed=False)) is None
    assert paths.modlist.read_bytes() == before
    assert fake_steam.workshop_calls == []


def test_managed_empty_list_clears_managed_mods(paths: Paths, fake_steam, make_settings, log):
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text("Z:/something.pak\n", encoding="utf-8")
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=()))
    assert generation is not None and generation.generation_id == "empty"
    assert paths.modlist.read_text() == ""
    assert fake_steam.workshop_calls == []


def test_managed_list_activates_one_generation_in_declared_order(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["B.pak"], 222: ["A.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=(111, 222)))
    assert generation is not None
    lines = paths.modlist.read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Z:")
    assert "/111/" in lines[0] and lines[0].endswith("B.pak")
    assert "/222/" in lines[1] and lines[1].endswith("A.pak")
    # Files live inside the immutable generation, not in the live Mods folder.
    assert (generation.directory / "111" / "B.pak").is_file()
    manifest = json.loads((generation.directory / "manifest.json").read_text())
    assert manifest["ids"] == [111, 222]
    assert len(manifest["files"]) == 2


def test_nested_and_multi_pak_items_are_discovered_deterministically(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {333: ["Main.pak", "Sub/Extra.pak", "Sub/More.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=(333,)))
    assert generation is not None
    relative = [item.relative_path for item in generation.files]
    assert relative == ["Main.pak", "Sub/Extra.pak", "Sub/More.pak"]
    assert len(paths.modlist.read_text().splitlines()) == 3


def test_paths_with_spaces_are_kept_verbatim(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {444: ["My Mod (v2).pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=(444,)))
    assert generation is not None
    line = paths.modlist.read_text().strip()
    assert line.endswith("My Mod (v2).pak")


def test_forty_mods_stay_in_order(paths: Paths, fake_steam, make_settings, log):
    ids = tuple(range(1001, 1041))
    fake_steam.workshop_files = {mod_id: [f"mod_{mod_id}.pak"] for mod_id in ids}
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=ids))
    assert generation is not None
    assert generation.ids == ids
    lines = paths.modlist.read_text().splitlines()
    assert len(lines) == 40
    assert all(f"/{mod_id}/" in line for mod_id, line in zip(ids, lines, strict=True))


def test_missing_item_keeps_the_previous_modlist_and_generation(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["good.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    before = paths.modlist.read_bytes()

    def failing(ids, install_dir):
        content = Path(install_dir) / "steamapps" / "workshop" / "content" / "440900"
        for mod_id in ids:
            if mod_id == 999:
                continue
            item = content / str(mod_id)
            item.mkdir(parents=True, exist_ok=True)
            (item / f"mod_{mod_id}.pak").write_bytes(b"pak")

    fake_steam.workshop_download = failing  # type: ignore[method-assign]
    with pytest.raises(ModsError, match="999"):
        mods.sync(ModSelection(managed=True, ids=(111, 999)))
    assert paths.modlist.read_bytes() == before
    assert mods.active_generation() is not None


def test_identical_content_reuses_the_same_generation(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    second = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None and second is not None
    assert first.generation_id == second.generation_id
    assert len([path for path in paths.gens_dir.iterdir() if path.is_dir()]) == 1


def test_active_generation_reads_back_the_live_modlist(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    generation = mods.sync(ModSelection(managed=True, ids=(111,)))
    active = mods.active_generation()
    assert active is not None and generation is not None
    assert active.generation_id == generation.generation_id
    assert active.ids == (111,)


def test_prune_keeps_the_configured_number_of_generations(paths: Paths, fake_steam, make_settings, log):
    mods = manager(paths, fake_steam, make_settings(keep_generations=2), log)
    for index in range(4):
        fake_steam.workshop_files = {111: [f"a{index}.pak"]}
        mods.sync(ModSelection(managed=True, ids=(111,)))
    remaining = [path for path in paths.gens_dir.iterdir() if path.is_dir()]
    assert len(remaining) == 2
    active = mods.active_generation()
    assert active is not None and active.directory in remaining


def test_staging_directory_is_removed_after_success_and_failure(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    mods.sync(ModSelection(managed=True, ids=(111,)))
    assert list(paths.staging_dir.iterdir()) == []

    def failing(ids, install_dir):
        return None

    fake_steam.workshop_download = failing  # type: ignore[method-assign]
    with pytest.raises(ModsError):
        mods.sync(ModSelection(managed=True, ids=(222,)))
    assert list(paths.staging_dir.iterdir()) == []


def test_modlist_is_written_atomically_with_sane_permissions(paths: Paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = manager(paths, fake_steam, make_settings(), log)
    mods.sync(ModSelection(managed=True, ids=(111,)))
    assert os.stat(paths.modlist).st_mode & 0o777 == 0o640
    assert not list(paths.mods_dir.glob(".tmp-*"))
