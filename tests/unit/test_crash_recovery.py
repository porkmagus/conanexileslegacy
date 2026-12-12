"""Crash-brake policy and one-command operator recovery.

These tests cover the incident shape: a persisted lockout that survives a
container restart, an operator who wants to clear it without a restart, and an
operator who deliberately opts out of the lockout for unattended hosting.
"""

from __future__ import annotations

import json
import threading
import time

from conftest import FakeSteam, create_install, install_fake_game, read_log

from cond.crashbrake import CrashBrake
from cond.daemon import Daemon, State, read_state
from cond.paths import Paths


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Querier:
    def __init__(self) -> None:
        self.ok = True

    def __call__(self, host, port, timeout=3.0, attempts=1):
        from cond.a2s import ServerInfo

        if not self.ok:
            from cond.errors import A2SError

            raise A2SError("no reply")
        return ServerInfo(
            name="Legacy Test",
            map_name="ConanSandbox",
            folder="ConanSandbox",
            game="Conan Exiles",
            app_id=443030 & 0xFFFF,
            players=0,
            max_players=20,
            bots=0,
            server_type="d",
            environment="l",
            visibility=0,
            vac=0,
            version="1.0",
        )


def build_daemon(paths: Paths, settings, log, steam: FakeSteam | None = None) -> Daemon:
    daemon = Daemon(settings, paths, log, steam=steam or FakeSteam(paths), querier=Querier())
    daemon.tick_seconds = 0.02
    return daemon


