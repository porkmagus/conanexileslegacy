"""Small filesystem and process helpers shared by the runtime."""

from __future__ import annotations

import codecs
import contextlib
import errno
import os
import re
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path


# --------------------------------------------------------------------------
# locks
# --------------------------------------------------------------------------
@contextlib.contextmanager
def file_lock(path: Path, timeout: float = 300.0, poll: float = 0.25) -> Iterator[None]:
    """Exclusive advisory lock, released automatically on process death.

    ``flock`` is used instead of a PID file because the kernel drops the lock
    when the holder dies, which is exactly the semantics needed for "never run
    two SteamCMD updates at once" and "restore only while nothing is running".
    """
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    # The descriptor is intentionally held for the lifetime of the lock.
    handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for lock {path}") from None
                time.sleep(poll)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        with contextlib.suppress(OSError):  # pragma: no cover - best effort on interpreter exit
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def lock_is_held(path: Path) -> bool:
    """Return True when another process holds ``path``."""
    import fcntl

    if not path.exists():
        return False
    with open(path, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False


# --------------------------------------------------------------------------
# space and sizes
# --------------------------------------------------------------------------
def free_bytes(path: Path) -> int:
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    usage = shutil.disk_usage(target)
    return usage.free


def free_gb(path: Path) -> float:
    return free_bytes(path) / (1024**3)


def dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def human_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}TiB"  # pragma: no cover - unreachable


# --------------------------------------------------------------------------
# process execution
# --------------------------------------------------------------------------
@dataclass
class CommandResult:
    argv: list[str]
    returncode: int
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


# --------------------------------------------------------------------------
# streaming process execution
# --------------------------------------------------------------------------
READ_CHUNK = 64 * 1024
# A single logical line longer than this is a sign of a runaway process (or a
# binary blob on stdout); it is truncated and the rest of the line discarded so
# one process cannot allocate an unbounded string.
MAX_LINE = 8192
# The capture buffer exists for consumers that must parse complete metadata
# (``app_info_print``). SteamCMD's app block is a few hundred KiB; 8 MiB is a
# generous ceiling that still fails closed instead of exhausting memory.
MAX_CAPTURE_BYTES = 8 * 1024 * 1024
TAIL_LINES = 200

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@dataclass
class StreamResult:
    """Outcome of :func:`run_command_stream`.

    ``captured`` holds the cleaned text (unless capture was disabled),
    ``truncated`` says the capture or a line hit its bound, and ``cancelled``
    says the caller's ``should_stop`` callback ended the run.
    """

    argv: list[str] = field(default_factory=list)
    returncode: int = -1
    lines: int = 0
    captured: str = ""
    tail: str = ""
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


