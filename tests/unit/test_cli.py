"""CLI behaviour: healthcheck semantics and operator-facing output."""

from __future__ import annotations

import json
import time

import pytest

from cond import cli
from cond.daemon import RuntimeState, State
from cond.paths import Paths


@pytest.fixture
def env_paths(tmp_path, monkeypatch):
    paths = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    paths.ensure()
    monkeypatch.setenv("CONAND_ROOT", str(paths.root))
    monkeypatch.setenv("CONAND_WINE", str(paths.wine))
    monkeypatch.setenv("CONAND_BACKUPS", str(paths.backups))
    monkeypatch.setenv("CONAND_RUN", str(paths.run))
    monkeypatch.delenv("CONANEXILES_INSTANCENAME", raising=False)
    return paths


def write_state(paths: Paths, **overrides) -> RuntimeState:
    state = RuntimeState()
    state.state = State.READY.value
    state.health_ok = True
    state.health_checked_at = time.time()
    state.build = "100"
    for key, value in overrides.items():
        setattr(state, key, value)
    paths.state_file.write_text(json.dumps(state.as_dict()), encoding="utf-8")
    return state


def test_healthcheck_without_state_fails(env_paths, capsys):
    assert cli.main(["healthcheck"]) == 1
    assert "has not started" in capsys.readouterr().out


def test_healthcheck_ready_and_fresh_passes(env_paths):
    write_state(env_paths)
    assert cli.main(["healthcheck"]) == 0


def test_healthcheck_ready_but_stale_fails(env_paths):
    write_state(env_paths, health_checked_at=time.time() - 300)
    assert cli.main(["healthcheck"]) == 1


def test_healthcheck_planned_maintenance_passes(env_paths):
    for state in (State.UPDATING, State.STOPPING):
        write_state(env_paths, state=state.value)
        assert cli.main(["healthcheck"]) == 0, state


def test_healthcheck_starting_and_degraded_fail(env_paths):
    for state in (State.STARTING, State.DEGRADED, State.INSTALLING, State.PREPARING_MODS, State.FAILED):
        write_state(env_paths, state=state.value, health_ok=False)
        assert cli.main(["healthcheck"]) == 1, state


def test_healthcheck_does_not_answer_query(env_paths, monkeypatch):
    write_state(env_paths)

    def boom(*_args, **_kwargs):
        raise AssertionError("healthcheck must not perform network I/O")

    monkeypatch.setattr(cli, "a2s_query", boom)
    assert cli.main(["healthcheck"]) == 0


