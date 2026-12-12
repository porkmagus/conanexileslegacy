"""Portability: layout discovery, bundles and transactional imports."""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest
from conftest import snapshot

from cond import cli
from cond.envcfg import Settings
from cond.errors import ConanError, RestoreError
from cond.log import Logger
from cond.paths import Paths
from cond.portable import (
    export_bundle,
    extract_archive,
    find_layouts,
    import_source,
    inspect_bundle,
    inspect_source,
    parse_modlist,
    plan_import,
    rewrite_modlist,
)


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------
def _world(saved: Path, rows: tuple[str, ...] = ("alpha",)) -> Path:
    saved.mkdir(parents=True, exist_ok=True)
    database = saved / "game.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS player (name TEXT)")
        connection.execute("DELETE FROM player")
        connection.executemany("INSERT INTO player (name) VALUES (?)", [(row,) for row in rows])
        connection.commit()
    finally:
        connection.close()
    return database


def _config(saved: Path, *, newline: str = "\n") -> Path:
    directory = saved / "Config" / "WindowsServer"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ServerSettings.ini"
    body = newline.join(
        [
            "; hand-written comment",
            "[ServerSettings]",
            "AdminPassword=topsecret",
            "PVPEnabled=False",
            "ServerName=Café Ünïcode",
            "UnknownOperatorKey=keep-me",
            "",
        ]
    )
    path.write_text(body, encoding="utf-8", newline="")
    return path


def _appmanifest(base: Path, *, branch: str = "conan-exiles-legacy", build: str = "987654") -> Path:
    directory = base / "steamapps"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "appmanifest_443030.acf"
    path.write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"443030"\n\t"buildid"\t\t"{build}"\n\t"branch"\t\t"{branch}"\n}}\n',
        encoding="utf-8",
    )
    return path


def _modlist(base: Path, ids: tuple[int, ...] = (111, 222)) -> Path:
    directory = base / "Mods"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "modlist.txt"
    lines = [f"Z:\\srv\\440900\\{mod_id}\\mod_{mod_id}.pak" for mod_id in ids]
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def _source(root: Path, layout: str = "conand", *, branch: str = "conan-exiles-legacy") -> Path:
    bases = {
        "conand": root / "ConanSandbox",
        "windows-dsl": root / "ConanExilesDedicatedServer" / "ConanSandbox",
        "linuxgsm": root / "serverfiles" / "ConanSandbox",
    }
    base = bases[layout]
    saved = base / "Saved"
    _world(saved, ("from-source",))
    _config(saved)
    _modlist(base)
    _appmanifest(base, branch=branch)
    return base


def _paths(tmp_path: Path, name: str) -> Paths:
    resolved = Paths(
        root=tmp_path / name / "conanexiles",
        wine=tmp_path / name / "wine",
        backups=tmp_path / name / "backups",
        run=tmp_path / name / "run",
    )
    resolved.ensure()
    resolved.wine.mkdir(parents=True, exist_ok=True)
    resolved.backups.mkdir(parents=True, exist_ok=True)
    return resolved


def _settings() -> Settings:
    return Settings(admin_password="admin-secret-1", backup_enabled=False)


def _rows(database: Path) -> list[str]:
    connection = sqlite3.connect(database)
    try:
        return [row[0] for row in connection.execute("SELECT name FROM player ORDER BY name")]
    finally:
        connection.close()


# --------------------------------------------------------------------------
# modlist parsing and rewriting
# --------------------------------------------------------------------------
def test_parse_modlist_accepts_windows_unix_and_bare_names() -> None:
    text = (
        "Z:\\srv\\conan\\440900\\111\\first.pak\r\n"
        "Z:/srv/conan/440900/222/second.pak\n"
        "333.pak\n"
        "\n"
        "; comment\n"
    )
    ids, warnings = parse_modlist(text)
    assert ids == (111, 222, 333)
    assert warnings == []


