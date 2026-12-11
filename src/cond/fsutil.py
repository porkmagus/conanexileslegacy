"""Small filesystem and process helpers shared by the runtime."""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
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


def run_command(
    argv: Sequence[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    stdin_text: str | None = None,
) -> CommandResult:
    """Run a command in its own session and return combined output.

    The child gets its own process group so a timeout kills everything it
    spawned (SteamCMD forks helpers). A missing binary is a ``FileNotFoundError``
    so callers can report configuration errors precisely.
    """
    process = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
        cwd=str(cwd) if cwd else None,
        start_new_session=True,
    )
    timed_out = False
    try:
        output, _ = process.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(process, signal.SIGKILL)
        try:
            output, _ = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - very unlikely
            output = ""
    return CommandResult(
        argv=list(argv),
        returncode=process.returncode if process.returncode is not None else -1,
        output=output or "",
        timed_out=timed_out,
    )


def _kill_group(process: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(process.pid), sig)
    except ProcessLookupError:
        pass
    except OSError:  # pragma: no cover - not a group leader
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(sig)
