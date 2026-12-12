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


def test_prepare_hashes_a_staged_candidate_without_downloading(paths: Paths, fake_steam, make_settings, log) -> None:
    staging = paths.staging_dir / "prepared-test"
    pak = staging / "steamapps" / "workshop" / "content" / "440900" / "111" / "mod_111.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(b"pak-bytes")
    mods = manager(paths, fake_steam, make_settings(), log)

    prepared = mods.prepare(ModSelection(managed=True, ids=(111,)), staging, build="100")

    assert fake_steam.workshop_calls == [], "preparing must not download"
    assert prepared.ids == (111,)
    assert prepared.build == "100"
    assert [item.mod_id for item in prepared.items] == [111]
    assert prepared.fingerprint


def test_sync_prepared_activates_without_downloading(paths: Paths, fake_steam, make_settings, log) -> None:
    staging = paths.staging_dir / "prepared-test"
    pak = staging / "steamapps" / "workshop" / "content" / "440900" / "111" / "mod_111.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(b"pak-bytes")
    mods = manager(paths, fake_steam, make_settings(), log)
    selection = ModSelection(managed=True, ids=(111,))
    prepared = mods.prepare(selection, staging, build="100")

    result = mods.sync_prepared(selection, prepared)

    assert fake_steam.workshop_calls == [], "activation must reuse the prepared bytes"
    assert result.generation is not None
    assert result.generation.generation_id == prepared.fingerprint
    assert paths.modlist.read_text(encoding="utf-8").strip().startswith("Z:")


def test_sync_prepared_rejects_a_changed_selection(paths: Paths, fake_steam, make_settings, log) -> None:
    staging = paths.staging_dir / "prepared-test"
    item = staging / "steamapps" / "workshop" / "content" / "440900" / "111"
    item.mkdir(parents=True)
    (item / "mod_111.pak").write_bytes(b"pak-bytes")
    mods = manager(paths, fake_steam, make_settings(), log)
    prepared = mods.prepare(ModSelection(managed=True, ids=(111,)), staging)

    with pytest.raises(ModsError, match="no longer matches"):
        mods.sync_prepared(ModSelection(managed=True, ids=(222,)), prepared)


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


# ---------------------------------------------------------------------------
# v1.1: change plans, per-item policy, diagnostics
# ---------------------------------------------------------------------------
from cond.errors import SteamError  # noqa: E402
from cond.mods import Generation, ModFile, StagedItem, build_plan  # noqa: E402


def staged(mod_id: int, *files: tuple[str, str]) -> StagedItem:
    entries = tuple(
        ModFile(mod_id=mod_id, relative_path=name, sha256=digest, size=len(digest))
        for name, digest in files
    )
    return StagedItem(mod_id=mod_id, files=entries)


def generation(gen_id: str, items: tuple[StagedItem, ...]) -> Generation:
    files = tuple(entry for item in items for entry in item.files)
    return Generation(gen_id, Path("/nonexistent") / gen_id, files, tuple(item.mod_id for item in items))


def test_plan_reports_added_removed_changed_reordered_and_unchanged():
    a = staged(111, ("a.pak", "a1"))
    b = staged(222, ("b.pak", "b1"))
    active = generation("old", (a, b))
    new_a = staged(111, ("a.pak", "a2"))  # changed content
    d = staged(444, ("d.pak", "d1"))
    plan = build_plan(active, (b, new_a, d))
    assert plan.added == (444,)
    assert plan.changed == (111,)
    assert plan.reordered == (222,)  # 111 is reported as changed, not reordered
    assert plan.removed == ()
    assert plan.unchanged == ()
    assert plan.has_changes is True
    assert plan.fingerprint_before == "old"
    assert plan.verification == "content-hash"


def test_pure_reorder_marks_both_sides():
    a = staged(111, ("a.pak", "a1"))
    b = staged(222, ("b.pak", "b1"))
    plan = build_plan(generation("old", (a, b)), (b, a))
    assert set(plan.reordered) == {111, 222}
    assert plan.changed == () and plan.added == () and plan.removed == ()


def test_plan_removed_items_and_unchanged_set():
    a = staged(111, ("a.pak", "a1"))
    b = staged(222, ("b.pak", "b1"))
    plan = build_plan(generation("old", (a, b)), (a,))
    assert plan.removed == (222,)
    assert plan.unchanged == (111,)
    same = build_plan(generation("old", (a, b)), (a, b))
    assert same.has_changes is False
    assert same.unchanged == (111, 222)


