"""The streaming subprocess pump.

The contract these tests defend:

* output is delivered *while* the child runs, not only after it exits;
* bare-CR progress records, fragmented writes, invalid UTF-8, NUL padding and
  overlong lines are all handled without raising and without unbounded memory;
* the batch contract (``run_command``) still returns everything a parser needs;
* a timeout or a stop request kills the whole process group promptly, including
  helpers the child spawned, and leaves nothing running.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from cond.fsutil import run_command, run_command_stream


def script(tmp_path: Path, body: str, name: str = "prog.py") -> list[str]:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def test_lines_arrive_before_the_child_exits(tmp_path):
    argv = script(
        tmp_path,
        "import sys, time\n"
        "print('first', flush=True)\n"
        "time.sleep(0.35)\n"
        "print('second', flush=True)\n",
    )
    seen: list[tuple[str, float]] = []
    started = time.monotonic()
    run_command_stream(argv, on_line=lambda line: seen.append((line, time.monotonic())), timeout=20)
    assert [line for line, _ in seen] == ["first", "second"]
    # The first line was observed well before the process finished.
    assert seen[0][1] - started < 0.25


def test_carriage_return_progress_records_are_split(tmp_path):
    argv = script(
        tmp_path,
        "import sys\n"
        "sys.stdout.write('progress: 10%\\rprogress: 55%\\rdone\\n')\n"
        "sys.stdout.flush()\n",
    )
    lines: list[str] = []
    run_command_stream(argv, on_line=lines.append, timeout=20)
    assert lines == ["progress: 10%", "progress: 55%", "done"]


def test_fragmented_and_unterminated_records_are_recovered(tmp_path):
    argv = script(
        tmp_path,
        "import sys, time\n"
        "sys.stdout.write('part')\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.05)\n"
        "sys.stdout.write('ial\\nsecond')\n"
        "sys.stdout.flush()\n",
    )
    lines: list[str] = []
    run_command_stream(argv, on_line=lines.append, timeout=20)
    # The trailing record has no terminator and must still be delivered.
    assert lines == ["partial", "second"]


def test_invalid_utf8_and_nul_bytes_do_not_raise(tmp_path):
    argv = script(
        tmp_path,
        "import sys\n"
        "sys.stdout.buffer.write(b'good\\n\\xff\\xfe broken \\x00 padded\\ntail\\n')\n"
        "sys.stdout.buffer.flush()\n",
    )
    lines: list[str] = []
    result = run_command_stream(argv, on_line=lines.append, timeout=20)
    assert result.ok
    assert lines[0] == "good"
    assert "broken" in lines[1]
    assert "\x00" not in lines[1]
    assert lines[-1] == "tail"


def test_overlong_line_is_truncated_and_flagged(tmp_path):
    argv = script(
        tmp_path,
        "import sys\n"
        "sys.stdout.write('x' * 50000 + '\\nshort\\n')\n"
        "sys.stdout.flush()\n",
    )
    lines: list[str] = []
    result = run_command_stream(argv, on_line=lines.append, timeout=20)
    assert result.truncated is True
    assert all(len(line) <= 8192 for line in lines)
    assert lines[-1] == "short"


def test_capture_is_bounded_even_under_a_flood(tmp_path):
    argv = script(
        tmp_path,
        "import sys\n"
        "line = 'y' * 200 + '\\n'\n"
        "for _ in range(20000):\n"
        "    sys.stdout.write(line)\n"
        "sys.stdout.flush()\n",
    )
    result = run_command_stream(argv, timeout=60, max_capture_bytes=64 * 1024)
    assert result.truncated is True
    assert len(result.captured) <= 64 * 1024 + 4096
    assert result.lines >= 20000


def test_batch_contract_still_returns_the_whole_output(tmp_path):
    argv = script(tmp_path, "print('alpha')\nprint('beta')\n")
    result = run_command(argv, timeout=20)
    assert result.ok
    assert "alpha" in result.output and "beta" in result.output


def test_timeout_kills_the_whole_process_group(tmp_path):
    pidfile = tmp_path / "child.pid"
    argv = script(
        tmp_path,
        "import pathlib, subprocess, sys, time\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"pathlib.Path({str(pidfile)!r}).write_text(str(helper.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n",
    )
    started = time.monotonic()
    result = run_command_stream(argv, timeout=0.8, idle_interval=0.1)
    assert result.timed_out is True
    assert result.cancelled is False
    assert time.monotonic() - started < 15
    helper_pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(helper_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:  # pragma: no cover - a leaked helper means the group kill failed
        raise AssertionError("the child's helper survived the group kill")


def test_stop_request_terminates_promptly(tmp_path):
    argv = script(
        tmp_path,
        "import time\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.05)\n",
    )
    state = {"calls": 0}

    def should_stop() -> bool:
        state["calls"] += 1
        return state["calls"] > 3

    started = time.monotonic()
    result = run_command_stream(
        argv,
        should_stop=should_stop,
        idle_interval=0.05,
        stop_grace=1.0,
        timeout=60,
    )
    assert result.cancelled is True
    assert result.timed_out is False
    assert time.monotonic() - started < 10


def test_idle_hook_fires_while_the_child_is_silent(tmp_path):
    argv = script(tmp_path, "import time\ntime.sleep(0.6)\nprint('done')\n")
    ticks = {"n": 0}

    def on_idle() -> None:
        ticks["n"] += 1

    result = run_command_stream(argv, on_idle=on_idle, idle_interval=0.1, timeout=20)
    assert result.ok
    assert ticks["n"] >= 3


def test_arguments_are_never_shell_interpolated(tmp_path):
    argv = script(tmp_path, "import sys\nprint('|'.join(sys.argv[1:]))\n")
    marker = tmp_path / "pwned"
    result = run_command(
        [*argv, f"; touch {marker}", "$(touch {marker})", "`touch {marker}`"],
        timeout=20,
    )
    assert not marker.exists()
    assert "touch" in result.output


def test_missing_binary_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_command_stream([str(tmp_path / "does-not-exist")], timeout=5)
