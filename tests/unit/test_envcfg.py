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


# ---------------------------------------------------------------------------
# v1.1: Workshop collections, schedules, notifications
# ---------------------------------------------------------------------------
def test_mod_selection_matrix():
    preserved = load_settings(env())
    assert preserved.mods.managed is False and preserved.mods.source == "manual"

    empty = load_settings(env(MOD_IDS=""))
    assert empty.mods.managed is True and empty.mods.ids == () and empty.mods.empty is True

    explicit = load_settings(env(MOD_IDS="222,111"))
    assert explicit.mods.ids == (222, 111) and explicit.mods.collection_id is None

    collection = load_settings(env(MOD_COLLECTION_ID="3051482503"))
    assert collection.mods.managed is True
    assert collection.mods.source == "collection"
    assert collection.mods.collection_id == 3051482503
    assert collection.mods.ids == ()


def test_both_mod_sources_are_rejected_even_when_mod_ids_is_empty():
    with pytest.raises(ConfigError, match="mutually exclusive"):
        load_settings(env(MOD_IDS="", MOD_COLLECTION_ID="3051482503"))
    with pytest.raises(ConfigError, match="mutually exclusive"):
        load_settings(env(MOD_IDS="111", MOD_COLLECTION_ID="3051482503"))


def test_empty_collection_variable_is_unset_with_a_warning():
    settings = load_settings(env(MOD_COLLECTION_ID="  "))
    assert settings.mods.managed is False
    assert any("MOD_COLLECTION_ID is empty" in warning for warning in settings.warnings)


def test_invalid_collection_id_is_rejected():
    with pytest.raises(ConfigError, match="MOD_COLLECTION_ID"):
        load_settings(env(MOD_COLLECTION_ID="not-a-number"))
    with pytest.raises(ConfigError, match="MOD_COLLECTION_ID"):
        load_settings(env(MOD_COLLECTION_ID="0"))


def test_legacy_mods_alias_is_honoured_only_without_mod_ids():
    settings = load_settings(env(CONANEXILES_MODS="111,222"))
    assert settings.mods.ids == (111, 222)
    with_alias = load_settings(env(MOD_IDS="333", CONANEXILES_MODS="111"))
    assert with_alias.mods.ids == (333,)
    assert any("CONANEXILES_MODS is ignored" in warning for warning in with_alias.warnings)


def test_mod_policy_flags_and_interval():
    settings = load_settings(
        env(MOD_ALLOW_EMPTY="true", MOD_SKIP_UNAVAILABLE="yes", MOD_CHECK_INTERVAL="900")
    )
    assert settings.mod_allow_empty is True
    assert settings.mod_skip_unavailable is True
    assert settings.mods_check_interval == 900
    assert load_settings(env()).mods_check_interval is None
    with pytest.raises(ConfigError, match="MOD_CHECK_INTERVAL"):
        load_settings(env(MOD_CHECK_INTERVAL="30"))  # below the floor


def test_restart_schedule_and_days_are_validated():
    settings = load_settings(env(RESTART_SCHEDULE="18:00,06:30", RESTART_DAYS="mon,wed,7"))
    assert [moment.strftime("%H:%M") for moment in settings.restart_schedule] == ["06:30", "18:00"]
    assert settings.restart_days == (1, 3, 7)
    assert load_settings(env(RESTART_SCHEDULE="")).restart_schedule == ()
    with pytest.raises(ConfigError, match="RESTART_SCHEDULE"):
        load_settings(env(RESTART_SCHEDULE="25:00"))
    with pytest.raises(ConfigError, match="RESTART_DAYS"):
        load_settings(env(RESTART_SCHEDULE="06:00", RESTART_DAYS="someday"))


def test_restart_days_without_a_schedule_warns_but_is_valid():
    settings = load_settings(env(RESTART_DAYS="mon"))
    assert settings.restart_days == (1,)
    assert any("RESTART_DAYS has no effect" in warning for warning in settings.warnings)


def test_warn_minutes_must_be_descending_and_nonempty_entries_rejected():
    settings = load_settings(env(MAINTENANCE_WARN_MINUTES="10,2"))
    assert settings.maintenance_warn_minutes == (10, 2)
    assert load_settings(env(MAINTENANCE_WARN_MINUTES="")).maintenance_warn_minutes == ()
    with pytest.raises(ConfigError, match="MAINTENANCE_WARN_MINUTES"):
        load_settings(env(MAINTENANCE_WARN_MINUTES="5,15"))
    with pytest.raises(ConfigError, match="MAINTENANCE_WARN_MINUTES"):
        load_settings(env(MAINTENANCE_WARN_MINUTES="15,15"))


