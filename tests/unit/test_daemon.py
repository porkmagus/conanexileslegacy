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


# ---------------------------------------------------------------------------
# v1.1: scheduled and player-aware maintenance
# ---------------------------------------------------------------------------
from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from cond.maintenance import (  # noqa: E402
    PLAN_CANCELLED,
    PLAN_COUNTING,
    REASON_GAME_UPDATE,
    REASON_MODS,
    REASON_SCHEDULED,
)
from cond.schedule import RestartSchedule, ScheduleState  # noqa: E402

UTC = ZoneInfo("UTC")


def slot_soon(seconds: float, tz: ZoneInfo = UTC) -> RestartSchedule:
    target = datetime.fromtimestamp(time.time() + seconds, tz)
    return RestartSchedule(times=(target.timetz().replace(tzinfo=None),), days=(), timezone=tz)


def scheduled_daemon(prepared, make_settings, log, fake_steam, *, seconds=5.0, querier=None, **overrides):
    settings = make_settings(tz="UTC", **overrides)
    daemon = Daemon(
        settings,
        prepared,
        log,
        steam=fake_steam,
        querier=querier or Querier(),
        restart_schedule=slot_soon(seconds),
        schedule_state=ScheduleState(prepared.maintenance_state),
    )
    daemon.tick_seconds = 0.02
    return daemon


def wait_until(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition never became true")


def test_scheduled_restart_stops_and_relaunches_once(prepared, make_settings, log, fake_steam):
    daemon = scheduled_daemon(prepared, make_settings, log, fake_steam, seconds=4.0)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    first_pid = daemon.child.pid() if daemon.child else None
    plan = wait_until(
        lambda: read_state(prepared).maintenance
        if read_state(prepared) and read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == PLAN_COUNTING
        else None
    )
    assert REASON_SCHEDULED in plan["reasons"]
    done = wait_until(
        lambda: read_state(prepared).maintenance
        if read_state(prepared) and read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == "done"
        else None
    )
    assert done["plan_id"] == plan["plan_id"]
    wait_for(prepared, lambda value: value.state == State.READY.value)
    second_pid = daemon.child.pid() if daemon.child else None
    assert second_pid is not None and second_pid != first_pid
    state_file = json.loads(prepared.maintenance_state.read_text())
    assert state_file["last_result"].startswith("scheduled restart completed")
    # A completed plan is not re-run on the next tick.
    time.sleep(0.3)
    assert read_state(prepared).maintenance["plan_id"] == plan["plan_id"]
    stop(daemon, thread, paths=prepared)


def test_slot_missed_while_stopped_is_skipped_not_replayed(prepared, make_settings, log, fake_steam):
    now = time.time()
    past = datetime.fromtimestamp(now - 60, ZoneInfo("UTC")).timetz().replace(tzinfo=None)
    spec = RestartSchedule(times=(past,), days=(), timezone=ZoneInfo("UTC"))
    state = ScheduleState(prepared.maintenance_state)
    state.last_handled_at = now - 7200
    state.save()
    daemon = Daemon(
        make_settings(tz="UTC"),
        prepared,
        log,
        steam=fake_steam,
        restart_schedule=spec,
        schedule_state=state,
    )
    daemon.paths.ensure()
    daemon._init_schedule()
    assert daemon.plan is None, "a missed slot must not create a plan"
    assert daemon.next_slot is not None and daemon.next_slot.timestamp() > now
    saved = json.loads(prepared.maintenance_state.read_text())
    assert saved["last_result"] == "missed-while-stopped"
    assert "missed while the runtime was not running" in read_log(log)


def test_player_policy_waits_for_empty_then_restarts(prepared, make_settings, log, fake_steam, monkeypatch):
    monkeypatch.setattr(daemon_module, "DEFER_POLL_SECONDS", 0.05)
    querier = Querier()
    querier.players = 2
    daemon = scheduled_daemon(
        prepared,
        make_settings,
        log,
        fake_steam,
        seconds=4.0,
        querier=querier,
        maintenance_player_policy="empty",
        maintenance_max_defer_seconds=30,
    )
    thread = start(daemon)
    deferred = wait_until(
        lambda: read_state(prepared).maintenance
        if read_state(prepared)
        and read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == "deferred"
        else None
    )
    assert deferred["player_count"] == 2
    querier.players = 0
    done = wait_until(
        lambda: read_state(prepared).maintenance
        if read_state(prepared)
        and read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == "done"
        else None
    )
    assert done["player_count"] == 0
    assert done["result"].startswith("scheduled restart completed")
    stop(daemon, thread, paths=prepared)


def test_unknown_player_count_is_not_treated_as_empty(prepared, make_settings, log, fake_steam, monkeypatch):
    monkeypatch.setattr(daemon_module, "DEFER_POLL_SECONDS", 0.05)
    querier = Querier()
    querier.ok = False
    daemon = scheduled_daemon(
        prepared,
        make_settings,
        log,
        fake_steam,
        seconds=3.0,
        querier=querier,
        maintenance_player_policy="empty",
        maintenance_max_defer_seconds=30,
    )
    thread = start(daemon)
    deferred = wait_until(
        lambda: read_state(prepared).maintenance
        if read_state(prepared)
        and read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == "deferred"
        else None
    )
    assert deferred["player_count"] is None
    assert "cannot determine the player count" in read_log(log)
    daemon.stop_requested = True
    thread.join(10)
    assert not thread.is_alive()
    assert read_state(prepared).maintenance["state"] == PLAN_CANCELLED


def test_container_stop_preempts_a_countdown(prepared, make_settings, log, fake_steam):
    daemon = scheduled_daemon(prepared, make_settings, log, fake_steam, seconds=6.0)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)
    wait_until(
        lambda: read_state(prepared).maintenance
        and read_state(prepared).maintenance["state"] == PLAN_COUNTING
    )
    daemon.stop_requested = True
    thread.join(20)
    assert not thread.is_alive()
    final = read_state(prepared)
    assert final.state == State.STOPPED.value
    assert final.maintenance["state"] == PLAN_CANCELLED
    assert not (prepared.maintenance_request.exists())


