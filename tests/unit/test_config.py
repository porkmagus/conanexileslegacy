"""Configuration mapping: precedence, preservation and secret hygiene."""

from __future__ import annotations

import pytest
from conftest import read_log

from cond.config import Configurator
from cond.envcfg import load_settings
from cond.errors import ConfigError
from cond.paths import Paths


def settings_for(**extra: str):
    return load_settings({"ADMIN_PASSWORD": "admin-secret-1", **extra})


def apply(paths: Paths, log, env: dict[str, str]):
    settings = load_settings({"ADMIN_PASSWORD": "admin-secret-1", **env})
    return Configurator(settings, paths, log, env=env).apply()


def read(paths: Paths, name: str) -> str:
    return (paths.config_dir / f"{name}.ini").read_text(encoding="utf-8")


def test_fresh_install_writes_a_minimal_baseline(paths: Paths, log):
    result = apply(paths, log, {})
    assert result.first_install is True
    text = read(paths, "ServerSettings")
    assert "[ServerSettings]" in text
    assert "AdminPassword=admin-secret-1" in text
    assert "PVPEnabled=False" in text
    # No speculative gameplay defaults baked into the image.
    assert "HarvestAmountMultiplier" not in text
    assert len([line for line in text.splitlines() if "=" in line]) == 2


def test_convenience_variables_land_in_the_documented_sections(paths: Paths, log):
    env = {
        "SERVER_NAME": "My Legacy",
        "SERVER_PASSWORD": "join-pass",
        "ADMIN_PASSWORD": "admin-secret-1",
        "MAX_PLAYERS": "40",
        "GAME_PORT": "7800",
        "QUERY_PORT": "27016",
        "PVP_ENABLED": "true",
        "DROP_ON_DEATH": "false",
        "XP_MULTIPLIER": "2.5",
        "HARVEST_MULTIPLIER": "3",
        "CRAFTING_MULTIPLIER": "0.5",
        "SERVER_REGION": "1",
        "RCON_ENABLED": "true",
        "RCON_PASSWORD": "rcon-secret-9",
    }
    apply(paths, log, env)
    engine = read(paths, "Engine")
    server = read(paths, "ServerSettings")
    game = read(paths, "Game")
    assert "ServerName=My Legacy" in engine
    assert "[OnlineSubsystemSteam]" in engine
    assert "ServerQueryPort=27016" in engine
    assert "Port=7800" in engine
    assert "[/Script/Engine.GameSession]" in engine
    assert "MaxPlayers=40" in engine
    assert "PVPEnabled=True" in server
    assert "DropEquipmentOnDeath=False" in server
    assert "PlayerXPRateMultiplier=2.500000" in server
    assert "HarvestAmountMultiplier=3.000000" in server
    assert "CraftingCostMultiplier=0.500000" in server
    assert "serverRegion=1" in server
    assert "RconEnabled=1" in game
    assert "RconPassword=rcon-secret-9" in game


def test_absent_variables_do_not_touch_existing_files(paths: Paths, log):
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    original = "; hand written\n[ServerSettings]\nAdminPassword=old\nCustomKey=keep-me\nPVPEnabled=False\n"
    (paths.config_dir / "ServerSettings.ini").write_text(original, encoding="utf-8")
    apply(paths, log, {"ADMIN_PASSWORD": "admin-secret-1"})
    text = read(paths, "ServerSettings")
    assert "CustomKey=keep-me" in text
    assert "; hand written" in text
    assert "AdminPassword=admin-secret-1" in text
    assert "PVPEnabled=False" in text


def test_advanced_override_beats_a_convenience_variable(paths: Paths, log):
    apply(
        paths,
        log,
        {
            "PVP_ENABLED": "true",
            "CONANEXILES_ServerSettings_ServerSettings_PVPEnabled": "False",
        },
    )
    assert "PVPEnabled=False" in read(paths, "ServerSettings")


def test_conflicting_admin_password_is_rejected(paths: Paths, log):
    with pytest.raises(ConfigError, match="conflicts with ADMIN_PASSWORD"):
        apply(paths, log, {"CONANEXILES_ServerSettings_ServerSettings_AdminPassword": "something-else"})


def test_unknown_ini_file_name_is_ignored_with_a_warning(paths: Paths, log):
    result = apply(paths, log, {"CONANEXILES_NotARealFile_ServerSettings_Key": "1"})
    assert any("not a supported INI file name" in warning for warning in result.warnings)
    assert not (paths.config_dir / "NotARealFile.ini").exists()


def test_apply_is_idempotent(paths: Paths, log):
    env = {
        "SERVER_NAME": "Idem",
        "MAX_PLAYERS": "30",
        "PVP_ENABLED": "true",
        "CONANEXILES_ServerSettings_ServerSettings_ClanMaxSize": "12",
    }
    first = apply(paths, log, env)
    assert first.changes
    second = apply(paths, log, env)
    assert second.changes == []


def test_existing_ini_port_is_used_when_the_variable_is_absent(paths: Paths, log):
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "Engine.ini").write_text("[URL]\nPort=7780\n", encoding="utf-8")
    result = apply(paths, log, {})
    assert result.game_port == 7780
    assert any("Port=7780" in warning for warning in result.warnings)


def test_secrets_never_reach_the_log(paths: Paths, log):
    apply(paths, log, {"SERVER_PASSWORD": "join-secret-2"})
    output = read_log(log)
    assert "admin-secret-1" not in output
    assert "join-secret-2" not in output
    assert "***" in output


def test_newlines_in_overrides_are_rejected(paths: Paths, log):
    with pytest.raises(ConfigError, match="newlines"):
        apply(paths, log, {"CONANEXILES_ServerSettings_ServerSettings_MaxNudity": "1\nBad=2"})


def test_instance_name_places_config_under_the_userdir(paths: Paths, log):
    env = {"CONANEXILES_INSTANCENAME": "exiles0", "SERVER_NAME": "Instance"}
    settings = load_settings({"ADMIN_PASSWORD": "admin-secret-1", **env})
    scoped = Paths(root=paths.root, wine=paths.wine, backups=paths.backups, run=paths.run, instance="exiles0")
    Configurator(settings, scoped, log, env=env).apply()
    expected = paths.game_dir / "exiles0" / "Saved" / "Config" / "WindowsServer" / "Engine.ini"
    assert expected.is_file()
    assert "ServerName=Instance" in expected.read_text()
