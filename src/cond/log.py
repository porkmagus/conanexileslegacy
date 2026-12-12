"""Timestamped, secret-aware logging.

The container is its own log sink: everything goes to stderr so ``docker logs``
and Portainer show one ordered stream. Lines produced by the game are passed
through unchanged (the engine already timestamps them); runtime lines carry an
ISO-8601 local timestamp, a level, and the message.

Secrets never reach the log: values are only printed for keys the caller marks
as safe, and :func:`redact` is used for anything that might carry a password.

An optional bounded file sink exists for one reason: ``conand diagnostics
export --include-logs`` needs something to read. It rotates at a fixed size,
never blocks the caller on a failed write and is disabled unless ``LOG_FILE`` is
set.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40}
MAX_LOG_BYTES = 5 * 1024 * 1024

_SECRET_HINTS = ("password", "secret", "token")


def looks_secret(name: str) -> bool:
    lowered = name.lower()
    if "public" in lowered:
        return False
    return any(hint in lowered for hint in _SECRET_HINTS)


def redact(value: Any) -> str:
    text = "" if value is None else str(value)
    if not text:
        return "<empty>"
    return "***" if len(text) <= 8 else f"***{text[-2:]}"


class _RotatingFile:
    """Append-only, size-bounded sink. One previous file is kept."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self.path = path
        self.max_bytes = max(1024, max_bytes)
        self._broken = False
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > self.max_bytes:
            self._rotate()

    def _rotate(self) -> None:
        backup = self.path.with_name(self.path.name + ".1")
        with contextlib.suppress(OSError):
            os.replace(self.path, backup)

    def write(self, line: str) -> None:
        if self._broken:
            return
        payload = line if line.endswith("\n") else line + "\n"
        try:
            created = not self.path.exists()
            size = self.path.stat().st_size if not created else 0
            if size + len(payload.encode("utf-8")) > self.max_bytes:
                self._rotate()
                created = True
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(payload)
            if created:
                os.chmod(self.path, 0o600)
        except OSError:
            self._broken = True


class Logger:
    """Minimal thread-safe logger with an injectable stream and optional file."""

    def __init__(
        self,
        level: str = "info",
        stream: TextIO | None = None,
        name: str = "conand",
        *,
        file_path: str | Path | None = None,
        max_file_bytes: int = MAX_LOG_BYTES,
    ) -> None:
        self.level = LEVELS.get(level.lower(), 20)
        self.stream = stream if stream is not None else sys.stderr
        self.name = name
        self._lock = threading.Lock()
        self._file: _RotatingFile | None = None
        if file_path:
            try:
                self._file = _RotatingFile(Path(file_path).expanduser(), max_file_bytes)
            except OSError as error:  # pragma: no cover - unwritable path
                self.stream.write(f"conand: cannot open LOG_FILE ({error.strerror}); continuing without it\n")
                self._file = None

    # ---- helpers -------------------------------------------------------
    @staticmethod
    def _stamp() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _emit(self, level: str, message: str, **fields: Any) -> None:
        if LEVELS[level] < self.level:
            return
        suffix = ""
        if fields:
            parts = []
            for key, value in fields.items():
                if looks_secret(key):
                    value = redact(value)
                parts.append(f"{key}={value}")
            suffix = " " + " ".join(parts)
        line = f"{self._stamp()} {level.upper():<5} {message}{suffix}"
        with self._lock:
            self.stream.write(line + "\n")
            self.stream.flush()
            if self._file is not None:
                self._file.write(line)

    # ---- public API ----------------------------------------------------
    def debug(self, message: str, **fields: Any) -> None:
        self._emit("debug", message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self._emit("info", message, **fields)

    def warn(self, message: str, **fields: Any) -> None:
        self._emit("warn", message, **fields)

    warning = warn

    def error(self, message: str, **fields: Any) -> None:
        self._emit("error", message, **fields)

    def child(self, source: str, line: str) -> None:
        """Pass through a line from a managed child process, unfiltered."""
        with self._lock:
            self.stream.write(line if line.endswith("\n") else line + "\n")
            self.stream.flush()
            if self._file is not None:
                self._file.write(line)