def test_simultaneous_reasons_coalesce_into_one_plan(prepared, make_settings, log, fake_steam):
    daemon = Daemon(make_settings(), prepared, log, steam=fake_steam)
    slot = datetime.now(ZoneInfo("UTC")) + timedelta(seconds=300)
    plan = daemon._create_scheduled_plan(slot, daemon.timing.wall())
    same = daemon._request_maintenance([REASON_GAME_UPDATE], due_at=daemon.timing.wall())
    again = daemon._request_maintenance([REASON_MODS, REASON_GAME_UPDATE], due_at=daemon.timing.wall())
    assert same is plan and again is plan
    assert plan.reasons == [REASON_SCHEDULED, REASON_GAME_UPDATE, REASON_MODS]


def test_manual_request_file_is_consumed_once_and_can_cancel(prepared, make_settings, log, fake_steam):
    daemon = Daemon(make_settings(), prepared, log, steam=fake_steam)
    prepared.ensure()
    request = {
        "schema": 1,
        "action": "restart",
        "request_id": "req-1",
        "reason": "patch night",
        "created_at": time.time(),
    }
    prepared.maintenance_request.write_text(json.dumps(request), encoding="utf-8")
    daemon._consume_request(daemon.timing.wall())
    assert daemon.plan is not None
    assert daemon.plan.reasons == ["manual"]
    assert daemon.plan.note == "patch night"
    # Replaying the same request id (a retried CLI call) does nothing.
    plan_id = daemon.plan.plan_id
    prepared.maintenance_request.write_text(json.dumps(request), encoding="utf-8")
    daemon._consume_request(daemon.timing.wall())
    assert daemon.plan.plan_id == plan_id
    cancel = {**request, "action": "cancel", "request_id": "req-2"}
    prepared.maintenance_request.write_text(json.dumps(cancel), encoding="utf-8")
    daemon._consume_request(daemon.timing.wall())
    assert daemon.plan.state == PLAN_CANCELLED


