"""Operator surface for the crash brake: status, live reset, offline reset.

The command must be honest about delivery: it may never print "restarted" for a
request that was only queued, and it must not bounce a healthy server.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from cond import cli
from cond.crashbrake import CrashBrake
from cond.daemon import RuntimeState, State
from cond.fsutil import file_lock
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
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.delenv("CONANEXILES_INSTANCENAME", raising=False)
    return paths


def write_state(paths: Paths, **overrides) -> None:
    state = RuntimeState()
    state.state = State.DEGRADED.value
    for key, value in overrides.items():
        setattr(state, key, value)
    paths.state_file.write_text(json.dumps(state.as_dict()), encoding="utf-8")


def lock_brake(paths: Paths, crashes: int = 5) -> None:
    brake = CrashBrake(paths.crash_state, cli.Logger("error"), max_crashes=crashes)
    for _ in range(crashes):
        brake.record()


def test_status_reports_the_policy_and_the_recovery_command(env_paths, capsys):
    assert cli.main(["crash-brake", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is True
    assert payload["max_crashes"] == 5
    assert payload["window_seconds"] == 1800
    assert payload["recovery_command"] == "conand crash-brake reset"
    assert payload["supervisor_running"] is False


def test_status_reflects_the_configured_policy(env_paths, capsys, monkeypatch):
    monkeypatch.setenv("CRASH_BRAKE_MAX_CRASHES", "3")
    monkeypatch.setenv("CRASH_BRAKE_WINDOW_SECONDS", "600")
    monkeypatch.setenv("CRASH_BRAKE_ENABLED", "false")
    assert cli.main(["crash-brake", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is False
    assert payload["max_crashes"] == 3
    assert payload["window_seconds"] == 600


def test_reset_without_a_supervisor_clears_the_persisted_state(env_paths, capsys):
    lock_brake(env_paths)
    assert cli.main(["crash-brake", "reset"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "offline-no-supervisor"
    assert payload["delivered"] is False
    assert payload["acknowledged"] is False
    assert json.loads(env_paths.crash_state.read_text())["locked"] is False


def test_offline_reset_never_sends_a_request(env_paths, capsys):
    lock_brake(env_paths)
    assert cli.main(["crash-brake", "reset", "--offline"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "offline"
    assert not env_paths.maintenance_request.exists()


def _hold_lifecycle_lock(paths: Paths):
    """Pretend a supervisor owns the volume for the duration of the test."""
    started = threading.Event()
    release = threading.Event()

    def worker() -> None:
        with file_lock(paths.locks_dir / "lifecycle.lock", timeout=5):
            started.set()
            release.wait(20)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert started.wait(5)
    return release, thread


def test_a_live_reset_delivers_a_request_and_waits_for_the_ack(env_paths, capsys):
    lock_brake(env_paths)
    release, thread = _hold_lifecycle_lock(env_paths)
    seen: dict[str, dict] = {}

    def answer() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if env_paths.maintenance_request.exists():
                request = json.loads(env_paths.maintenance_request.read_text())
                seen["request"] = request
                write_state(
                    env_paths,
                    brake={
                        "last_reset_request": request["request_id"],
                        "reset_outcome": "accepted: the game is starting",
                    },
                )
                return
            time.sleep(0.02)

    responder = threading.Thread(target=answer, daemon=True)
    responder.start()
    try:
        assert cli.main(["crash-brake", "reset", "--timeout", "5"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["mode"] == "live"
        assert payload["delivered"] is True
        assert payload["acknowledged"] is True
        assert payload["outcome"] == "accepted: the game is starting"
        assert seen["request"]["action"] == "crash-brake-reset"
    finally:
        responder.join(timeout=5)
        release.set()
        thread.join(timeout=5)


def test_an_unacknowledged_request_is_not_reported_as_a_success(env_paths, capsys):
    lock_brake(env_paths)
    release, thread = _hold_lifecycle_lock(env_paths)
    try:
        assert cli.main(["crash-brake", "reset", "--timeout", "0.4"]) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["delivered"] is True
        assert payload["acknowledged"] is False
        assert "did not acknowledge" in payload["note"]
    finally:
        release.set()
        thread.join(timeout=5)


def test_status_shows_the_startup_and_brake_blocks(env_paths, capsys):
    write_state(
        env_paths,
        startup={
            "stage": "Workshop",
            "stage_index": 3,
            "stage_total": 6,
            "items_total": 49,
            "items_done": 12,
            "elapsed": 42.0,
            "last_activity": "steam: batch running",
        },
        brake={
            "enabled": True,
            "locked": True,
            "crashes": 5,
            "max_crashes": 5,
            "window_seconds": 1800,
            "locked_at": time.time(),
        },
        game_log={"missing_package_events": 12, "namespaces": [{"namespace": "GCam", "count": 12, "samples": []}], "fatal_events": None},
    )
    assert cli.main(["status", "--no-query"]) == 0
    output = capsys.readouterr().out
    assert "startup    stage Workshop (3/6)  items 12/49" in output
    assert "brake      paused  5/5 crashes in 30 min" in output
    assert "recover    conand crash-brake reset" in output
    assert "game log   12 missing-package event(s) in /Game/Mods/GCam/" in output