def test_plan_against_nothing_is_all_added():
    plan = build_plan(None, (staged(111, ("a.pak", "a1")),))
    assert plan.added == (111,)
    assert plan.fingerprint_before is None


def test_skip_unavailable_policy_activates_the_remaining_items(paths, fake_steam, make_settings, log):
    def partial(ids, install_dir):
        content = install_dir / "steamapps" / "workshop" / "content" / "440900"
        item = content / "111"
        item.mkdir(parents=True, exist_ok=True)
        (item / "a.pak").write_bytes(b"pak")
        raise SteamError("Workshop items did not produce any .pak files: 222")

    fake_steam.workshop_download = partial  # type: ignore[method-assign]
    settings = make_settings(
        mods=ModSelection(managed=True, ids=(111, 222)),
        mod_skip_unavailable=True,
    )
    mods = ModManager(settings, paths, fake_steam, log)
    result = mods.sync_with_plan(ModSelection(managed=True, ids=(111, 222)))
    assert result.generation is not None
    assert result.generation.ids == (111,)
    assert result.skipped == (222,)
    assert "111" in paths.modlist.read_text()


def test_without_skip_policy_a_partial_download_keeps_the_previous_generation(
    paths, fake_steam, make_settings, log
):
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text("Z:/previous.pak\n", encoding="utf-8")

    def partial(ids, install_dir):
        content = install_dir / "steamapps" / "workshop" / "content" / "440900"
        item = content / "111"
        item.mkdir(parents=True, exist_ok=True)
        (item / "a.pak").write_bytes(b"pak")
        raise SteamError("workshop unavailable")

    fake_steam.workshop_download = partial  # type: ignore[method-assign]
    mods = ModManager(make_settings(mods=ModSelection(managed=True, ids=(111, 222))), paths, fake_steam, log)
    with pytest.raises(SteamError):
        mods.sync_with_plan(ModSelection(managed=True, ids=(111, 222)))
    assert paths.modlist.read_text() == "Z:/previous.pak\n"
    state = json.loads(paths.mods_state.read_text())
    assert state["result"] == "failed"


def test_diagnostics_reads_the_active_generation_without_writing(paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    settings = make_settings(mods=ModSelection(managed=True, ids=(111, 222)))
    mods = ModManager(settings, paths, fake_steam, log)
    result = mods.sync_with_plan(ModSelection(managed=True, ids=(111, 222)))
    before = paths.modlist.read_bytes()

    payload = mods.diagnostics(names={111: "Alpha"})
    assert payload["mode"] == "managed"
    assert payload["generation"] == result.generation.generation_id
    assert [entry["id"] for entry in payload["mods"]] == [111, 222]
    assert [entry["order"] for entry in payload["mods"]] == [1, 2]
    assert payload["mods"][0]["name"] == "Alpha"
    assert payload["mods"][0]["verification"] == "recorded"
    assert payload["total_bytes"] > 0
    assert paths.modlist.read_bytes() == before
    assert payload["last_check"]["result"] == "activated"


def test_diagnostics_detects_missing_and_modified_files(paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    settings = make_settings(mods=ModSelection(managed=True, ids=(111,)))
    mods = ModManager(settings, paths, fake_steam, log)
    result = mods.sync_with_plan(ModSelection(managed=True, ids=(111,)))
    assert result.generation is not None
    pak = result.generation.directory / "111" / "a.pak"
    original = pak.read_bytes()
    pak.write_bytes(original + b"x")  # size mismatch
    payload = mods.diagnostics()
    assert payload["mods"][0]["verification"] == "mismatch"
    pak.unlink()
    payload = mods.diagnostics()
    assert payload["mods"][0]["verification"] == "missing"
    assert payload["mods"][0]["missing"] == ["a.pak"]


def test_diagnostics_hash_verification_detects_same_size_corruption(paths, fake_steam, make_settings, log):
    fake_steam.workshop_files = {111: ["a.pak"]}
    settings = make_settings(mods=ModSelection(managed=True, ids=(111,)))
    mods = ModManager(settings, paths, fake_steam, log)
    result = mods.sync_with_plan(ModSelection(managed=True, ids=(111,)))
    pak = result.generation.directory / "111" / "a.pak"
    data = bytearray(pak.read_bytes())
    data[0] ^= 0xFF
    pak.write_bytes(bytes(data))
    assert mods.diagnostics()["mods"][0]["verification"] == "recorded"
    assert mods.diagnostics(verify_hashes=True)["mods"][0]["verification"] == "mismatch"
