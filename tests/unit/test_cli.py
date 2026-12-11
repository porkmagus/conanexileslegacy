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