def test_player_policy_and_deferral_bounds():
    settings = load_settings(
        env(
            MAINTENANCE_PLAYER_POLICY="EMPTY",
            MAINTENANCE_MAX_DEFER_SECONDS="0",
            MAINTENANCE_FORCE_AFTER_DEFER="false",
        )
    )
    assert settings.maintenance_player_policy == "empty"
    assert settings.maintenance_max_defer_seconds == 0
    with pytest.raises(ConfigError, match="MAINTENANCE_PLAYER_POLICY"):
        load_settings(env(MAINTENANCE_PLAYER_POLICY="later"))


def test_force_after_defer_without_empty_policy_warns():
    settings = load_settings(env(MAINTENANCE_FORCE_AFTER_DEFER="true"))
    assert any("only applies to" in warning for warning in settings.warnings)


def test_discord_webhook_is_validated_and_file_input_is_supported(tmp_path):
    token = "a" * 64
    url = f"https://discord.com/api/webhooks/123456789012345678/{token}"
    assert load_settings(env(DISCORD_WEBHOOK_URL=url)).discord_webhook_url == url

    secret = tmp_path / "webhook"
    secret.write_text(url + "\n", encoding="utf-8")
    assert load_settings(env(DISCORD_WEBHOOK_URL_FILE=str(secret))).discord_webhook_url == url

    with pytest.raises(ConfigError, match="mutually exclusive"):
        load_settings(env(DISCORD_WEBHOOK_URL=url, DISCORD_WEBHOOK_URL_FILE=str(secret)))
    with pytest.raises(ConfigError, match="cannot be read"):
        load_settings(env(DISCORD_WEBHOOK_URL_FILE=str(tmp_path / "missing")))


def test_discord_webhook_rejects_other_hosts_without_echoing_the_token():
    token = "z" * 64
    with pytest.raises(ConfigError) as caught:
        load_settings(env(DISCORD_WEBHOOK_URL=f"https://evil.example/api/webhooks/123/{token}"))
    assert token not in caught.value.message


def test_discord_event_selection():
    settings = load_settings(env(DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/123456789012345678/" + "b" * 64, DISCORD_EVENTS="ready,crash"))
    assert settings.discord_events == ("crash", "ready")
    with pytest.raises(ConfigError, match="DISCORD_EVENTS"):
        load_settings(env(DISCORD_EVENTS="ready,nope"))


def test_webhook_with_no_selected_events_warns():
    settings = load_settings(
        env(
            DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/123456789012345678/" + "c" * 64,
            DISCORD_EVENTS="",
        )
    )
    assert settings.discord_events == ()
    assert any("selects no events" in warning for warning in settings.warnings)


def test_existing_deployments_get_no_new_warnings():
    settings = load_settings(env())
    assert settings.warnings == ()
    assert settings.maintenance_player_policy == "immediate"
    assert settings.discord_webhook_url == ""


# --------------------------------------------------------------------------
# crash-recovery policy
# --------------------------------------------------------------------------
def test_crash_brake_defaults_preserve_the_documented_policy():
    settings = load_settings(env())
    assert settings.crash_brake_enabled is True
    assert settings.crash_brake_max_crashes == 5
    assert settings.crash_brake_window_seconds == 1800


def test_crash_brake_policy_is_configurable():
    settings = load_settings(
        env(
            CRASH_BRAKE_ENABLED="false",
            CRASH_BRAKE_MAX_CRASHES="3",
            CRASH_BRAKE_WINDOW_SECONDS="900",
        )
    )
    assert settings.crash_brake_enabled is False
    assert settings.crash_brake_max_crashes == 3
    assert settings.crash_brake_window_seconds == 900


def test_disabling_the_brake_is_reported_as_a_warning():
    settings = load_settings(env(CRASH_BRAKE_ENABLED="no"))
    assert settings.crash_brake_enabled is False
    assert any("CRASH_BRAKE_ENABLED is false" in warning for warning in settings.warnings)


def test_a_degenerate_brake_window_warns_without_failing():
    settings = load_settings(env(CRASH_BRAKE_WINDOW_SECONDS="120"))
    assert settings.crash_brake_window_seconds == 120
    assert any("shorter than" in warning for warning in settings.warnings)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CRASH_BRAKE_ENABLED", "maybe"),
        ("CRASH_BRAKE_MAX_CRASHES", "0"),
        ("CRASH_BRAKE_MAX_CRASHES", "many"),
        ("CRASH_BRAKE_WINDOW_SECONDS", "10"),
    ],
)
def test_invalid_crash_brake_values_are_configuration_errors(name, value):
    with pytest.raises(ConfigError):
        load_settings(env(**{name: value}))