class _LineSplitter:
    """Split a byte stream into bounded, cleaned logical lines.

    Handles newline, CRLF and bare-CR records (SteamCMD rewrites its progress
    with CR), fragmented reads, invalid UTF-8 and overlong lines.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""
        self._dropping = False
        self.truncated = False
        self.lines = 0

    def feed(self, chunk: bytes) -> list[str]:
        text = self._decoder.decode(chunk, False)
        if not text:
            return []
        self._buffer += text
        out: list[str] = []
        while True:
            cut = _first_terminator(self._buffer)
            if cut is None:
                if len(self._buffer) > MAX_LINE:
                    self.truncated = True
                    if not self._dropping:
                        out.append(self._clean(self._buffer[:MAX_LINE]))
                    self._dropping = True
                    self._buffer = ""
                return out
            head, self._buffer = self._buffer[:cut], self._buffer[cut:].lstrip("\r\n")
            if self._dropping:
                # The tail of a discard is not a record of its own.
                self._dropping = False
                continue
            if head:
                if len(head) > MAX_LINE:
                    # A complete but absurdly long record is bounded too: one
                    # record must never allocate an unbounded string.
                    self.truncated = True
                    head = head[:MAX_LINE]
                out.append(self._clean(head))

    def flush(self) -> list[str]:
        """Return the trailing record that had no terminator."""
        text = self._decoder.decode(b"", True)
        if text:
            self._buffer += text
        out: list[str] = []
        if self._buffer and not self._dropping:
            out.append(self._clean(self._buffer[:MAX_LINE]))
        self._buffer = ""
        return out

    def _clean(self, line: str) -> str:
        self.lines += 1
        if "\x00" in line or "\x1b" in line:
            line = _ANSI.sub("", line).replace("\x00", "")
        return line


def _first_terminator(text: str) -> int | None:
    newline = text.find("\n")
    carriage = text.find("\r")
    if newline == -1:
        return None if carriage == -1 else carriage
    if carriage == -1:
        return newline
    return min(newline, carriage)


def run_command_stream(
    argv: Sequence[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    stdin_text: str | None = None,
    on_line: Callable[[str], None] | None = None,
    on_idle: Callable[[], None] | None = None,
    idle_interval: float = 1.0,
    should_stop: Callable[[], bool] | None = None,
    capture: bool = True,
    max_capture_bytes: int = MAX_CAPTURE_BYTES,
    stop_grace: float = 10.0,
) -> StreamResult:
    """Run a command, draining its output as it arrives.

    The child gets its own process group so a timeout or a stop request kills
    everything it spawned (SteamCMD forks helpers). Pipes are drained
    continuously, so a chatty child can never block on a full pipe, and the
    caller's ``on_line``/``on_idle`` hooks are only ever called from this
    thread — consumers cannot stall the read loop because they run in it.

    ``should_stop`` is polled at least once per ``idle_interval`` seconds so a
    SIGTERM is honoured promptly even during a first install: the group gets
    SIGTERM first, then SIGKILL after ``stop_grace``.
    """
    if not argv:
        raise ValueError("argv must not be empty")
    process = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        cwd=str(cwd) if cwd else None,
        start_new_session=True,
    )
    if stdin_text is not None and process.stdin is not None:
        with contextlib.suppress(OSError, ValueError):
            process.stdin.write(stdin_text.encode("utf-8"))
            process.stdin.close()

    splitter = _LineSplitter()
    captured: list[str] = []
    captured_bytes = 0
    tail: list[str] = []
    result = StreamResult(argv=list(argv))
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    stopping_at: float | None = None
    stop_signalled = False
    cancel_seen = False
    selector = selectors.DefaultSelector()
    stdout = process.stdout
    assert stdout is not None
    selector.register(stdout, selectors.EVENT_READ)

    def _record(line: str) -> None:
        nonlocal captured_bytes
        if on_line is not None:
            with contextlib.suppress(Exception):  # a bad sink must not kill the pump
                on_line(line)
        tail.append(line)
        if len(tail) > TAIL_LINES:
            del tail[: len(tail) - TAIL_LINES]
        if not capture:
            return
        if captured_bytes >= max_capture_bytes:
            result.truncated = True
            return
        encoded = len(line) + 1
        if captured_bytes + encoded > max_capture_bytes:
            result.truncated = True
            remaining = max_capture_bytes - captured_bytes
            if remaining > 0:
                captured.append(line[:remaining])
                captured_bytes += remaining
            return
        captured.append(line)
        captured_bytes += encoded

    try:
        while True:
            if should_stop is not None and should_stop():
                cancel_seen = True
                if not stop_signalled:
                    stop_signalled = True
                    stopping_at = time.monotonic()
                    _kill_group(process, signal.SIGTERM)
                elif (
                    stopping_at is not None
                    and time.monotonic() - stopping_at >= stop_grace
                    and process.poll() is None
                ):
                    _kill_group(process, signal.SIGKILL)
            if deadline is not None and time.monotonic() >= deadline:
                result.timed_out = True
                _kill_group(process, signal.SIGKILL)
                deadline = None
                stopping_at = time.monotonic()
                stop_signalled = True

            wait = idle_interval
            if deadline is not None:
                wait = max(0.0, min(wait, deadline - time.monotonic()))
            events = selector.select(wait)
            if not events:
                if on_idle is not None:
                    with contextlib.suppress(Exception):
                        on_idle()
                if process.poll() is not None:
                    # Drain whatever is still buffered, then stop.
                    with contextlib.suppress(OSError, ValueError):
                        remainder = stdout.read()
                        for line in splitter.feed(remainder or b""):
                            _record(line)
                    break
                continue
            chunk = os.read(stdout.fileno(), READ_CHUNK)
            if not chunk:
                break
            for line in splitter.feed(chunk):
                _record(line)
        for line in splitter.flush():
            _record(line)
    finally:
        selector.close()
        with contextlib.suppress(OSError, ValueError):
            stdout.close()
        result.returncode = _reap(process)

    result.lines = splitter.lines
    result.truncated = result.truncated or splitter.truncated
    result.cancelled = cancel_seen
    result.tail = "\n".join(tail)
    if capture:
        result.captured = "\n".join(captured) + ("\n" if captured else "")
    return result


def _reap(process: subprocess.Popen, timeout: float = 20.0) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:  # pragma: no cover - child ignores SIGKILL
        _kill_group(process, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            return process.wait(timeout=5)
        return -1


def run_command(
    argv: Sequence[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    stdin_text: str | None = None,
) -> CommandResult:
    """Run a command in its own session and return the combined output.

    This is the batch contract: it returns only when the child exits, and the
    text it returns is everything the child wrote. Long-running commands that
    need live progress use :func:`run_command_stream` directly; the semantics
    for consumers that must parse complete metadata (app info) are unchanged.
    """
    stream = run_command_stream(
        argv,
        timeout=timeout,
        env=env,
        cwd=cwd,
        stdin_text=stdin_text,
        capture=True,
    )
    return CommandResult(
        argv=list(argv),
        returncode=stream.returncode,
        output=stream.captured,
        timed_out=stream.timed_out,
    )


def _kill_group(process: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(process.pid), sig)
        return
    except (ProcessLookupError, OSError):
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        process.send_signal(sig)
