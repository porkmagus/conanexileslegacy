"""Crash-loop brake that survives an external container restart.

The in-memory counter in the daemon stops automation after a burst of crashes,
but an external auto-healer (Arcane, Portainer, ``docker restart``) starts a new
process with a fresh counter. This module persists the crash timestamps and the
brake decision so the loop cannot be reset by restarting the container.

Two operator choices exist, and both are configuration, not documentation:

``CRASH_BRAKE_ENABLED=true`` (default)
    A burst of ``CRASH_BRAKE_MAX_CRASHES`` crashes inside
    ``CRASH_BRAKE_WINDOW_SECONDS`` locks automatic restarts. The lock persists,
    so restarting the container does not reset it. ``conand crash-brake reset``
    (optionally with ``--resume``) is the supported recovery.

``CRASH_BRAKE_ENABLED=false``
    Unattended hosting: a previously persisted lock is ignored, restarts
    continue with bounded exponential backoff, and every crash is still
    recorded. A fatal configuration, branch, integrity or permission failure
    is *not* affected — that path never reaches this module.

Crash evidence is separate from the brake decision. :meth:`CrashBrake.archive`
keeps a bounded ring of one-line records so a reset or a disabled brake never
erases what happened.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .log import Logger

SCHEMA = 2
DEFAULT_WINDOW = 1800.0
DEFAULT_MAX_CRASHES = 5
# One-line historical records, oldest first. Bounded so the state file cannot
# grow without limit on a long-running host.
MAX_HISTORY = 50


@dataclass
class CrashState:
    schema: int = SCHEMA
    crashes: list[float] = field(default_factory=list)
    locked: bool = False
    locked_at: float | None = None
    reason: str = ""
    updated_at: float = 0.0
    # Historical evidence: never cleared by a reset and never by disabling the
    # brake. Each entry is {"at": epoch, "exit": code|None, "detail": "…"}.
    history: list[dict[str, Any]] = field(default_factory=list)
    # Last applied policy, so status can report what the runtime actually used
    # even when the environment changed since the crashes happened.
    max_crashes: int | None = None
    window_seconds: float | None = None
    enabled: bool | None = None
    resets: int = 0
    last_reset_at: float | None = None
    last_reset_request: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CrashState:
        crashes: list[float] = []
        for value in payload.get("crashes") or []:
            try:
                crashes.append(float(value))
            except (TypeError, ValueError):
                continue
        history: list[dict[str, Any]] = []
        for entry in payload.get("history") or []:
            if isinstance(entry, dict):
                history.append(entry)
        return cls(
            schema=int(payload.get("schema") or SCHEMA),
            crashes=crashes,
            locked=bool(payload.get("locked")),
            locked_at=float(payload["locked_at"]) if payload.get("locked_at") else None,
            reason=str(payload.get("reason") or ""),
            updated_at=float(payload.get("updated_at") or 0.0),
            history=history[-MAX_HISTORY:],
            max_crashes=_opt_int(payload.get("max_crashes")),
            window_seconds=_opt_float(payload.get("window_seconds")),
            enabled=payload.get("enabled") if isinstance(payload.get("enabled"), bool) else None,
            resets=int(payload.get("resets") or 0),
            last_reset_at=float(payload["last_reset_at"]) if payload.get("last_reset_at") else None,
            last_reset_request=payload.get("last_reset_request") or None,
        )


def _opt_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class CrashBrake:
    def __init__(
        self,
        path: Path,
        log: Logger,
        *,
        window: float = DEFAULT_WINDOW,
        max_crashes: int = DEFAULT_MAX_CRASHES,
        enabled: bool = True,
        clock=time.time,
    ) -> None:
        self.path = path
        self.log = log
        self.window = max(1.0, float(window))
        self.max_crashes = max(1, int(max_crashes))
        self.enabled = bool(enabled)
        self.clock = clock

    @property
    def policy(self) -> dict[str, Any]:
        """The one authoritative policy, shared by the daemon and the CLI."""
        return {
            "enabled": self.enabled,
            "max_crashes": self.max_crashes,
            "window_seconds": int(self.window),
        }

    # ---- persistence ----------------------------------------------------
    def load(self) -> CrashState:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return CrashState()
        except (OSError, ValueError) as error:
            self.log.warn("crash-brake state is unreadable; starting a new window", reason=str(error))
            return CrashState()
        if not isinstance(payload, dict) or int(payload.get("schema") or 0) not in (1, SCHEMA):
            self.log.warn("crash-brake state has an unsupported schema; starting a new window")
            return CrashState()
        state = CrashState.from_dict(payload)
        state.schema = SCHEMA
        return state

    def _write(self, state: CrashState) -> None:
        state.schema = SCHEMA
        state.updated_at = self.clock()
        state.max_crashes = self.max_crashes
        state.window_seconds = self.window
        state.enabled = self.enabled
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(state.as_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.path)

    # ---- decisions ------------------------------------------------------
    def _pruned(self, state: CrashState) -> CrashState:
        now = self.clock()
        state.crashes = [stamp for stamp in state.crashes if now - stamp < self.window]
        state.crashes = state.crashes[-max(self.max_crashes * 2, 10) :]
        # A disabled brake never blocks a launch — including a lock that was
        # persisted while it was still enabled. The history stays untouched so
        # the evidence of why it locked survives the opt-out.
        if state.locked and (not self.enabled or not state.crashes or now - (state.locked_at or 0) >= self.window):
            if not self.enabled:
                self.log.info(
                    "crash-loop brake is disabled by configuration; ignoring the persisted lock",
                    crashes=len(state.crashes),
                    locked_at=state.locked_at,
                )
            state.locked = False
            state.locked_at = None
            state.reason = ""
        return state

    def current(self) -> CrashState:
        """Read-only view: no file is written by a status query."""
        return self._pruned(self.load())

    def prune(self) -> CrashState:
        """Apply expiry and persist it (called once at startup)."""
        state = self._pruned(self.load())
        self._write(state)
        return state

    def status(self) -> CrashState:
        return self.current()

    def locked(self) -> bool:
        return self.current().locked

    def record(self, now: float | None = None, *, exit_code: int | None = None, detail: str = "") -> tuple[int, bool]:
        """Record one crash. Returns (crashes in window, brake locked).

        The crash is recorded even when the brake is disabled: the count is
        what drives the restart backoff, and the history is the evidence an
        operator needs after the fact.
        """
        moment = self.clock() if now is None else now
        state = self._pruned(self.load())
        state.crashes.append(moment)
        state.crashes = [stamp for stamp in state.crashes if moment - stamp < self.window]
        count = len(state.crashes)
        state.history.append(
            {
                "at": moment,
                "exit": exit_code if exit_code is not None else None,
                "detail": detail[:200],
            }
        )
        state.history = state.history[-MAX_HISTORY:]
        if self.enabled and count >= self.max_crashes and not state.locked:
            state.locked = True
            state.locked_at = moment
            state.reason = f"{count} crashes within {int(self.window / 60)} minutes"
        self._write(state)
        return count, state.locked

    def reset(
        self,
        reason: str = "operator reset",
        *,
        request_id: str | None = None,
    ) -> CrashState:
        """Clear the lockout and the window, keeping the historical evidence.

        The crash timestamps are dropped because they are what produces the
        restart backoff: an operator who fixed the cause wants the next attempt
        to be immediate. ``history`` and the crash-report directory are not
        touched.
        """
        state = self._pruned(self.load())
        state.crashes = []
        state.locked = False
        state.locked_at = None
        state.reason = reason[:200]
        state.resets += 1
        state.last_reset_at = self.clock()
        if request_id:
            state.last_reset_request = request_id
        self._write(state)
        self.log.info("crash-loop brake reset", reason=reason, resets=state.resets)
        return state

    def acknowledge(self, request_id: str, *, outcome: str, at: float | None = None) -> None:
        """Record the outcome of a reset request so the CLI can read it back."""
        state = self.load()
        state.last_reset_request = request_id
        state.reason = outcome[:200]
        state.updated_at = at or self.clock()
        self._write(state)
