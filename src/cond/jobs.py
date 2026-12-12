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

    def __init__(
        self,
        log: Logger,
        *,
        name: str = "conand-jobs",
        max_results: int = MAX_RESULTS,
        on_drop: Callable[[JobResult], None] | None = None,
    ) -> None:
        self.log = log
        self.name = name
        self._jobs: queue.Queue[tuple[str, Callable[[], Any]] | None] = queue.Queue(maxsize=1)
        self._results: queue.Queue[JobResult] = queue.Queue(maxsize=max_results)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._current: str | None = None
        self._completing = False
        self._closed = False
        # Called for every result the channel cannot carry, so the owner can
        # release whatever the result still holds (staging copies, temp files).
        self._on_drop = on_drop
        self.completed = 0
        self.failed = 0

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._closed = False
            # A stop() that raced a dead thread can leave its wake-up sentinel
            # behind; a stale item would occupy the one-slot queue and swallow
            # the next real submission. Start from a clean slate every time.
            while True:
                try:
                    self._jobs.get_nowait()
                except queue.Empty:
                    break
            self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """Ask the worker to finish. Returns True when the thread has exited."""
        with self._lock:
            self._closed = True
            thread = self._thread
            if thread is None or not thread.is_alive():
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
        """Wait until no job runs and the last result is published.

        Returns True when idle within ``timeout``. Idle means the in-flight slot
        is free *and* the completion has reached the result channel, so a
        caller that polls after ``wait_idle`` can never miss the result of a job
        that finished.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if self._idle():
                return True
            time.sleep(0.05)
        return self._idle()

    def _idle(self) -> bool:
        with self._lock:
            return self._current is None and not self._completing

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
            self._execute(*item)

    def _execute(self, kind: str, job: Callable[[], Any]) -> None:
        """Run one job and publish its result whatever the job throws.

        The completion bookkeeping lives in ``finally``: even a job that escapes
        as a non-``Exception`` ``BaseException`` (``SystemExit`` and friends)
        must free the in-flight slot and leave a failure result behind instead
        of wedging the worker forever.
        """
        started = time.monotonic()
        started_wall = time.time()
        result: JobResult | None = None
        try:
            try:
                value = job()
            except ConanError as error:
                result = JobResult(kind, False, error=error.message, started_at=started_wall)
            except (Exception, SystemExit) as error:
                self.log.error("background job crashed", job=kind, error=repr(error))
                result = JobResult(kind, False, error=repr(error), started_at=started_wall)
            else:
                result = JobResult(kind, True, value=value, started_at=started_wall)
        finally:
            if result is None:
                result = JobResult(
                    kind,
                    False,
                    error="job aborted by a non-Exception escape",
                    started_at=started_wall,
                )
            self._complete(result, time.monotonic() - started)

    def _complete(self, result: JobResult, duration: float) -> None:
        # _current is cleared before the push: a result is only published once
        # its in-flight slot is free, so it can never be observed as the answer
        # to a submission that has not run yet. wait_idle covers the window
        # between the two steps via _completing.
        with self._lock:
            self._completing = True
            self._current = None
            if result.ok:
                self.completed += 1
            else:
                self.failed += 1
        try:
            self._push(replace(result, duration=duration))
        finally:
            with self._lock:
                self._completing = False

    def _push(self, result: JobResult) -> None:
        try:
            self._results.put_nowait(result)
            return
        except queue.Full:
            pass
        # Drop the oldest result rather than block the worker. The supervisor may
        # miss a stale notification, but it can never deadlock it. Nothing is
        # dropped silently: every evicted or rejected result is logged and handed
        # to the owner so it can release whatever the result still holds.
        evicted: JobResult | None = None
        with contextlib.suppress(queue.Empty):
            evicted = self._results.get_nowait()
        accepted = False
        with contextlib.suppress(queue.Full):
            self._results.put_nowait(result)
            accepted = True
        self._report_drop(evicted, "evicted")
        if not accepted:
            self._report_drop(result, "rejected")

    def _report_drop(self, result: JobResult | None, why: str) -> None:
        if result is None:
            return
        self.log.warn(
            "background result dropped to keep the channel bounded",
            job=result.kind,
            why=why,
            hint="the supervisor polls every tick; this only happens when results are never drained",
        )
        if self._on_drop is not None:
            self._on_drop(result)