def test_parse_modlist_deduplicates_and_reports_unparseable_entries() -> None:
    ids, warnings = parse_modlist("440900/111/a.pak\n111\nnot-a-mod.pak\n")
    assert ids == (111,)
    assert warnings and "not-a-mod.pak" in warnings[0]


def test_rewrite_modlist_rewrites_known_generations_and_keeps_foreign_paths(paths: Paths) -> None:
    text = (
        f"Z:{paths.gens_dir}/abc123/111/a.pak\n"
        "Z:\\oldhost\\ConanSandbox\\Mods\\manual.pak\n"
        "4242\n"
    )
    rewritten, warnings = rewrite_modlist(text, paths)
    assert f"Z:{paths.gens_dir / 'abc123' / '111' / 'a.pak'}" in rewritten
    assert "Z:\\oldhost\\ConanSandbox\\Mods\\manual.pak" in rewritten
    assert warnings and "oldhost" in warnings[0]
    assert rewritten.endswith("4242\n")


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------
@pytest.mark.parametrize("layout", ["conand", "windows-dsl", "linuxgsm"])
def test_find_layouts_recognises_supported_shapes(tmp_path: Path, layout: str) -> None:
    root = tmp_path / "source"
    _source(root, layout)
    layouts = find_layouts(root)
    assert len(layouts) == 1
    found = layouts[0]
    assert found.evidence == "appmanifest"
    assert found.build == "987654"
    assert found.mod_ids == (111, 222)
    assert [path.name for path in found.databases] == ["game.db"]
    assert found.config_dir is not None and found.config_dir.name == "WindowsServer"


