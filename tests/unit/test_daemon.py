"""Lifecycle: state transitions, signals, updates, crash handling, health."""

from __future__ import annotations

import json
import os
import signal
import threading
import time

import pytest
from conftest import FakeSteam, create_install, install_fake_game, read_log

from cond import daemon as daemon_module
from cond.a2s import ServerInfo
from cond.daemon import Daemon, State, read_state
from cond.envcfg import ModSelection
from cond.errors import A2SError, SteamError
from cond.paths import Paths


class Querier:
    def __init__(self) -> None:
        self.ok = True
        self.calls = 0
        self.players = 1

    def __call__(self, host: str, port: int, timeout: float = 3.0, attempts: int = 1) -> ServerInfo:
        self.calls += 1
        if not self.ok:
            raise A2SError("no reply")
        return ServerInfo(
            name="Legacy Test",
            map_name="ConanSandbox",
            folder="ConanSandbox",
            game="Conan Exiles",
            app_id=443030 & 0xFFFF,
            players=self.players,
            max_players=20,
            bots=0,
            server_type="d",
            environment="l",
            visibility=0,
            vac=0,
            version="1.0",
        )


def build_daemon(paths: Paths, settings, log, steam: FakeSteam, querier: Querier | None = None) -> Daemon:
    daemon = Daemon(settings, paths, log, steam=steam, querier=querier or Querier())
    daemon.tick_seconds = 0.02
    return daemon


def start(daemon: Daemon) -> threading.Thread:
    thread = threading.Thread(target=daemon.serve, name="daemon-test", daemon=True)
    thread.start()
    return thread


