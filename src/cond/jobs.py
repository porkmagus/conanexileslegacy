"""Bounded, single-flight background jobs for non-lifecycle work.

The supervision loop must keep answering health checks, crash handling,
countdowns and shutdown even when Steam is slow, a 60-pak pack is being hashed
or an archive is being compressed. Those tasks share one property: they do not
change the game process, the active mod generation, the maintenance plan or the
runtime state. They produce a value, and the supervisor decides what it means.

Design: **one** daemon thread, **one** job at a time, a bounded result channel.
No executor, no unbounded queue, no cancellation of a running call. A job is a
plain callable; it must be self-bounded (SteamCMD and the backup manager already
have timeouts). The worker never touches lifecycle state, so there is nothing to
cancel safely: a slow job delays only the *next* background job.

If a job is still running at shutdown, the worker is asked to stop and is joined
with a timeout. A running thread is never killed; callers that need strict
ordering (shutdown backups, maintenance) use :meth:`wait_idle` instead.
"""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .errors import ConanError
from .log import Logger

STEAM_CHECK = "steam-check"
MODS_CHECK = "mods-check"
BACKUP = "backup"

MAX_RESULTS = 16


@dataclass(frozen=True)
class JobResult:
    kind: str
    ok: bool
    value: Any = None
    error: str | None = None
    started_at: float = 0.0
    duration: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "ok": self.ok,
            "error": self.error,
            "started_at": self.started_at,
            "duration": round(self.duration, 3),
        }


class BackgroundWorker:
    """One thread, one job, bounded results."""

    def __init__(self, log: Logger, *, name: str = "conand-jobs", max_results: int = MAX_RESULTS) -> None:
        self.log = log
        self.name = name
        self._jobs: queue.Queue[tuple[str, Callable[[], Any]] | None] = queue.Queue(maxsize=1)
        self._results: queue.Queue[JobResult] = queue.Queue(maxsize=max_results)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._current: str | None = None
        self._closed = False
        self.completed = 0
        self.failed = 0

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._closed = False
            self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """Ask the worker to finish. Returns True when the thread has exited."""
        with self._lock:
            self._closed = True
            thread = self._thread
            if thread is None:
                return True
        # A no-op wake-up; the queue is bounded at one, so this cannot grow.
        with contextlib.suppress(queue.Full):
            self._jobs.put_nowait(None)
        thread.join(timeout)
        return not thread.is_alive()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._current is not None

    @property
    def current(self) -> str | None:
        with self._lock:
            return self._current

    def stats(self) -> dict[str, object]:
        with self._lock:
            return {
                "busy": self._current is not None,
                "job": self._current,
                "pending": self._jobs.qsize(),
                "completed": self.completed,
                "failed": self.failed,
            }

    # ---- work ------------------------------------------------------------
    def submit(self, kind: str, job: Callable[[], Any]) -> bool:
        """Queue one job. Returns False when busy or closed (single-flight)."""
        with self._lock:
            if self._closed or self._current is not None:
                return False
            try:
                self._jobs.put_nowait((kind, job))
            except queue.Full:
                return False
            self._current = kind
            return True

    def wait_idle(self, timeout: float) -> bool:
        """Wait until no job runs. Returns True when idle within ``timeout``."""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if not self.busy:
                return True
            time.sleep(0.05)
        return not self.busy

    def poll(self) -> list[JobResult]:
        """Drain finished results without blocking."""
        drained: list[JobResult] = []
        while True:
            try:
                drained.append(self._results.get_nowait())
            except queue.Empty:
                return drained

    # ---- internals -------------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._lock:
                closed = self._closed
            try:
                item = self._jobs.get(timeout=0.25)
            except queue.Empty:
                if closed:
                    return
                continue
            if item is None:
                if closed:
                    return
                continue
            kind, job = item
            started = time.monotonic()
            started_wall = time.time()
            try:
                value = job()
            except ConanError as error:
                result = JobResult(kind, False, error=error.message, started_at=started_wall)
            except Exception as error:
                self.log.error("background job crashed", job=kind, error=repr(error))
                result = JobResult(kind, False, error=repr(error), started_at=started_wall)
            else:
                result = JobResult(kind, True, value=value, started_at=started_wall)
            duration = time.monotonic() - started
            with self._lock:
                self._current = None
                if result.ok:
                    self.completed += 1
                else:
                    self.failed += 1
            self._push(replace(result, duration=duration))

    def _push(self, result: JobResult) -> None:
        try:
            self._results.put_nowait(result)
            return
        except queue.Full:
            pass
        # Drop the oldest result rather than block the worker. The supervisor may
        # miss a stale notification, but it can never deadlock it.
        with contextlib.suppress(queue.Empty):
            self._results.get_nowait()
        with contextlib.suppress(queue.Full):
            self._results.put_nowait(result)