def test_find_layouts_refuses_ambiguous_trees(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _source(root, "conand")
    _source(root, "linuxgsm")
    layouts = find_layouts(root)
    assert len(layouts) == 2
    with pytest.raises(ConanError, match="candidate Saved trees"):
        plan_import(root, _paths(tmp_path, "target"))


def test_inspect_source_does_not_write(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _source(root, "windows-dsl")
    before = snapshot(root)
    payload = inspect_source(root)
    assert payload["kind"] == "directory"
    assert payload["files"] == 3
    assert payload["world"] == ["game.db"]
    assert payload["mod_ids"] == [111, 222]
    assert snapshot(root) == before


def test_inspect_source_rejects_non_conan_trees(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    with pytest.raises(ConanError, match="no Conan Exiles Saved tree"):
        inspect_source(root)


def test_plan_reports_conflicts_and_absolute_paths_without_writing(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _source(root, "conand")
    config = root / "ConanSandbox" / "Saved" / "Config" / "WindowsServer" / "ServerSettings.ini"
    config.write_text(
        config.read_text(encoding="utf-8") + "[URL]\nMap=C:/servers/conan/ConanSandbox/Maps/World\n",
        encoding="utf-8",
    )
    target = _paths(tmp_path, "target")
    _world(target.saved_dir, ("existing",))
    before = snapshot(tmp_path)

    payload = plan_import(root, target)

    assert payload["conflicts"]
    assert any("C:/servers" in item for item in payload["absolute_paths"])
    assert payload["requires_confirmation"] is True
    assert snapshot(tmp_path) == before


# --------------------------------------------------------------------------
# import
# --------------------------------------------------------------------------
def test_import_copies_world_config_and_rewrites_modlist(tmp_path: Path) -> None:
    root = tmp_path / "source"
    base = _source(root, "conand")
    (base / "Mods" / "modlist.txt").write_text(
        "Z:\\old\\ConanSandbox\\.conand\\mods\\gens\\abc123\\111\\a.pak\n", encoding="utf-8"
    )
    target = _paths(tmp_path, "target")
    result = import_source(root, _settings(), target, Logger("debug", stream=io.StringIO()), apply=True)

    assert result.applied is True
    assert _rows(target.saved_dir / "game.db") == ["from-source"]
    config = (target.config_dir / "ServerSettings.ini").read_text(encoding="utf-8")
    assert "UnknownOperatorKey=keep-me" in config
    assert "Café Ünïcode" in config
    modlist = target.modlist.read_text(encoding="utf-8")
    assert modlist.startswith(f"Z:{target.gens_dir / 'abc123' / '111' / 'a.pak'}")
    assert result.safety_archive is None


def test_import_creates_a_safety_archive_and_requires_evidence(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _source(root, "conand")
    target = _paths(tmp_path, "target")
    _world(target.saved_dir, ("keep-me",))
    result = import_source(root, _settings(), target, Logger("error", stream=io.StringIO()), apply=True)
    assert result.safety_archive is not None
    assert Path(result.safety_archive).is_file()
    assert _rows(target.saved_dir / "game.db") == ["from-source"]

    unknown = tmp_path / "unknown"
    saved = unknown / "ConanSandbox" / "Saved"
    _world(saved)
    with pytest.raises(ConanError, match="does not prove"):
        import_source(unknown, _settings(), target, Logger("error", stream=io.StringIO()), apply=True)
    # The explicit attestation is the documented override.
    result = import_source(
        unknown,
        _settings(),
        target,
        Logger("error", stream=io.StringIO()),
        apply=True,
        attest_legacy=True,
    )
    assert result.applied is True


def test_import_refuses_a_non_legacy_branch(tmp_path: Path) -> None:
    root = tmp_path / "source"
    _source(root, "conand", branch="public")
    target = _paths(tmp_path, "target")
    with pytest.raises(ConanError, match="not 'conan-exiles-legacy'"):
        import_source(root, _settings(), target, Logger("error", stream=io.StringIO()), apply=True)


def test_failed_import_rolls_back_to_the_previous_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "source"
    _source(root, "conand")
    target = _paths(tmp_path, "target")
    _world(target.saved_dir, ("original",))
    _config(target.saved_dir)
    original = _rows(target.saved_dir / "game.db")

    from cond import portable

    real = portable._install_file
    calls = {"n": 0}

    def fail_second(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(*args, **kwargs)
        raise OSError("simulated disk failure")

    monkeypatch.setattr(portable, "_install_file", fail_second)
    with pytest.raises(OSError):
        import_source(root, _settings(), target, Logger("error", stream=io.StringIO()), apply=True)

    assert _rows(target.saved_dir / "game.db") == original
    assert not (target.state_dir / "portable-import.json").exists()


# --------------------------------------------------------------------------
# archives
# --------------------------------------------------------------------------
def _tar(path: Path, members: dict[str, bytes], *, symlink: str | None = None) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        if symlink:
            link = tarfile.TarInfo(symlink)
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            archive.addfile(link)
    return path


@pytest.mark.parametrize(
    "members",
    [
        {"../escape.txt": b"x"},
        {"/absolute.txt": b"x"},
    ],
)
def test_extract_rejects_traversal_and_absolute_paths(tmp_path: Path, members: dict[str, bytes]) -> None:
    archive = _tar(tmp_path / "evil.tar.gz", members)
    with pytest.raises(RestoreError):
        extract_archive(archive, tmp_path / "out")


def test_extract_rejects_links_and_case_collisions(tmp_path: Path) -> None:
    with pytest.raises(RestoreError, match="link"):
        extract_archive(_tar(tmp_path / "link.tar.gz", {"a": b"x"}, symlink="evil"), tmp_path / "out")
    with pytest.raises(RestoreError, match="duplicate"):
        extract_archive(
            _tar(tmp_path / "dup.tar.gz", {"Saved/game.db": b"x", "saved/GAME.DB": b"y"}),
            tmp_path / "out2",
        )


def test_extract_enforces_the_member_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cond import portable

    monkeypatch.setattr(portable, "MAX_MEMBERS", 2)
    archive = _tar(tmp_path / "many.tar.gz", {f"f{i}": b"x" for i in range(4)})
    with pytest.raises(RestoreError, match="more than 2"):
        extract_archive(archive, tmp_path / "out")


# --------------------------------------------------------------------------
# bundles
# --------------------------------------------------------------------------
def _export(paths: Paths, output: Path, **kwargs) -> dict:
    return export_bundle(_settings(), paths, Logger("debug", stream=io.StringIO()), output, **kwargs)


def test_bundle_round_trip_restores_world_and_redacts_secrets(tmp_path: Path) -> None:
    source = _paths(tmp_path, "source")
    _world(source.saved_dir, ("bundled",))
    _config(source.saved_dir)
    (source.mods_dir).mkdir(parents=True, exist_ok=True)
    (source.modlist).write_text("4242\n", encoding="utf-8")

    archive = tmp_path / "out" / "bundle.tar.gz"
    payload = _export(source, archive, include_secrets=False)

    assert payload["encrypted"] is False
    assert payload["omitted_keys"] == ["ServerSettings.ini [ServerSettings] AdminPassword"]
    inspected = inspect_bundle(archive)
    assert inspected["secrets_included"] is False
    assert inspected["files"] == 3

    target = _paths(tmp_path, "target")
    result = import_source(archive, _settings(), target, Logger("debug", stream=io.StringIO()), apply=True)
    assert result.applied is True
    assert _rows(target.saved_dir / "game.db") == ["bundled"]
    config = (target.config_dir / "ServerSettings.ini").read_text(encoding="utf-8")
    assert "AdminPassword=\n" in config
    assert "UnknownOperatorKey=keep-me" in config


def test_bundle_export_with_secrets_requires_encryption(tmp_path: Path) -> None:
    source = _paths(tmp_path, "source")
    _world(source.saved_dir)
    _config(source.saved_dir)
    with pytest.raises(ConanError, match="encrypt-recipient"):
        _export(source, tmp_path / "bundle.tar.gz", include_secrets=True)


def test_bundle_exports_and_restores_mod_paks(tmp_path: Path) -> None:
    import hashlib

    from cond.mods import ModFile, generation_id_for

    source = _paths(tmp_path, "source")
    _world(source.saved_dir)
    pak_bytes = b"pak-bytes"
    digest = hashlib.sha256(pak_bytes).hexdigest()
    generation_id = generation_id_for((ModFile(mod_id=111, relative_path="mod.pak", sha256=digest, size=len(pak_bytes)),))
    generation_dir = source.gens_dir / generation_id
    pak = generation_dir / "111" / "mod.pak"
    pak.parent.mkdir(parents=True, exist_ok=True)
    pak.write_bytes(pak_bytes)
    manifest = {
        "schema": 1,
        "generation": generation_id,
        "ids": [111],
        "files": [{"id": 111, "path": "mod.pak", "sha256": digest, "size": len(pak_bytes)}],
    }
    (generation_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    source.mods_dir.mkdir(parents=True, exist_ok=True)
    source.modlist.write_text(f"Z:{pak}\n", encoding="utf-8")

    archive = tmp_path / "bundle.tar.gz"
    _export(source, archive, include_mod_paks=True)

    target = _paths(tmp_path, "target")
    result = import_source(archive, _settings(), target, Logger("debug", stream=io.StringIO()), apply=True)

    assert result.mods_restored == [generation_id]
    restored = target.gens_dir / generation_id / "111" / "mod.pak"
    assert restored.read_bytes() == pak_bytes
    assert target.modlist.read_text(encoding="utf-8") == f"Z:{restored}\n"


def test_bundle_inspect_rejects_missing_files(tmp_path: Path) -> None:
    source = _paths(tmp_path, "source")
    _world(source.saved_dir)
    archive = tmp_path / "bundle.tar.gz"
    _export(source, archive)
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(archive, "r:gz") as original, tarfile.open(tampered, "w:gz") as copy:
        for member in original.getmembers():
            if member.name == "Saved/game.db":
                continue
            handle = original.extractfile(member)
            copy.addfile(member, handle)
    with pytest.raises((ConanError, KeyError)):
        inspect_bundle(tampered)


# --------------------------------------------------------------------------
# CLI surface
# --------------------------------------------------------------------------
def test_cli_migrate_inspect_prints_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "source"
    _source(root, "conand")
    assert cli.main(["migrate", "inspect", str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["layouts"][0]["mod_ids"] == [111, 222]
