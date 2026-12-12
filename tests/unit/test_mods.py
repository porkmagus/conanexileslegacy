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

# ---------------------------------------------------------------------------
# Workshop and startup efficiency: verified reuse, TOCTOU, work counts
# ---------------------------------------------------------------------------
import errno  # noqa: E402
import hashlib  # noqa: E402

import cond.mods as mods_module  # noqa: E402
from cond.mods import sha256_file  # noqa: E402


def flip_byte(path: Path) -> None:
    """Same-size in-place modification: size and name are unchanged."""
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))

def test_resync_repairs_a_same_size_modified_pak(paths, fake_steam, make_settings, log):
    """A same-size modified pak must never be accepted as an existing target."""
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    pak = first.directory / "111" / "a.pak"
    original = pak.read_bytes()
    flip_byte(pak)
    assert pak.stat().st_size == len(original), "corruption must be same-size"

    second = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert second is not None
    assert second.generation_id == first.generation_id
    assert pak.read_bytes() == original, "the modified pak must be replaced, not reused"

def test_resync_heals_a_stale_manifest_that_records_tampered_digests(paths, fake_steam, make_settings, log):
    """Manifest metadata is a hint: it can never authorise tampered bytes."""
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    pak = first.directory / "111" / "a.pak"
    original = pak.read_bytes()
    flip_byte(pak)
    manifest_path = first.directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["sha256"] = sha256_file(pak)  # stale manifest blesses the tampered bytes
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    second = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert second is not None
    assert pak.read_bytes() == original
    healed = json.loads(manifest_path.read_text())
    assert healed["files"][0]["sha256"] == hashlib.sha256(original).hexdigest()
    assert healed["files"][0]["size"] == len(original)