def test_status_json(env_paths, capsys):
    write_state(env_paths, players=3, max_players=20, generation="abc123")
    assert cli.main(["status", "--json", "--no-query"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "ready"
    assert payload["players"] == 3
    assert payload["generation"] == "abc123"


def test_status_without_state_explains(env_paths, capsys):
    assert cli.main(["status"]) == 1
    assert "no runtime state" in capsys.readouterr().out


def test_version(capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    from cond import __version__

    assert __version__ in capsys.readouterr().out


def test_config_error_is_reported_without_a_traceback(env_paths, monkeypatch, capsys):
    for name in ("ADMIN_PASSWORD", "SERVER_PASSWORD", "RCON_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    code = cli.main(["config"])
    assert code == 78
    assert "ADMIN_PASSWORD is required" in capsys.readouterr().err


def test_rcon_requires_a_password(env_paths, monkeypatch, capsys):
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.delenv("RCON_PASSWORD", raising=False)
    monkeypatch.delenv("CONANEXILES_Game_RconPlugin_RconPassword", raising=False)
    code = cli.main(["rcon", "listplayers"])
    assert code != 0
    assert "RCON_PASSWORD is not set" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# v1.1 commands
# ---------------------------------------------------------------------------
def set_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    for name in ("MOD_IDS", "MOD_COLLECTION_ID", "DISCORD_WEBHOOK_URL", "DISCORD_WEBHOOK_URL_FILE"):
        monkeypatch.delenv(name, raising=False)


def test_mods_status_json_reports_preserved_mode(env_paths, monkeypatch, capsys):
    set_admin(monkeypatch)
    assert cli.main(["mods", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "preserved"
    assert payload["source"] == "manual"
    assert payload["mods"] == []


def test_mods_collection_offline_uses_the_cache(env_paths, monkeypatch, capsys):
    from cond.workshop import CollectionCache, ResolvedCollection, ResolvedItem

    set_admin(monkeypatch)
    resolved = ResolvedCollection(
        collection_id=42,
        resolved_at=time.time(),
        items=(111, 222),
        entries=(
            ResolvedItem(111, 1, 1, "ok"),
            ResolvedItem(222, 2, 2, "ok"),
        ),
    )
    CollectionCache(env_paths.collection_cache).store(resolved)
    assert cli.main(["mods", "collection", "42", "--offline", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ids"] == [111, 222]
    assert payload["mod_ids"] == "111,222"
    assert payload["cached"] is True


def test_mods_collection_offline_without_cache_explains(env_paths, capsys):
    assert cli.main(["mods", "collection", "42", "--offline"]) == 1
    assert "no cached resolution" in capsys.readouterr().err


def test_maintenance_status_json_and_human(env_paths, capsys):
    write_state(
        env_paths,
        maintenance={
            "plan_id": "p1",
            "state": "counting",
            "reason_text": "scheduled restart",
            "due_at": 1000.0,
            "remaining_seconds": 120,
        },
        next_restart_local="2026-12-12T04:30:00-06:00",
    )
    assert cli.main(["maintenance", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["maintenance"]["plan_id"] == "p1"
    assert payload["next_restart_local"].startswith("2026-12-12T04:30")
    assert cli.main(["maintenance", "status"]) == 0
    text = capsys.readouterr().out
    assert "counting" in text and "scheduled restart" in text
    assert "2026-12-12T04:30" in text


def test_maintenance_request_writes_an_idempotent_request_file(env_paths, monkeypatch, capsys):
    import os

    set_admin(monkeypatch)
    assert cli.main(["maintenance", "request", "--reason", "nightly patch"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["queued"] is True and payload["action"] == "restart"
    request = json.loads(env_paths.maintenance_request.read_text())
    assert request["request_id"] == payload["request_id"]
    assert request["reason"] == "nightly patch"
    assert request["action"] == "restart"
    assert os.stat(env_paths.maintenance_request).st_mode & 0o777 == 0o600
    assert cli.main(["maintenance", "cancel"]) == 0
    assert json.loads(env_paths.maintenance_request.read_text())["action"] == "cancel"


def test_notify_status_never_prints_the_webhook(env_paths, monkeypatch, capsys):
    token = "a" * 64
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL", f"https://discord.com/api/webhooks/123456789012345678/{token}"
    )
    assert cli.main(["notify", "status", "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["destination"] == "discord.com"
    assert token not in out


def test_notify_test_requires_configuration(env_paths, monkeypatch, capsys):
    set_admin(monkeypatch)
    assert cli.main(["notify", "test", "--yes"]) == 78
    assert "notifications are not configured" in capsys.readouterr().err


def test_notify_test_is_a_dry_run_by_default(env_paths, monkeypatch, capsys):
    set_admin(monkeypatch)
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL",
        "https://discord.com/api/webhooks/123456789012345678/" + "b" * 64,
    )
    assert cli.main(["notify", "test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["would_send"] is True


# --------------------------------------------------------------------------
# v1.2 operator commands
# --------------------------------------------------------------------------
@pytest.fixture
def ops_env(env_paths, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    for name in (
        "BACKUP_REMOTE_ENABLED",
        "BACKUP_ENCRYPTION_ENABLED",
        "METRICS_ENABLED",
        "RESOURCE_DISK_WARN_PERCENT",
        "RESOURCE_MEMORY_WARN_PERCENT",
        "RESOURCE_THROTTLE_WARN_PERCENT",
        "LOG_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    return env_paths


def test_doctor_emits_only_json(ops_env, capsys):
    code = cli.main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == 1
    assert code in (0, 1)
    ids = {check["id"] for check in payload["checks"]}
    assert {"architecture", "paths", "install", "backups", "crash-brake"}.issubset(ids)


def test_metrics_prints_a_parseable_snapshot(ops_env, capsys):
    assert cli.main(["metrics", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == 1
    assert "sampled_at" in payload
    assert payload["state"] is None


def test_storage_status_is_json(ops_env, capsys):
    assert cli.main(["storage", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["backups"]["archives"] == 0
    assert set(payload["volumes"]) == {"data", "wine", "backups"}


def test_crash_brake_status_and_reset(ops_env, capsys):
    assert cli.main(["crash-brake", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is False
    assert cli.main(["crash-brake", "reset"]) == 0
    assert json.loads(capsys.readouterr().out)["reset"] is True


def test_diagnostics_export_refuses_to_overwrite(ops_env, tmp_path, capsys):
    output = tmp_path / "diag.tar.gz"
    assert cli.main(["diagnostics", "export", "--output", str(output)]) == 0
    assert output.is_file()
    capsys.readouterr()
    assert cli.main(["diagnostics", "export", "--output", str(output)]) == 1
    assert "already exists" in capsys.readouterr().err


def test_remote_status_works_without_the_feature(ops_env, capsys):
    assert cli.main(["backups", "remote", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is False
    assert payload["queue"]["depth"] == 0


def test_recovery_plan_requires_configuration(ops_env, capsys):
    assert cli.main(["recovery", "plan", "20260101T120000Z-0123abcd"]) == 1
    assert "not configured" in capsys.readouterr().err
