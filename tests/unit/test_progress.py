"""The ``[STARTUP …]`` progress printer: honest, bounded, machine readable."""

from __future__ import annotations

import io
import re

import pytest

from cond.log import Logger
from cond.progress import (
    StartupProgress,
    SteamEvent,
    format_duration,
    sanitize,
)

ANS = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def progress():
    stream = io.StringIO()
    log = Logger("info", stream=stream)
    clock = Clock()
    reporter = StartupProgress(log, clock=clock, wall=lambda: 1_700_000_000 + clock.now)
    reporter.begin(6)
    return reporter, stream, clock


def lines(stream: io.StringIO) -> list[str]:
    return [line for line in stream.getvalue().splitlines() if line.strip()]


def message(line: str) -> str:
    """Strip the timestamp/level prefix the logger adds."""
    return ANS.sub("", line).split(" INFO  ", 1)[-1]


def test_stage_lines_are_numbered_and_carry_the_previous_duration(progress):
    reporter, stream, clock = progress
    reporter.stage("Preflight", "permissions OK | verified Legacy build 24269196")
    clock.now += 2.1
    reporter.stage("Game files", "installed build 24269196 unchanged")
    out = [message(line) for line in lines(stream)]
    assert out[0] == "[STARTUP 1/6] Preflight | permissions OK | verified Legacy build 24269196"
    assert out[1] == "[STARTUP 2/6] Game files | installed build 24269196 unchanged | 2.1s"


def test_per_item_lines_use_the_requested_order(progress):
    reporter, stream, _clock = progress
    reporter.expect_items(3, requested=3, order=[111, 222, 333])
    reporter.steam(SteamEvent("item-start", item_id=333))
    reporter.steam(SteamEvent("item-done", item_id=333))
    reporter.steam(SteamEvent("item-done", item_id=111))
    out = [message(line) for line in lines(stream)]
    assert out[0] == "[WORKSHOP 3/3] Mod 333 | downloading"
    assert out[1] == "[WORKSHOP 3/3] Mod 333 | downloaded"
    assert out[2] == "[WORKSHOP 1/3] Mod 111 | downloaded"


def test_workshop_summary_separates_local_content_from_transfer(progress):
    reporter, stream, _clock = progress
    reporter.expect_items(49, requested=49, cached=48)
    reporter.workshop_summary(resolved=49, total=49, cached=48, failed=0)
    out = [message(line) for line in lines(stream)]
    assert out[0] == (
        "[WORKSHOP] 49/49 resolved | 48 already local (no transfer) | 1 transferred | 0 failed"
    )


def test_progress_without_a_denominator_reports_no_percentage(progress):
    reporter, stream, _clock = progress
    reporter.steam(SteamEvent("app-progress", bytes_done=1024))
    out = [message(line) for line in lines(stream)]
    assert out[0] == "[STEAM] 1.0KiB"
    assert "%" not in out[0]


def test_progress_is_rate_limited_but_crosses_deciles(progress):
    reporter, stream, clock = progress
    reporter.steam(SteamEvent("app-progress", percent=1.0, bytes_done=1, bytes_total=100))
    emitted = len(lines(stream))
    clock.now += 1.0
    reporter.steam(SteamEvent("app-progress", percent=2.0, bytes_done=2, bytes_total=100))
    assert len(lines(stream)) == emitted, "same decile inside the interval must not print"
    clock.now += 20.0
    reporter.steam(SteamEvent("app-progress", percent=3.0, bytes_done=3, bytes_total=100))
    assert len(lines(stream)) == emitted + 1, "a stale report always prints"
    clock.now += 0.5
    reporter.steam(SteamEvent("app-progress", percent=15.0, bytes_done=15, bytes_total=100))
    assert len(lines(stream)) == emitted + 2, "a new decile prints immediately"


def test_heartbeat_reports_stage_elapsed_and_last_activity(progress):
    reporter, stream, clock = progress
    reporter.stage("Workshop", "49 requested")
    reporter.activity("steam: batch running")
    clock.now += 30.0
    assert reporter.tick() is True
    out = message(lines(stream)[-1])
    assert out.startswith("[HEARTBEAT] stage=Workshop")
    assert "elapsed=00:30" in out
    assert "last_activity='steam: batch running'" in out
    assert reporter.tick() is False, "a heartbeat is rate limited"


def test_heartbeat_is_silent_before_the_interval(progress):
    reporter, _stream, clock = progress
    reporter.stage("Workshop")
    clock.now += 2.0
    assert reporter.tick() is False


def test_snapshot_uses_none_for_unknown_values(progress):
    reporter, _stream, _clock = progress
    snapshot = reporter.snapshot()
    assert snapshot["requested"] is None
    assert snapshot["bytes_done"] is None
    assert snapshot["bytes_total"] is None
    assert snapshot["ready"] is False
    assert snapshot["stage"] == "Preflight" or snapshot["stage"] is None


def test_snapshot_after_ready_is_machine_readable(progress):
    reporter, _stream, clock = progress
    reporter.stage("Ready")
    clock.now += 12
    reporter.finish("Ready", "A2S answered")
    snapshot = reporter.snapshot()
    assert snapshot["ready"] is True
    assert snapshot["stage"] == "Ready"
    assert snapshot["stage_index"] == 2
    assert snapshot["stage_total"] == 6
    assert snapshot["elapsed"] == pytest.approx(12.0)


def test_sanitize_strips_control_characters_and_bounds_length():
    assert sanitize("a\rb\nc\x00d\x1b[31m") .startswith("a b c")
    assert len(sanitize("x" * 500)) <= 160
    assert sanitize(None) == ""


def test_format_duration():
    assert format_duration(None) == "--:--"
    assert format_duration(0) == "00:00"
    assert format_duration(92) == "01:32"
    assert format_duration(3700) == "1:01:40"


def test_update_callback_fires_for_each_printed_line():
    calls = {"n": 0}
    reporter = StartupProgress(Logger("info", stream=io.StringIO()))
    reporter.on_update = lambda: calls.__setitem__("n", calls["n"] + 1)
    reporter.begin(2)
    reporter.stage("Preflight")
    assert calls["n"] == 1


def test_update_callback_failure_does_not_break_the_stage():
    reporter = StartupProgress(Logger("info", stream=io.StringIO()))
    reporter.begin(2)

    def boom() -> None:
        raise RuntimeError("state write failed")

    reporter.on_update = boom
    reporter.stage("Preflight")  # must not raise
