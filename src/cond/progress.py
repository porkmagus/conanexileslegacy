"""Live, bounded startup progress for humans watching a container log.

The container log is the only UI most operators have. Before this module the
runtime printed one line when a stage started and nothing until it ended, so a
four-minute SteamCMD transfer, a 49-item Workshop batch or a slow world load was
indistinguishable from a hang. This module owns the formatting and the
throttling so every caller emits the same shapes.

Rules it enforces:

* **Nothing is invented.** Byte counts, percentages and ETAs are only printed
  when SteamCMD printed authoritative counters; otherwise the line says
  ``batch running`` or omits the field. Unknown is ``None``, never zero.
* **Bounded output.** One line per stage, one line per Workshop item, one
  heartbeat per idle window, and progress percentages are rate limited so an
  output flood cannot turn into a log flood.
* **Cheap.** Every method is a handful of comparisons; ``tick()`` is safe to
  call from the SteamCMD read loop and from the supervision loop.
* **Machine readable too.** :meth:`StartupProgress.snapshot` returns the
  additive ``startup`` block that ends up in the runtime state file, so
  ``conand status --json`` can report the same facts without parsing text.

Stage names are declared by the caller in the order it actually runs them; this
module never decides that a stage verified something.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .log import Logger

# A silent SteamCMD or a slow world load is normal. Twelve seconds is short
# enough to look alive in Portainer and long enough not to bury a real line.
HEARTBEAT_SECONDS = 12.0
# Progress percentages are emitted at most once per this interval...
PROGRESS_INTERVAL = 15.0
# ...or immediately when the transfer crosses a new 10% boundary.
PROGRESS_BUCKET = 10
MAX_LABEL = 120
MAX_DETAIL = 160


def format_duration(seconds: float | None) -> str:
    """``01:32`` style elapsed time. Unknown prints as ``--:--``."""
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    if total >= 3600:
        return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"
    return f"{total // 60:02d}:{total % 60:02d}"


def sanitize(text: object, limit: int = MAX_DETAIL) -> str:
    """One line, printable, bounded.

    SteamCMD and the engine emit CR, ANSI escapes, NUL padding and (under Wine)
    stray bytes. A log line must never contain a raw terminal control sequence
    and must never be unbounded.
    """
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    cleaned = "".join(
        ch if ch.isprintable() and ch not in "\r\n\t" else " "
        for ch in raw
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _human_bytes(value: int | float | None) -> str:
    if value is None:
        return "?"
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(amount) < 1024 or unit == "TiB":
            return f"{amount:.1f}{unit}" if unit != "B" else f"{int(amount)}B"
        amount /= 1024
    return f"{amount:.1f}TiB"  # pragma: no cover - unreachable


@dataclass(frozen=True)
class SteamEvent:
    """One parsed SteamCMD observation.

    ``kind`` is one of ``app-progress`` (transfer counters), ``app-done``
    (installation finished), ``item-start``, ``item-done``, ``item-error``,
    ``batch`` (a batch invocation started) or ``message`` (a sanitized line
    worth repeating verbatim).
    """

    kind: str
    percent: float | None = None
    bytes_done: int | None = None
    bytes_total: int | None = None
    item_id: int | None = None
    detail: str = ""


@dataclass
class StartupProgress:
    """Formatter and rate limiter for the ``[STARTUP …]`` log family."""

    log: Logger
    heartbeat_seconds: float = HEARTBEAT_SECONDS
    progress_interval: float = PROGRESS_INTERVAL
    clock: Callable[[], float] = field(default=time.monotonic)
    wall: Callable[[], float] = field(default=time.time)
    # Called after every printed line so the owner can publish the snapshot to
    # the state file; it must be cheap and must never raise through.
    on_update: Callable[[], None] | None = None

    # ---- lifecycle state ------------------------------------------------
    stage_total: int = 0
    stage_index: int = 0
    stage_name: str = ""
    started_mono: float = 0.0
    started_wall: float = 0.0
    stage_started_mono: float = 0.0
    finished: bool = False
    ready: bool = False
    error: str | None = None
    retry_at: float | None = None
    # ---- last observed activity ----------------------------------------
    last_activity: str = ""
    last_activity_mono: float = 0.0
    last_emit_mono: float = 0.0
    # ---- counters -------------------------------------------------------
    items_total: int | None = None
    items_done: int = 0
    item_order: list[int] = field(default_factory=list)
    requested: int | None = None
    resolved: int = 0
    cached: int = 0
    downloaded: int = 0
    failed: int = 0
    bytes_done: int | None = None
    bytes_total: int | None = None
    previous_elapsed: float | None = None
    # ---- throttles ------------------------------------------------------
    _progress_bucket: int = -1
    _progress_mono: float = 0.0
    _heartbeats: int = 0
    _batch_note: str = ""

    # ------------------------------------------------------------------
    # construction helpers
    # ------------------------------------------------------------------
    def __post_init__(self) -> None:
        now = self.clock()
        if not self.started_mono:
            self.started_mono = now
            self.started_wall = self.wall()
            self.stage_started_mono = now
            self.last_emit_mono = now

    @property
    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started_mono)

    @property
    def stage_elapsed(self) -> float:
        return max(0.0, self.clock() - self.stage_started_mono)

    # ------------------------------------------------------------------
    # stages
    # ------------------------------------------------------------------
    def begin(self, total: int) -> None:
        """Declare how many stages will run. Call before the first stage."""
        self.stage_total = max(0, int(total))
        self.stage_index = 0
        self.started_mono = self.clock()
        self.started_wall = self.wall()
        self.last_emit_mono = self.started_mono
        self.finished = False

    def stage(self, name: str, detail: str = "") -> None:
        """Enter the next stage and print its line.

        The line carries how long the *previous* stage took, because that is
        the number an operator wants while waiting for the next one.
        """
        self.previous_elapsed = self.stage_elapsed if self.stage_index else None
        self.stage_index += 1
        self.stage_name = sanitize(name, MAX_LABEL)
        self.stage_started_mono = self.clock()
        # A new stage re-arms heartbeats: after a relaunch the log must come
        # alive again rather than stay quiet because the server was once ready.
        self.finished = False
        parts = [self.stage_name]
        if detail:
            parts.append(sanitize(detail))
        if self.previous_elapsed is not None:
            parts.append(f"{self.previous_elapsed:.1f}s")
        counter = (
            f"[STARTUP {self.stage_index}/{self.stage_total}]"
            if self.stage_total
            else f"[STARTUP {self.stage_index}]"
        )
        self._emit(f"{counter} " + " | ".join(parts))

    def note(self, prefix: str, text: str) -> None:
        """A one-off grouped line, e.g. ``[WORKSHOP] 49/49 resolved | …``."""
        self._emit(f"[{sanitize(prefix, 16)}] {sanitize(text, 400)}")

    def expect_items(
        self,
        total: int,
        *,
        requested: int | None = None,
        order: list[int] | None = None,
        cached: int | None = None,
    ) -> None:
        """Declare the size (and identity order) of the item batch about to run."""
        self.items_total = total or None
        self.items_done = 0
        self.downloaded = 0
        self.failed = 0
        if order:
            self.item_order = list(order)
        if requested is not None:
            self.requested = requested
        if cached is not None:
            self.cached = cached

    def item(self, index: int, total: int, label: str, detail: str = "") -> None:
        """One per-item line: ``[WORKSHOP 12/49] <label> | downloading``."""
        self.items_total = total if total else self.items_total
        suffix = f" | {sanitize(detail)}" if detail else ""
        self._emit(f"[WORKSHOP {index}/{total}] {sanitize(label, MAX_LABEL)}{suffix}")
        self.activity(f"{label} {detail}".strip())

    def workshop_summary(
        self,
        *,
        resolved: int,
        total: int,
        cached: int,
        failed: int,
        detail: str = "",
    ) -> None:
        """Final grouped line for the Workshop stage.

        ``cached`` counts items whose content SteamCMD already held before this
        run; ``transferred`` is the remainder. Neither is a verification claim —
        the generation hash is the verification and it is reported separately.
        """
        parts = [f"{resolved}/{total} resolved"]
        if cached:
            parts.append(f"{cached} already local (no transfer)")
        pending = max(0, total - cached)
        if pending:
            parts.append(f"{pending} transferred")
        parts.append(f"{failed} failed")
        if detail:
            parts.append(detail)
        self.resolved = resolved
        self.note("WORKSHOP", " | ".join(parts))

    def activity(self, text: str) -> None:
        """Record what just happened, for the next heartbeat. Prints nothing."""
        self.last_activity = sanitize(text, MAX_DETAIL)
        self.last_activity_mono = self.clock()

    def fail(self, message: str) -> None:
        self.error = sanitize(message, 300)

    def finish(self, name: str = "Ready", detail: str = "") -> None:
        self.stage(name, detail)
        self.ready = True
        self.finished = True

    # ------------------------------------------------------------------
    # SteamCMD observations
    # ------------------------------------------------------------------
    def steam(self, event: SteamEvent) -> None:
        """Apply one parsed SteamCMD event, honouring the output throttles."""
        now = self.clock()
        if event.kind == "app-progress":
            self.bytes_done = event.bytes_done
            self.bytes_total = event.bytes_total
            if event.percent is not None:
                bucket = int(event.percent // PROGRESS_BUCKET)
                advanced = bucket > self._progress_bucket
                stale = now - self._progress_mono >= self.progress_interval
                if not advanced and not stale:
                    self.activity(self._describe_app(event))
                    return
                self._progress_bucket = bucket
                self._progress_mono = now
            self._emit(f"[STEAM] {self._describe_app(event)}")
            self.activity(self._describe_app(event))
            return
        if event.kind == "app-done":
            self._emit(f"[STEAM] {sanitize(event.detail) or 'install complete'}")
            self.activity("steam: install complete")
            return
        if event.kind == "batch":
            self._batch_note = sanitize(event.detail) or "batch running"
            self._emit(f"[STEAM] {self._batch_note}")
            self.activity(f"steam: {self._batch_note}")
            return
        if event.kind == "message":
            self._emit(f"[STEAM] {sanitize(event.detail)}")
            self.activity(f"steam: {sanitize(event.detail, 80)}")
            return
        if event.kind in ("item-start", "item-done", "item-error"):
            self.bytes_done = None
            self.bytes_total = None
            self._progress_bucket = -1
            label = f"Mod {event.item_id}" if event.item_id is not None else "item"
            total = self.items_total or 0
            if event.kind == "item-start":
                detail = "downloading"
            elif event.kind == "item-done":
                self.downloaded += 1
                self.items_done += 1
                detail = "downloaded"
            else:
                self.failed += 1
                self.items_done += 1
                detail = sanitize(event.detail) or "failed"
            # The index in the requested order is exact; the completed count is
            # only a fallback for an id that was not in the declared batch.
            index = self.items_done
            if event.item_id is not None and event.item_id in self.item_order:
                index = self.item_order.index(event.item_id) + 1
            elif event.kind == "item-start":
                index = min(self.items_done + 1, total or self.items_done + 1)
            if total:
                self.item(index, total, label, detail)
            else:
                self._emit(f"[WORKSHOP] {label} | {detail}")
            return

    def _describe_app(self, event: SteamEvent) -> str:
        parts: list[str] = []
        if event.percent is not None:
            parts.append(f"{event.percent:.1f}%")
        if event.bytes_done is not None and event.bytes_total:
            parts.append(f"{_human_bytes(event.bytes_done)} / {_human_bytes(event.bytes_total)}")
        elif event.bytes_done is not None:
            parts.append(_human_bytes(event.bytes_done))
        if not parts:
            return "transfer running"
        return " | ".join(parts)

    # ------------------------------------------------------------------
    # heartbeat
    # ------------------------------------------------------------------
    def tick(self, *, force: bool = False) -> bool:
        """Print a heartbeat when output has been quiet. Returns True if printed."""
        if self.finished and not force:
            return False
        if not self.stage_name and not force:
            return False
        now = self.clock()
        quiet_since = max(self.last_emit_mono, self.last_activity_mono)
        if not force and now - quiet_since < self.heartbeat_seconds:
            return False
        parts = [
            f"stage={self.stage_name or 'starting'}",
            f"elapsed={format_duration(self.elapsed)}",
            f"stage_elapsed={format_duration(self.stage_elapsed)}",
        ]
        if self.items_total:
            parts.append(f"items={self.items_done}/{self.items_total}")
        if self.last_activity:
            parts.append(f"last_activity={sanitize(self.last_activity, 80)!r}")
        else:
            parts.append("last_activity=no output observed")
        if self.retry_at is not None:
            remaining = max(0.0, self.retry_at - self.wall())
            parts.append(f"next_retry_in={format_duration(remaining)}")
        if self.error:
            parts.append(f"error={sanitize(self.error, 60)!r}")
        self._heartbeats += 1
        parts.append(f"heartbeat={self._heartbeats}")
        self._emit("[HEARTBEAT] " + " | ".join(parts))
        return True

    # ------------------------------------------------------------------
    # machine-readable view
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Additive state block. Every unknown field is ``None``, never zero."""
        return {
            "stage": self.stage_name or None,
            "stage_index": self.stage_index or None,
            "stage_total": self.stage_total or None,
            "started_at": self.started_wall or None,
            "phase_started_at": (self.started_wall + self.stage_elapsed) if self.stage_name else None,
            "elapsed": round(self.elapsed, 1),
            "phase_elapsed": round(self.stage_elapsed, 1) if self.stage_name else None,
            "requested": self.requested,
            "resolved": self.resolved or None,
            "cached": self.cached or None,
            "downloaded": self.downloaded or None,
            "failed": self.failed or None,
            "items_total": self.items_total,
            "items_done": self.items_done or None,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "last_activity": self.last_activity or None,
            "last_activity_at": (self.started_wall + (self.clock() - self.last_activity_mono))
            if self.last_activity_mono
            else None,
            "retry_at": self.retry_at,
            "error": self.error,
            "ready": self.ready,
            "heartbeats": self._heartbeats or None,
            "batch": self._batch_note or None,
        }

    # ------------------------------------------------------------------
    def _emit(self, line: str) -> None:
        self.last_emit_mono = self.clock()
        self.log.info(line)
        if self.on_update is not None:
            # A state write must never break a stage.
            with contextlib.suppress(Exception):
                self.on_update()