def test_materialise_replaces_a_symlink_target_with_verified_bytes(paths, fake_steam, make_settings, log):
    """A symlink planted at the target path is never an acceptable pak."""
    fake_steam.workshop_files = {111: ["a.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    pak = first.directory / "111" / "a.pak"
    original = pak.read_bytes()
    elsewhere = paths.root / "elsewhere.pak"
    elsewhere.write_bytes(original + b"x")
    pak.unlink()
    pak.symlink_to(elsewhere)

    second = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert second is not None
    assert not pak.is_symlink()
    assert pak.is_file()
    assert pak.read_bytes() == original

def test_sync_prepared_refuses_staging_that_changed_after_preparation(paths, fake_steam, make_settings, log):
    """Prepared digests describe specific bytes; changed bytes must not slip through."""
    staging = paths.staging_dir / "prepared-test"
    pak = staging / "steamapps" / "workshop" / "content" / "440900" / "111" / "mod_111.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(b"pak-bytes")
    mods = ModManager(make_settings(), paths, fake_steam, log)
    selection = ModSelection(managed=True, ids=(111,))
    prepared = mods.prepare(selection, staging, build="100")
    flip_byte(pak)  # same size, different bytes, after the digests were taken

    with pytest.raises(ModsError):
        mods.sync_prepared(selection, prepared)
    assert not paths.modlist.exists() or "mod_111" not in paths.modlist.read_text()
    assert mods.active_generation() is None

def test_disk_pressure_mid_materialise_keeps_the_previous_generation(paths, fake_steam, make_settings, log):
    """A failed copy leaves no tmp files and never disturbs the live modlist."""
    fake_steam.workshop_files = {111: ["first.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    first = mods.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    before = paths.modlist.read_bytes()

    fake_steam.workshop_files = {111: ["second.pak"]}
    real_replace = os.replace
    def failing_replace(src, dst, **kwargs):
        if str(dst).endswith(".pak"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(src, dst, **kwargs)

    os.replace = failing_replace
    try:
        with pytest.raises(ModsError):
            mods.sync(ModSelection(managed=True, ids=(111,)))
    finally:
        os.replace = real_replace
    assert paths.modlist.read_bytes() == before
    assert mods.active_generation() is not None
    assert not list(paths.gens_dir.rglob("*.tmp")), "partial copies must be cleaned up"
    state = json.loads(paths.mods_state.read_text())
    assert state["result"] == "failed"

def test_interrupted_generation_is_completed_after_a_crash(paths, fake_steam, make_settings, log):
    """A partially materialised generation is finished and verified on the retry."""
    fake_steam.workshop_files = {333: ["Main.pak", "Sub/Extra.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    staging = paths.staging_dir / "probe"
    mods.download_only((333,), staging)
    staged, missing = mods.scan_staging((333,), staging)
    assert missing == ()
    generation_id = mods_module._generation_id(staged)
    target = paths.gens_dir / generation_id / "333" / "Main.pak"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x" * staged[0].files[0].size)  # wrong bytes, right size

    generation = mods.sync(ModSelection(managed=True, ids=(333,)))
    assert generation is not None
    assert generation.generation_id == generation_id
    for entry in generation.files:
        path = generation.directory / str(entry.mod_id) / entry.relative_path
        assert path.is_file()
        assert sha256_file(path) == entry.sha256
    assert (generation.directory / "manifest.json").is_file()

def test_no_op_resync_writes_only_the_state_record(paths, fake_steam, make_settings, log):
    """An unchanged, verified install must not rewrite the manifest or modlist."""
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    mods.sync(ModSelection(managed=True, ids=(111, 222)))
    modlist_before = paths.modlist.read_bytes()

    writes: list[str] = []
    real_write = mods_module.write_text_atomic
    def counting_write(path, body, mode=0o640):
        writes.append(str(path))
        return real_write(path, body, mode=mode)
    mods_module.write_text_atomic = counting_write
    try:
        mods.sync(ModSelection(managed=True, ids=(111, 222)))
    finally:
        mods_module.write_text_atomic = real_write

    assert writes == [str(paths.mods_state)], "only the state record changes on a no-op sync"
    assert paths.modlist.read_bytes() == modlist_before

@pytest.mark.parametrize("count", [0, 20, 40, 60])
def test_algorithmic_work_counts_scale_linearly(paths, fake_steam, make_settings, log, count):
    """Hash, copy and write work must follow closed formulas, not hidden rescans."""
    ids = tuple(range(1000, 1000 + count))
    fake_steam.workshop_files = {item: [f"mod_{item}.pak"] for item in ids}
    mods = ModManager(make_settings(), paths, fake_steam, log)
    selection = ModSelection(managed=True, ids=ids)

    counted = {"hash": 0, "copy": 0, "write": 0}
    real_hash = mods_module._hash_stable
    real_copy = mods_module._copy_with_digest
    real_write = mods_module.write_text_atomic

    def counting_hash(path):
        counted["hash"] += 1
        return real_hash(path)

    def counting_copy(source, tmp):
        counted["copy"] += 1
        return real_copy(source, tmp)

    def counting_write(path, body, mode=0o640):
        counted["write"] += 1
        return real_write(path, body, mode=mode)

    mods_module._hash_stable = counting_hash
    mods_module._copy_with_digest = counting_copy
    mods_module.write_text_atomic = counting_write
    try:
        if count == 0:
            mods.sync_with_plan(selection)
            assert counted == {"hash": 0, "copy": 0, "write": 2}, counted
            return

        mods.sync_with_plan(selection)  # cold: one scan hash and one verified copy per pak
        assert counted == {"hash": count, "copy": count, "write": 3}, counted

        counted.update(hash=0, copy=0, write=0)
        mods.sync_with_plan(selection)  # warm: scan plus target verification, no copies
        assert counted == {"hash": 2 * count, "copy": 0, "write": 1}, counted

        active = mods.active_generation()
        assert active is not None
        victim = active.directory / str(active.files[0].mod_id) / active.files[0].relative_path
        original = victim.read_bytes()
        flip_byte(victim)
        counted.update(hash=0, copy=0, write=0)
        mods.sync_with_plan(selection)  # one repaired pak, the rest reused after verification
        assert counted == {"hash": 2 * count, "copy": 1, "write": 1}, counted
        assert victim.read_bytes() == original
    finally:
        mods_module._hash_stable = real_hash
        mods_module._copy_with_digest = real_copy
        mods_module.write_text_atomic = real_write


# ---------------------------------------------------------------------------
# staging scans inside SteamClient (owned here: these are mod pipeline scans)
# ---------------------------------------------------------------------------
from cond.steam import SteamClient  # noqa: E402


def test_missing_items_counts_only_regular_pak_files(paths, make_settings, log, tmp_path):
    """Uppercase pak names count; symlinked entries never count as produced."""
    client = SteamClient(make_settings(), paths, log, binary="/bin/true")
    content = tmp_path / "stage" / "steamapps" / "workshop" / "content" / "440900"
    (content / "111").mkdir(parents=True)
    (content / "111" / "MOD.PAK").write_bytes(b"x")
    (content / "222").mkdir(parents=True)
    (content / "222" / "link.pak").symlink_to(content / "111" / "MOD.PAK")
    (content / "333").mkdir(parents=True)
    assert client._missing_items((111, 222, 333), tmp_path / "stage") == [222, 333]

def test_workshop_download_scans_missing_items_once(paths, make_settings, log, tmp_path):
    """A clean batch must not re-walk the staged tree to rediscover the same answer."""
    client = SteamClient(make_settings(), paths, log, binary="/bin/true")
    scans: list[tuple[int, ...]] = []
    real_missing = client._missing_items

    def counting(ids, install_dir):
        scans.append(tuple(ids))
        return real_missing(ids, install_dir)

    def fake_invoke(args, *, timeout, purpose):
        content = install_dir / "steamapps" / "workshop" / "content" / "440900"
        for mod_id in (111, 222):
            item = content / str(mod_id)
            item.mkdir(parents=True, exist_ok=True)
            (item / f"mod_{mod_id}.pak").write_bytes(b"pak")

    install_dir = tmp_path / "stage"
    client._missing_items = counting  # type: ignore[method-assign]
    client._invoke = fake_invoke  # type: ignore[method-assign]
    client.workshop_download((111, 222), install_dir)
    assert scans == [(111, 222)]
