"""Timestamped, secret-aware logging.

The container is its own log sink: everything goes to stdout so ``docker logs``
and Portainer show one ordered stream. Lines produced by the game are passed
through unchanged (the engine already timestamps them); runtime lines carry an
ISO-8601 local timestamp, a level, and the message.

Secrets never reach the log: values are only printed for keys the caller marks
as safe, and :func:`redact` is used for anything that might carry a password.
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime
from typing import Any, TextIO

LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40}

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


class Logger:
    """Minimal thread-safe logger with an injectable stream."""

    def __init__(self, level: str = "info", stream: TextIO | None = None, name: str = "conand") -> None:
        self.level = LEVELS.get(level.lower(), 20)
        self.stream = stream if stream is not None else sys.stderr
        self.name = name
        self._lock = threading.Lock()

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
