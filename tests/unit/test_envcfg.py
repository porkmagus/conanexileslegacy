"""The environment contract: presence, validation, and failure modes."""

from __future__ import annotations

import pytest

from cond.envcfg import ModSelection, load_settings, parse_mod_ids
from cond.errors import ConfigError

BASE = {
    "ADMIN_PASSWORD": "admin-secret-1",
}


def env(**extra: str) -> dict[str, str]:
    values = dict(BASE)
    values.update(extra)
    return values


def test_minimal_environment_and_defaults():
    settings = load_settings(env())
    assert settings.server_name == "Conan Exiles Legacy"
    assert settings.game_port == 7777
    assert settings.query_port == 27015
    assert settings.max_players == 20
    assert settings.auto_update is True
    assert settings.backup_enabled is True
    assert settings.backup_retention == 7
    assert settings.puid == 1000 and settings.pgid == 1000
    assert settings.tz == "UTC"
    assert settings.mods.managed is False
    assert settings.server_region is None


def test_admin_password_required():
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD is required"):
        load_settings({})


def test_admin_password_rejects_placeholder_and_short_values():
    with pytest.raises(ConfigError):
        load_settings({"ADMIN_PASSWORD": "short"})
    with pytest.raises(ConfigError):
        load_settings({"ADMIN_PASSWORD": "ChangeMe"})


def test_admin_password_must_differ_from_server_password():
    with pytest.raises(ConfigError, match="differ from SERVER_PASSWORD"):
        load_settings(env(SERVER_PASSWORD="admin-secret-1"))


def test_errors_are_aggregated():
    with pytest.raises(ConfigError) as caught:
        load_settings(
            {
                "ADMIN_PASSWORD": "short",
                "MAX_PLAYERS": "0",
                "GAME_PORT": "not-a-port",
                "PVP_ENABLED": "maybe",
            }
        )
    message = caught.value.message
    assert "MAX_PLAYERS" in message
    assert "GAME_PORT" in message
    assert "PVP_ENABLED" in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_boolean_parsing(value: str, expected: bool):
    settings = load_settings(env(PVP_ENABLED=value))
    assert settings.pvp_enabled is expected


def test_invalid_boolean_is_an_error_not_a_default():
    with pytest.raises(ConfigError, match="PVP_ENABLED"):
        load_settings(env(PVP_ENABLED="enabled"))


def test_mod_ids_unset_vs_empty_vs_list():
    assert load_settings(env()).mods == ModSelection(managed=False)
    assert load_settings(env(MOD_IDS="")).mods == ModSelection(managed=True, ids=())
    assert load_settings(env(MOD_IDS=" 111 , 222 ")).mods == ModSelection(managed=True, ids=(111, 222))


def test_mod_ids_reject_duplicates_non_numeric_and_empty_entries():
    with pytest.raises(ConfigError, match="more than once"):
        parse_mod_ids("111,111")
    with pytest.raises(ConfigError, match="not a numeric"):
        parse_mod_ids("111,abc")
    with pytest.raises(ConfigError, match="empty entry"):
        parse_mod_ids("111,,222")
    with pytest.raises(ConfigError):
        parse_mod_ids("0")


def test_mod_ids_preserve_declared_order():
    selection = parse_mod_ids("333,111,222")
    assert selection.ids == (333, 111, 222)


def test_pinger_port_is_derived_and_validated():
    assert load_settings(env(GAME_PORT="7800")).pinger_port == 7801
    assert load_settings(env(GAME_PORT="7800", PINGER_PORT="7801")).pinger_port == 7801
    with pytest.raises(ConfigError, match=r"PINGER_PORT must be GAME_PORT\+1"):
        load_settings(env(GAME_PORT="7800", PINGER_PORT="7778"))


def test_ports_must_not_collide_with_the_pinger():
    with pytest.raises(ConfigError, match="pinger"):
        load_settings(env(GAME_PORT="7800", QUERY_PORT="7801"))
    with pytest.raises(ConfigError, match="differ"):
        load_settings(env(GAME_PORT="7800", QUERY_PORT="7800"))


def test_rcon_requires_its_own_password():
    with pytest.raises(ConfigError, match="RCON_PASSWORD is required"):
        load_settings(env(RCON_ENABLED="true"))
    with pytest.raises(ConfigError, match="differ from ADMIN_PASSWORD"):
        load_settings(env(RCON_ENABLED="true", RCON_PASSWORD="admin-secret-1"))
    settings = load_settings(env(RCON_ENABLED="true", RCON_PASSWORD="rcon-secret-9"))
    assert settings.rcon_enabled is True


def test_timezone_is_validated():
    with pytest.raises(ConfigError, match="TZ"):
        load_settings(env(TZ="Mars/Olympus"))
    assert load_settings(env(TZ="America/Chicago")).tz == "America/Chicago"


def test_instance_name_cannot_escape_the_game_dir():
    with pytest.raises(ConfigError, match="INSTANCENAME"):
        load_settings(env(CONANEXILES_INSTANCENAME="../../etc"))
    assert load_settings(env(CONANEXILES_INSTANCENAME="exiles0")).instance == "exiles0"


def test_multipliers_are_bounded_and_finite():
    with pytest.raises(ConfigError):
        load_settings(env(XP_MULTIPLIER="nan"))
    with pytest.raises(ConfigError):
        load_settings(env(XP_MULTIPLIER="0"))
    assert load_settings(env(XP_MULTIPLIER="2.5")).xp_multiplier == 2.5


def test_crafting_cost_alias_is_accepted():
    settings = load_settings(env(CRAFTING_COST_MULTIPLIER="0.5"))
    assert settings.crafting_multiplier == 0.5


def test_presence_tracks_empty_values():
    settings = load_settings(env(SERVER_PASSWORD=""))
    assert settings.is_set("SERVER_PASSWORD") is True
    assert settings.is_set("SERVER_NAME") is False
