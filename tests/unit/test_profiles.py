"""Profiles, config validation, diff and the wizard."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from cond import cli
from cond.config import CONVENIENCE, Configurator
from cond.envcfg import Settings, load_settings
from cond.errors import ConanError, ConfigError
from cond.log import Logger
from cond.paths import Paths
from cond.profiles import PROFILE_NAMES, get


def _paths(tmp_path: Path) -> Paths:
    resolved = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    resolved.ensure()
    resolved.backups.mkdir(parents=True, exist_ok=True)
    return resolved


def _settings(**overrides) -> Settings:
    base = {"admin_password": "admin-secret-1"}
    base.update(overrides)
    return Settings(**base)


def _log() -> Logger:
    import io

    return Logger("debug", stream=io.StringIO())


def _write_ini(paths: Paths, body: str) -> Path:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    path = paths.config_dir / "ServerSettings.ini"
    path.write_text(body, encoding="utf-8")
    return path


def test_profiles_only_use_documented_keys() -> None:
    documented = {mapping.key for mapping in CONVENIENCE}
    for name in PROFILE_NAMES:
        profile = get(name)
        assert {item.key for item in profile.settings} <= documented, name


def test_profiles_are_versioned_and_named() -> None:
    assert get("pvp").name == "pvp"
    assert get("PVP").name == "pvp"
    with pytest.raises(KeyError):
        get("not-a-profile")
    pvp = {item.key: item.value for item in get("pvp").settings}
    assert pvp["PVPEnabled"] == "True"
    assert get("custom").settings == ()


def test_profile_seeds_missing_keys_only(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_ini(paths, "[ServerSettings]\nPVPEnabled=False\nUnknownKey=keep\n")
    result = Configurator(_settings(profile="pvp"), paths, _log()).apply()

    document = (paths.config_dir / "ServerSettings.ini").read_text(encoding="utf-8")
    assert "PVPEnabled=False" in document, "an existing key must not be rewritten on a normal start"
    assert "HarvestAmountMultiplier=1.000000" in document
    assert "UnknownKey=keep" in document
    assert "PVPEnabled (already present)" in result.profile_skipped
    assert "HarvestAmountMultiplier" in result.profile_keys


def test_explicit_variable_beats_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_ini(paths, "[ServerSettings]\n")
    settings = _settings(profile="pvp", present=frozenset({"PVP_ENABLED"}), pvp_enabled=False)
    Configurator(settings, paths, _log()).apply()
    document = (paths.config_dir / "ServerSettings.ini").read_text(encoding="utf-8")
    assert "PVPEnabled=False" in document
    assert "PVPEnabled=True" not in document


def test_advanced_override_beats_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_ini(paths, "[ServerSettings]\n")
    env = {"CONANEXILES_ServerSettings_ServerSettings_PVPEnabled": "False"}
    Configurator(_settings(profile="pvp"), paths, _log(), env=env).apply()
    document = (paths.config_dir / "ServerSettings.ini").read_text(encoding="utf-8")
    assert "PVPEnabled=False" in document


def test_explicit_profile_apply_overwrites_and_preview_does_not(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    ini = _write_ini(paths, "[ServerSettings]\nPVPEnabled=False\n")
    before = ini.read_bytes()

    preview = Configurator(_settings(), paths, _log(), profile="pvp", overwrite_profile=True).preview()
    assert ini.read_bytes() == before, "preview must never write"
    assert any(entry["key"] == "PVPEnabled" for entry in preview.details)

    Configurator(_settings(), paths, _log(), profile="pvp", overwrite_profile=True).apply()
    document = ini.read_text(encoding="utf-8")
    assert "PVPEnabled=True" in document


def test_diff_masks_secrets_and_reports_before_after(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_ini(paths, "[ServerSettings]\nAdminPassword=old-secret-1\nPVPEnabled=False\n")
    details = Configurator(
        _settings(admin_password="new-secret-2", present=frozenset({"ADMIN_PASSWORD"})),
        paths,
        _log(),
        env={"CONANEXILES_ServerSettings_ServerSettings_PVPEnabled": "False"},
    ).preview().details
    masked = [cli._mask_detail(entry) for entry in details]
    assert any(entry["secret"] and entry["after"] == "***" for entry in masked)
    assert all(entry["after"] != "new-secret-2" for entry in masked)


def test_envcfg_validates_the_profile_name() -> None:
    settings = load_settings({"ADMIN_PASSWORD": "admin-secret-1", "SERVER_PROFILE": "PVE-Casual"})
    assert settings.profile == "pve-casual"
    with pytest.raises(ConfigError, match="SERVER_PROFILE must be one of"):
        load_settings({"ADMIN_PASSWORD": "admin-secret-1", "SERVER_PROFILE": "survival"})


def test_config_wizard_writes_a_reviewable_env_file(tmp_path: Path) -> None:
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps(
            {
                "SERVER_NAME": "Sean's Server",
                "ADMIN_PASSWORD": "admin-secret-1",
                "MAX_PLAYERS": 30,
                "SERVER_PROFILE": "pve-casual",
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "conan.env"
    assert cli.main(["config", "wizard", "--answers", str(answers), "--output", str(output), "--json"]) == 0
    body = output.read_text(encoding="utf-8")
    assert 'SERVER_NAME="Sean\'s Server"' in body
    assert "ADMIN_PASSWORD=" in body and "admin-secret-1" in body
    assert "SERVER_PROFILE=pve-casual" in body
    assert "MAX_PLAYERS=30" in body
    assert stat.S_IMODE(output.stat().st_mode) == 0o600

    # Never overwrite silently.
    assert cli.main(["config", "wizard", "--answers", str(answers), "--output", str(output)]) == 1


def test_config_wizard_rejects_unknown_and_unsafe_values(tmp_path: Path, capsys) -> None:
    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({"ADMIN_PASSWORD": "admin-secret-1", "WINE_PREFIX": "/x"}), encoding="utf-8")
    assert cli.main(["config", "wizard", "--answers", str(unknown), "--output", str(tmp_path / "a.env")]) == 1
    assert "unsupported variables" in capsys.readouterr().err

    dollar = tmp_path / "dollar.json"
    dollar.write_text(json.dumps({"ADMIN_PASSWORD": "admin-secret-1", "SERVER_NAME": "cost$5"}), encoding="utf-8")
    assert cli.main(["config", "wizard", "--answers", str(dollar), "--output", str(tmp_path / "b.env")]) == 1
    assert "must not contain '$'" in capsys.readouterr().err


def test_config_wizard_requires_a_tty_without_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["config", "wizard", "--output", str(tmp_path / "c.env")]) == 1
    assert "needs a terminal" in capsys.readouterr().err


def test_config_validate_detects_structural_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    _write_ini(
        paths,
        "[ServerSettings]\nPVPEnabled=False\nPVPEnabled=True\n=orphan\n[Broken\n",
    )
    monkeypatch.setenv("CONAND_ROOT", str(paths.root))
    monkeypatch.setenv("CONAND_WINE", str(paths.wine))
    monkeypatch.setenv("CONAND_BACKUPS", str(paths.backups))
    monkeypatch.setenv("CONAND_RUN", str(paths.run))
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    assert cli.main(["config", "validate", "--json"]) == 1


def test_config_diff_exit_codes_and_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    paths = _paths(tmp_path)
    _write_ini(paths, "[ServerSettings]\nPVPEnabled=False\n")
    monkeypatch.setenv("CONAND_ROOT", str(paths.root))
    monkeypatch.setenv("CONAND_WINE", str(paths.wine))
    monkeypatch.setenv("CONAND_BACKUPS", str(paths.backups))
    monkeypatch.setenv("CONAND_RUN", str(paths.run))
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv("SERVER_NAME", "Renamed")

    assert cli.main(["config", "diff", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] >= 1
    assert any(entry["key"] == "ServerName" for entry in payload["changes"])


def test_env_file_quote_rules() -> None:
    assert cli._dotenv_line("A", "plain") == "A=plain"
    assert cli._dotenv_line("A", "two words") == 'A="two words"'
    assert cli._dotenv_line("A", 'say "hi"') == 'A="say \\"hi\\""'
    with pytest.raises(ConanError):
        cli._dotenv_line("A", "line\nbreak")


def test_custom_profile_changes_nothing(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    ini = _write_ini(paths, "[ServerSettings]\nPVPEnabled=False\n")
    before = ini.read_bytes()
    result = Configurator(_settings(profile="custom"), paths, _log()).apply()
    assert result.profile == "custom"
    assert result.profile_keys == []
    assert ini.read_bytes() == before
    _ = os