def test_countdown_is_announced_once_per_threshold(prepared, make_settings, log, fake_steam, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(daemon_module, "rcon_broadcast", lambda *args, **kwargs: calls.append(args[3]))
    daemon = Daemon(
        make_settings(rcon_enabled=True, rcon_password="rcon-secret-1"),
        prepared,
        log,
        steam=fake_steam,
    )
    slot = datetime.now(ZoneInfo("UTC")) + timedelta(seconds=300)
    plan = daemon._create_scheduled_plan(slot, daemon.timing.wall())
    daemon._countdown(plan, remaining=50)
    daemon._countdown(plan, remaining=49)
    assert calls == ["Server restarting in 1 minute (scheduled restart)."]
    assert plan.thresholds_sent == [15, 5, 1]
    daemon._countdown(plan, remaining=10 * 60)
    assert len(calls) == 1


def test_countdown_requires_rcon(prepared, make_settings, log, fake_steam, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(daemon_module, "rcon_broadcast", lambda *args, **kwargs: calls.append(args[3]))
    daemon = Daemon(make_settings(rcon_enabled=False), prepared, log, steam=fake_steam)
    slot = datetime.now(ZoneInfo("UTC")) + timedelta(seconds=300)
    plan = daemon._create_scheduled_plan(slot, daemon.timing.wall())
    daemon._countdown(plan, remaining=50)
    assert calls == []
    assert plan.thresholds_sent == []


# ---------------------------------------------------------------------------
# v1.4: restart-guard accuracy and shutdown reporting
# ---------------------------------------------------------------------------
from cond.errors import ModsError  # noqa: E402
from cond.maintenance import POLICY_IMMEDIATE  # noqa: E402


def test_planned_maintenance_stop_is_not_counted_as_a_crash(
    prepared, make_settings, log, fake_steam, monkeypatch
):
    monkeypatch.setattr(daemon_module, "BACKOFF_BASE", 0.01)
    monkeypatch.setattr(daemon_module, "BACKOFF_MAX", 0.02)
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value)

    def broken():
        raise ModsError("maintenance exploded")

    monkeypatch.setattr(daemon, "_prepare_mods", broken)
    daemon._request_maintenance([REASON_MODS], due_at=daemon.timing.wall(), policy=POLICY_IMMEDIATE)
    wait_for(
        prepared,
        lambda value: value.maintenance and value.maintenance.get("state") == "failed",
        timeout=15,
    )
    state = wait_for(prepared, lambda value: value.state == State.READY.value, timeout=15)
    stop(daemon, thread, paths=prepared)

    assert state.crashes == 0, "a planned maintenance stop must not count as a crash"
    assert daemon.brake.current().crashes == []


def test_crash_recovery_refuses_to_relaunch_an_unverified_install(
    prepared, make_settings, log, fake_steam, monkeypatch
):
    monkeypatch.setattr(daemon_module, "BACKOFF_BASE", 0.0)
    monkeypatch.setattr(daemon_module, "BACKOFF_MAX", 0.0)
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    monkeypatch.setattr(daemon.timing, "sleep", lambda seconds: None)
    # The update journal says files were still being written: the install is
    # not trustworthy and must not be relaunched by crash recovery.
    prepared.update_journal.write_text(
        json.dumps({"phase": "installing", "expected": "101"}), encoding="utf-8"
    )
    relaunches: list[str] = []
    monkeypatch.setattr(daemon, "_launch", lambda: relaunches.append("launched"))

    assert daemon._handle_crash(1) is False
    assert relaunches == [], "crash recovery must not run a half-updated install"


def test_planned_exit_is_consumed_exactly_once(prepared, make_settings, log, fake_steam, monkeypatch):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    daemon._planned_exit = True
    assert daemon._consume_planned_exit() is True
    assert daemon._consume_planned_exit() is False, "a planned exit is consumed exactly once"

    daemon.config_result.game_port = 7777
    daemon.config_result.query_port = 27015
    daemon._planned_exit = True
    monkeypatch.setattr(daemon_module, "Child", _StubChild)
    daemon._launch()
    assert daemon._planned_exit is False, "a fresh process starts a fresh exit accounting"
    assert daemon._save_confirmed is None, "a fresh process starts a fresh save accounting"


def test_shutdown_report_carries_an_unconfirmed_save(prepared, make_settings, log, fake_steam):
    daemon = build_daemon(prepared, make_settings(), log, fake_steam)
    assert daemon._stop_game("container stop") is True, "nothing was ever started"
    # A planned stop earlier in the same run could not confirm a world save.
    daemon._save_confirmed = False
    assert daemon._stop_game("container stop") is False, "never claim a save that was not confirmed"


def test_failed_query_reports_unknown_players_not_stale_counts(prepared, make_settings, log, fake_steam):
    querier = Querier()
    daemon = build_daemon(prepared, make_settings(health_interval=2), log, fake_steam, querier)
    thread = start(daemon)
    wait_for(prepared, lambda value: value.state == State.READY.value and value.players == 1)
    querier.ok = False
    state = wait_for(prepared, lambda value: value.health_ok is False, timeout=20)
    assert state.players is None, "a stale player count must not be presented as current"
    assert state.max_players is None
    stop(daemon, thread, paths=prepared)


class _StubChild:
    def __init__(self, argv, env, cwd, log, *, classifier=None) -> None:
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.log = log
        self.classifier = classifier
        self.recent: list[str] = []
        self.marker_seen = False

    def start(self) -> None:
        return None

    def poll(self) -> int | None:
        return None

    def alive(self) -> bool:
        return True

    def pid(self) -> int | None:
        return 4242

    def signal_group(self, sig: int) -> None:
        return None