def wait_for(paths: Paths, predicate, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = read_state(paths)
        if last is not None and predicate(last):
            return last
        time.sleep(0.02)
    raise AssertionError(f"state never matched; last={last}")


def start(daemon: Daemon) -> threading.Thread:
    thread = threading.Thread(target=daemon.serve, name="daemon-test", daemon=True)
    thread.start()
    return thread


def stop(daemon: Daemon, thread: threading.Thread) -> None:
    daemon.stop_requested = True
    thread.join(timeout=15)
    assert not thread.is_alive()


def lock_brake(paths: Paths, crashes: int = 5, window: float = 1800.0) -> None:
    """Persist a lockout exactly as a previous run would have left it."""
    brake = CrashBrake(paths.crash_state, _NullLog(), window=window, max_crashes=crashes, clock=time.time)
    for _ in range(crashes):
        brake.record()


class _NullLog:
    def debug(self, *a, **k) -> None: ...
    def info(self, *a, **k) -> None: ...
    def warn(self, *a, **k) -> None: ...
    def error(self, *a, **k) -> None: ...
    def child(self, *a, **k) -> None: ...


FATAL_LINE = "LogWindows: Fatal error: Assertion failed: IsValid()"


class StubChild:
    """A child that has already exited, with a bounded output tail."""

    def __init__(self, exit_code: int = 3, lines: list[str] | None = None) -> None:
        self.exit_code = exit_code
        self.lines = lines or []
        self.recent: list[str] = []
        self.marker_seen = False
        self.last_line = ""
        self.classifier = None

    def start(self) -> None: ...
    def poll(self) -> int:
        return self.exit_code

    def alive(self) -> bool:
        return False

    def pid(self) -> int:
        return 4242

    def signal_group(self, sig: int) -> None: ...


# --------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------
def test_default_policy_locks_after_five_crashes_and_persists(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, clock=clock)
    assert brake.max_crashes == 5
    assert brake.window == 1800.0
    for _ in range(4):
        clock.now += 10
        assert brake.record()[1] is False
    clock.now += 10
    count, locked = brake.record()
    assert count == 5 and locked is True

    reopened = CrashBrake(paths.crash_state, log, clock=clock)
    assert reopened.locked() is True


def test_custom_threshold_and_window_are_honoured(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, window=600, max_crashes=2, clock=clock)
    brake.record()
    assert brake.record()[1] is True
    clock.now += 601
    assert brake.locked() is False, "the window expiry still applies to a custom policy"


def test_a_disabled_brake_ignores_a_persisted_lock_and_keeps_the_history(paths, log):
    lock_brake(paths)
    disabled = CrashBrake(paths.crash_state, log, enabled=False, clock=Clock())
    state = disabled.prune()
    assert state.locked is False
    assert state.history, "crash evidence survives the opt-out"
    assert "ignoring the persisted lock" in log.stream.getvalue()


def test_a_disabled_brake_still_records_and_never_locks(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, enabled=False, max_crashes=2, clock=clock)
    for _ in range(10):
        clock.now += 1
        count, locked = brake.record(exit_code=3)
        assert locked is False
    assert count == 10
    assert len(brake.current().history) == 10


def test_reset_keeps_history_and_clears_the_window(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, max_crashes=2, clock=clock)
    brake.record(exit_code=3)
    brake.record(exit_code=3)
    assert brake.locked() is True
    state = brake.reset("operator", request_id="abc123")
    assert state.locked is False
    assert state.crashes == []
    assert len(state.history) == 2, "the reset does not erase what happened"
    assert state.last_reset_request == "abc123"
    assert state.resets == 1


def test_history_is_bounded(paths, log):
    brake = CrashBrake(paths.crash_state, log, max_crashes=1000, clock=Clock())
    for _ in range(200):
        brake.record()
    assert len(brake.current().history) <= 50


def test_state_from_the_previous_schema_still_loads(paths, log):
    paths.crash_state.parent.mkdir(parents=True, exist_ok=True)
    paths.crash_state.write_text(
        json.dumps({"schema": 1, "crashes": [1.0, 2.0], "locked": True, "locked_at": 2.0}),
        encoding="utf-8",
    )
    brake = CrashBrake(paths.crash_state, log, max_crashes=2, clock=Clock(now=3.0))
    state = brake.current()
    assert state.locked is True
    assert state.history == []


# --------------------------------------------------------------------------
# startup with a persisted lock
# --------------------------------------------------------------------------
def test_startup_refuses_to_launch_while_braked(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    lock_brake(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    thread = start(daemon)
    state = wait_for(paths, lambda item: item.state == State.DEGRADED.value)
    assert "crash loop" in (state.message or "")
    assert state.brake["locked"] is True
    assert state.brake["enabled"] is True
    assert "conand crash-brake reset" in read_log(log)
    stop(daemon, thread)


def test_startup_boots_past_a_persisted_lock_when_the_brake_is_disabled(
    paths, make_settings, log, tmp_path, monkeypatch
):
    create_install(paths)
    lock_brake(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(crash_brake_enabled=False), log)
    thread = start(daemon)
    state = wait_for(paths, lambda item: item.state == State.READY.value)
    assert state.brake["enabled"] is False
    assert state.brake["locked"] is False
    # The evidence was not erased by the opt-out.
    persisted = json.loads(paths.crash_state.read_text(encoding="utf-8"))
    assert persisted["history"]
    stop(daemon, thread)


def test_disabling_the_brake_does_not_hide_an_unverified_install(
    paths, make_settings, log, tmp_path, monkeypatch
):
    # No install on disk at all: this must fail on config/integrity, not run.
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    steam = FakeSteam(paths, installed=None, available="100")
    steam.fail_update = True
    daemon = build_daemon(paths, make_settings(crash_brake_enabled=False), log, steam=steam)
    daemon.run_forever = False
    assert daemon.serve() != 0
    state = read_state(paths)
    assert state is not None and state.state == State.FAILED.value


# --------------------------------------------------------------------------
# one-command live recovery
# --------------------------------------------------------------------------
def _request_reset(paths: Paths, request_id: str = "req-1") -> dict:
    request = {
        "schema": 1,
        "action": "crash-brake-reset",
        "request_id": request_id,
        "reason": "operator reset",
        "created_at": time.time(),
    }
    paths.maintenance_request.write_text(json.dumps(request), encoding="utf-8")
    return request


def test_a_live_reset_resumes_the_server_once_and_acknowledges(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    lock_brake(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    thread = start(daemon)
    wait_for(paths, lambda item: item.state == State.DEGRADED.value)

    _request_reset(paths, "reset-live-1")
    state = wait_for(paths, lambda item: (item.brake or {}).get("last_reset_request") == "reset-live-1")
    assert "accepted" in (state.brake.get("reset_outcome") or "")
    assert state.brake["locked"] is False
    assert state.brake["resets"] == 1
    ready = wait_for(paths, lambda item: item.state == State.READY.value)
    assert ready.game_pid is not None
    stop(daemon, thread)


def test_a_duplicate_request_does_not_launch_a_second_game(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    lock_brake(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    launches: list[int] = []
    original = daemon._launch

    def counting_launch() -> None:
        launches.append(1)
        original()

    monkeypatch.setattr(daemon, "_launch", counting_launch)
    thread = start(daemon)
    wait_for(paths, lambda item: item.state == State.DEGRADED.value)
    _request_reset(paths, "dup-1")
    wait_for(paths, lambda item: (item.brake or {}).get("last_reset_request") == "dup-1")
    # A replayed request (same id) must be ignored.
    _request_reset(paths, "dup-1")
    time.sleep(0.3)
    assert len(launches) == 1
    stop(daemon, thread)


def test_resetting_a_healthy_server_is_a_no_op_for_the_game(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    thread = start(daemon)
    ready = wait_for(paths, lambda item: item.state == State.READY.value)
    first_pid = ready.game_pid
    _request_reset(paths, "healthy-1")
    state = wait_for(paths, lambda item: (item.brake or {}).get("last_reset_request") == "healthy-1")
    assert "already running" in (state.brake.get("reset_outcome") or "")
    assert state.game_pid == first_pid
    stop(daemon, thread)


def test_a_stale_pid_is_cleared_and_kept_only_as_history(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db", mode="crash")
    daemon = build_daemon(paths, make_settings(crash_brake_max_crashes=1), log)
    daemon.child = StubChild(exit_code=3)
    daemon.state.game_pid = 2266
    daemon._publish(game_pid=2266)
    assert daemon._handle_crash(3) is False, "the first crash already engages a 1-crash brake"
    state = read_state(paths)
    assert state is not None
    assert state.game_pid is None, "a dead process must not look live"
    assert state.child_pid is None
    assert state.last_game_pid == 2266
    assert state.last_exit_code == 3
    assert state.last_exit_signal is None


def test_a_crash_writes_a_bounded_report_and_keeps_it_after_a_reset(
    paths, make_settings, log, tmp_path, monkeypatch
):
    create_install(paths)
    daemon = build_daemon(paths, make_settings(crash_brake_max_crashes=1), log)
    stub = StubChild(exit_code=3, lines=["LogInit: Display: Engine is initialized", FATAL_LINE])
    stub.recent.extend(stub.lines)
    daemon.child = stub  # type: ignore[assignment]
    for line in stub.lines:
        daemon.game_log.feed(line)
    assert daemon._handle_crash(3) is False
    reports = sorted((paths.state_dir / "crash-reports").glob("crash-*.json"))
    assert reports, "a crash must leave evidence behind"
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert payload["exit_code"] == 3
    assert payload["cgroup"] is None or "peak_bytes" in payload["cgroup"]
    assert set(payload) >= {"state", "startup", "game_log", "last_lines", "health"}
    assert payload["game_log"]["fatal_events"] == 1

    daemon.brake.reset("operator")
    assert reports[0].exists(), "a reset must not delete the evidence"


def test_crash_reports_are_bounded(paths, make_settings, log):
    daemon = build_daemon(paths, make_settings(), log)
    for index in range(15):
        (paths.state_dir / "crash-reports").mkdir(parents=True, exist_ok=True)
        (paths.state_dir / "crash-reports" / f"crash-000{index:02d}-3.json").write_text("{}", encoding="utf-8")
    daemon._prune_crash_reports(paths.state_dir / "crash-reports")
    remaining = list((paths.state_dir / "crash-reports").glob("crash-*.json"))
    assert len(remaining) == 10


def test_startup_progress_is_published_while_running(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    thread = start(daemon)
    state = wait_for(paths, lambda item: item.state == State.READY.value)
    assert state.startup is not None
    assert state.startup["ready"] is True
    assert state.startup["stage"] == "Ready"
    assert state.startup["stage_total"] == 6
    assert "[STARTUP 1/6] Preflight" in read_log(log)
    assert "[STARTUP 6/6] Ready" in read_log(log)
    stop(daemon, thread)


def test_the_workshop_stage_reports_no_managed_list_honestly(paths, make_settings, log, tmp_path, monkeypatch):
    create_install(paths)
    install_fake_game(tmp_path, monkeypatch, tmp_path / "game.db")
    daemon = build_daemon(paths, make_settings(), log)
    thread = start(daemon)
    wait_for(paths, lambda item: item.state == State.READY.value)
    output = read_log(log)
    assert "no managed mod list | MOD_IDS unset" in output
    stop(daemon, thread)
