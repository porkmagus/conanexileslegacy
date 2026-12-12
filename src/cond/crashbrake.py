"""Crash-loop brake that survives an external container restart.

The in-memory counter in the daemon stops automation after a burst of crashes,
but an external auto-healer (Arcane, Portainer, ``docker restart``) starts a new
process with a fresh counter. This module persists the crash timestamps and the
brake decision so the loop cannot be reset by restarting the container.

Recovery is explicit: ``conand crash-brake reset``. The lock also expires on its
own once every recorded crash is older than the window, so a server that is
restarted hours later is not trapped by an old decision.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .log import Logger

SCHEMA = 1
DEFAULT_WINDOW = 1800.0
DEFAULT_MAX_CRASHES = 5


@dataclass
class CrashState:
    schema: int = SCHEMA
    crashes: list[float] = field(default_factory=list)
    locked: bool = False
    locked_at: float | None = None
    reason: str = ""
    updated_at: float = 0.0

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
        return cls(
            schema=int(payload.get("schema") or SCHEMA),
            crashes=crashes,
            locked=bool(payload.get("locked")),
            locked_at=float(payload["locked_at"]) if payload.get("locked_at") else None,
            reason=str(payload.get("reason") or ""),
            updated_at=float(payload.get("updated_at") or 0.0),
        )


class CrashBrake:
    def __init__(
        self,
        path: Path,
        log: Logger,
        *,
        window: float = DEFAULT_WINDOW,
        max_crashes: int = DEFAULT_MAX_CRASHES,
        clock=time.time,
    ) -> None:
        self.path = path
        self.log = log
        self.window = window
        self.max_crashes = max_crashes
        self.clock = clock

    # ---- persistence ----------------------------------------------------
    def load(self) -> CrashState:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return CrashState()
        except (OSError, ValueError) as error:
            self.log.warn("crash-brake state is unreadable; starting a new window", reason=str(error))
            return CrashState()
        if not isinstance(payload, dict) or int(payload.get("schema") or 0) != SCHEMA:
            self.log.warn("crash-brake state has an unsupported schema; starting a new window")
            return CrashState()
        return CrashState.from_dict(payload)

    def _write(self, state: CrashState) -> None:
        state.schema = SCHEMA
        state.updated_at = self.clock()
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
        if state.locked and (not state.crashes or now - (state.locked_at or 0) >= self.window):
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

    def record(self, now: float | None = None) -> tuple[int, bool]:
        """Record one crash. Returns (crashes in window, brake locked)."""
        moment = self.clock() if now is None else now
        state = self._pruned(self.load())
        state.crashes.append(moment)
        state.crashes = [stamp for stamp in state.crashes if moment - stamp < self.window]
        count = len(state.crashes)
        if count >= self.max_crashes and not state.locked:
            state.locked = True
            state.locked_at = moment
            state.reason = f"{count} crashes within {int(self.window / 60)} minutes"
        self._write(state)
        return count, state.locked

    def reset(self, reason: str = "operator reset") -> None:
        state = CrashState(reason=reason)
        self._write(state)
        self.log.info("crash-loop brake reset", reason=reason)