def wait_for(paths: Paths, predicate, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = read_state(paths)
        if last is not None and predicate(last):
            return last
        time.sleep(0.02)
    raise AssertionError(f"state never matched; last={last}")


def stop(
    daemon: Daemon,
    thread: threading.Thread,
    timeout: float = 10.0,
    paths: Paths | None = None,
) -> None:
    """Ask the daemon to stop, but only once the fake game is really listening.

    A signal that arrives before the fake has installed its traps kills it
    outright, which produces a "no save" result for reasons that have nothing to
    do with the code under test. On a loaded CI runner that race is common.
    """
    if paths is not None:
        ready = paths.saved_dir / "game.db.ready"
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    daemon.stop_requested = True
    thread.join(timeout)
    assert not thread.is_alive(), "daemon did not stop"


@pytest.fixture
def prepared(paths: Paths, make_settings, log, monkeypatch):
    """A verified install plus a fake game that saves on SIGINT."""
    create_install(paths, "100")
    install_fake_game(paths.root.parent, monkeypatch, paths.saved_dir / "game.db")
    return paths


def test_happy_path_reaches_ready_and_saves_on_shutdown(prepared, make_settings, log, fake_steam):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    thread = start(daemon)
    state = wait_for(prepared, lambda value: value.state == State.READY.value)
    assert state.health_ok is True
    assert state.build == "100"
    stop(daemon, thread, paths=prepared)
    final = read_state(prepared)
    assert final is not None and final.state == State.STOPPED.value
    assert (prepared.saved_dir / "game.db").is_file()
    assert "world saved on shutdown" in read_log(log)


def test_shutdown_reports_when_the_save_cannot_be_confirmed(prepared, make_settings, log, fake_steam, monkeypatch):
    install_fake_game(prepared.root.parent, monkeypatch, prepared.saved_dir / "game.db", mode="noSave")
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    stop(daemon, thread, paths=prepared)
    assert "clean world save could not be confirmed" in read_log(log)


def test_signal_escalation_reaches_sigkill(prepared, make_settings, log, fake_steam, monkeypatch):
    install_fake_game(prepared.root.parent, monkeypatch, prepared.saved_dir / "game.db", mode="ignore")
    daemon = build_daemon(prepared, make_settings(shutdown_timeout=1, stop_escalation_timeout=1), log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    stop(daemon, thread, timeout=20, paths=prepared)
    output = read_log(log)
    assert "sending SIGTERM" in output
    assert "SIGKILL" in output
    assert "could not be confirmed" in output


def test_crash_loop_stops_restarting(prepared, make_settings, log, fake_steam, monkeypatch):
    install_fake_game(prepared.root.parent, monkeypatch, prepared.saved_dir / "game.db", mode="crash")
    monkeypatch.setattr(daemon_module, "MAX_CRASHES", 3)
    monkeypatch.setattr(daemon_module, "BACKOFF_BASE", 0.01)
    monkeypatch.setattr(daemon_module, "BACKOFF_MAX", 0.02)
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    thread = start(daemon)
    state = wait_for(prepared, lambda value: value.state == State.DEGRADED.value and "crash loop" in value.message)
    assert state.crashes >= 3
    stop(daemon, thread, paths=prepared)
    assert "crash loop detected" in read_log(log)


def test_health_moves_from_ready_to_degraded_when_the_query_dies(prepared, make_settings, log, fake_steam):
    querier = Querier()
    daemon = build_daemon(prepared, make_settings(health_interval=2), log, fake_steam, querier)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    querier.ok = False
    state = wait_for(prepared, lambda value: value.state == State.DEGRADED.value, timeout=20)
    assert "query port" in state.message
    stop(daemon, thread, paths=prepared)


def test_interrupted_update_in_the_journal_is_recovered(prepared, make_settings, log, fake_steam):
    prepared.update_journal.write_text(json.dumps({"phase": "installing", "expected": "100"}), encoding="utf-8")
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    assert not prepared.update_journal.exists()
    assert "interrupted update recovered" in read_log(log)
    stop(daemon, thread, paths=prepared)


def test_interrupted_update_with_wrong_build_refuses_to_launch(prepared, make_settings, log, fake_steam):
    prepared.update_journal.write_text(json.dumps({"phase": "installing", "expected": "200"}), encoding="utf-8")
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    rc = daemon.serve()
    assert rc == 1
    state = read_state(prepared)
    assert state is not None and state.state == State.DEGRADED.value
    assert "interrupted update" in state.message
    assert daemon.child is None


def test_failed_update_does_not_launch_a_half_written_install(prepared, make_settings, log, fake_steam):
    fake_steam.available = "200"
    fake_steam.fail_update = True
    daemon = build_daemon(prepared, make_settings(auto_update=True), log, fake_steam)
    rc = daemon.serve()
    assert rc == 1
    state = read_state(prepared)
    assert state is not None and state.state == State.DEGRADED.value
    assert daemon.child is None
    assert prepared.update_journal.exists(), "journal must stay for the next start"


def test_fresh_install_downloads_and_verifies(prepared, make_settings, log):
    for path in (prepared.exe, prepared.manifest, prepared.marker):
        path.unlink()
    steam = FakeSteam(prepared, installed=None, available="1234567")
    daemon = build_daemon(prepared, make_settings(auto_update=False), log, steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    assert steam.update_calls == ["1234567"]
    assert prepared.marker.read_text().strip() == "1234567"
    stop(daemon, thread)


def test_steam_offline_with_a_verified_install_keeps_running(prepared, make_settings, log, fake_steam):
    fake_steam.app_info_error = SteamError("steam is unreachable")
    daemon = build_daemon(prepared, make_settings(auto_update=True), log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    assert "cannot reach Steam" in read_log(log)
    stop(daemon, thread)


def test_steam_offline_without_an_install_fails_closed(prepared, make_settings, log, fake_steam):
    for path in (prepared.exe, prepared.manifest, prepared.marker):
        path.unlink()
    fake_steam.installed = None
    fake_steam.app_info_error = SteamError("steam is unreachable")
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    assert daemon.serve() != 0
    state = read_state(prepared)
    assert state is not None and state.state == State.FAILED.value


def test_runtime_update_stops_updates_and_relaunches(prepared, make_settings, log, fake_steam):
    fake_steam.available = "200"
    daemon = build_daemon(prepared, make_settings(auto_update=True), log, fake_steam)
    thread = start(daemon)
    state = wait_for(prepared, lambda value: value.state == State.READY.value and value.build == "200")
    assert fake_steam.update_calls == ["200"]
    assert state.build == "200"
    stop(daemon, thread)


def test_max_players_is_passed_on_the_command_line_only_when_set(prepared, make_settings, log, fake_steam):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    daemon.config_result.game_port = 7777
    daemon.config_result.query_port = 27015
    assert not any(arg.startswith("-MaxPlayers=") for arg in daemon._game_command())

    daemon = build_daemon(prepared, make_settings(max_players=30), log, fake_steam)
    daemon.settings.present = frozenset({"MAX_PLAYERS"})
    daemon.config_result.game_port = 7777
    daemon.config_result.query_port = 27015
    assert "-MaxPlayers=30" in daemon._game_command()


def test_second_launch_is_refused(prepared, make_settings, log, fake_steam):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    daemon.config_result.game_port = 7777
    daemon.config_result.query_port = 27015
    daemon._launch()
    first_pid = daemon.child.pid() if daemon.child else None
    daemon._launch()
    second_pid = daemon.child.pid() if daemon.child else None
    assert first_pid == second_pid
    assert "refusing to launch a second game process" in read_log(log)
    daemon.stop_requested = True
    daemon._stop_game("test")


def test_mods_failure_keeps_the_previous_modlist_and_still_runs(prepared, make_settings, log, fake_steam):
    prepared.mods_dir.mkdir(parents=True, exist_ok=True)
    prepared.modlist.write_text("Z:/previous.pak\n", encoding="utf-8")

    def failing(ids, install_dir):
        raise SteamError("workshop unavailable")

    fake_steam.workshop_download = failing  # type: ignore[method-assign]
    settings = make_settings(mods=ModSelection(managed=True, ids=(111,)))
    daemon = build_daemon(prepared, settings, log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    assert prepared.modlist.read_text() == "Z:/previous.pak\n"
    assert "keeping the previous modlist" in read_log(log)
    stop(daemon, thread)


def test_managed_mods_are_active_in_the_state_file(prepared, make_settings, log, fake_steam):
    fake_steam.workshop_files = {111: ["a.pak"]}
    settings = make_settings(mods=ModSelection(managed=True, ids=(111,)))
    daemon = build_daemon(prepared, settings, log, fake_steam)
    thread = start(daemon)
    state = wait_for(prepared, lambda value: value.state == State.READY.value)
    assert state.generation
    assert (prepared.gens_dir / state.generation).is_dir()
    stop(daemon, thread)


def test_signal_handler_requests_a_stop(monkeypatch):
    daemon = Daemon.__new__(Daemon)
    daemon.stop_requested = False
    daemon.stop_signal = None
    from cond.log import Logger

    daemon.log = Logger("debug")
    original = signal.getsignal(signal.SIGTERM)
    try:
        daemon._install_signal_handlers()
        os.kill(os.getpid(), signal.SIGTERM)
        deadline = time.monotonic() + 2
        while not daemon.stop_requested and time.monotonic() < deadline:
            time.sleep(0.01)
        assert daemon.stop_requested is True
        assert daemon.stop_signal == "SIGTERM"
    finally:
        signal.signal(signal.SIGTERM, original)


def test_state_file_is_written_atomically(prepared, make_settings, log, fake_steam):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    daemon._enter(State.READY, "test")
    assert prepared.state_file.is_file()
    assert not prepared.state_file.with_suffix(".json.tmp").exists()
    payload = json.loads(prepared.state_file.read_text())
    assert payload["state"] == "ready"
    assert payload["pid"] == os.getpid()
