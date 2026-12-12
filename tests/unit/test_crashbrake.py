"""The persisted crash-loop brake: survives restarts, expires, reset is explicit."""

from __future__ import annotations

import json
import os
import time

from cond.crashbrake import CrashBrake


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_lock_is_persisted_across_instances(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=3, clock=clock)
    for _ in range(3):
        clock.now += 10
        count, locked = brake.record()
    assert count == 3 and locked is True

    reopened = CrashBrake(paths.crash_state, log, window=1800, max_crashes=3, clock=clock)
    assert reopened.locked() is True
    assert len(reopened.current().crashes) == 3


def test_reset_is_explicit_and_clears_the_window(paths, log):
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=2, clock=Clock())
    brake.record()
    assert brake.record()[1] is True
    brake.reset("operator")
    state = brake.current()
    assert state.locked is False
    assert state.crashes == []
    assert state.reason == "operator"


def test_an_old_lock_expires_on_its_own(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=2, clock=clock)
    brake.record()
    brake.record()
    assert brake.locked() is True
    clock.now += 1801
    assert brake.locked() is False
    assert brake.current().crashes == []


def test_crashes_outside_the_window_do_not_count(paths, log):
    clock = Clock()
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=3, clock=clock)
    brake.record()
    brake.record()
    clock.now += 1900
    count, locked = brake.record()
    assert count == 1 and locked is False


def test_status_is_read_only(paths, log):
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=3, clock=Clock())
    brake.record()
    before = paths.crash_state.stat().st_mtime_ns
    time.sleep(0.01)
    brake.status()
    brake.current()
    assert paths.crash_state.stat().st_mtime_ns == before


def test_state_is_bounded(paths, log):
    brake = CrashBrake(paths.crash_state, log, window=10_000, max_crashes=100, clock=Clock())
    for _ in range(500):
        brake.record()
    assert len(brake.current().crashes) <= 200


def test_corrupt_state_is_reported_and_replaced(paths, log):
    paths.crash_state.parent.mkdir(parents=True, exist_ok=True)
    paths.crash_state.write_text("{not json", encoding="utf-8")
    brake = CrashBrake(paths.crash_state, log, window=1800, max_crashes=2, clock=Clock())
    assert brake.locked() is False
    assert "unreadable" in log.stream.getvalue()
    brake.record()
    payload = json.loads(paths.crash_state.read_text(encoding="utf-8"))
    assert payload["schema"] == 1


def test_state_file_is_private(paths, log):
    brake = CrashBrake(paths.crash_state, log, clock=Clock())
    brake.record()
    assert os.stat(paths.crash_state).st_mode & 0o077 == 0


def test_unknown_fields_are_ignored(paths, log):
    paths.crash_state.parent.mkdir(parents=True, exist_ok=True)
    paths.crash_state.write_text(
        json.dumps({"schema": 1, "crashes": [], "locked": False, "future": 1}),
        encoding="utf-8",
    )
    assert CrashBrake(paths.crash_state, log, clock=Clock()).locked() is False
