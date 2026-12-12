"""Bounded classification of the game's own log stream.

The engine is extremely noisy. A Legacy server with a third-party mod routinely
prints dozens of

    LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/… requested by …

lines that are *not* fatal: the mod ships a cook that does not match the server
build, or omits a server-only asset. Treating those as errors, or hiding them,
both make an incident harder to read. This module keeps the originals untouched
(the pump still writes every line) and adds a bounded, grouped summary:

* how many missing-package events were seen, per dependent namespace,
* a small sample of the affected paths,
* separately: real fatal events (fatal error, assertion, unhandled exception)
  and the last one seen,
* nothing else. An unknown mapping stays unknown — the log does not name a
  Workshop id, so this never claims one.

Everything here is bounded: one dict entry per namespace (capped), a few sample
strings per namespace, one summary line per report interval, and no unbounded
per-line allocations on the hot path.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .log import Logger

MISSING_PACKAGE_MARKERS = (
    "Couldn't find file for package",
    "Could not find file for package",
    "Failed to find file for package",
)
FATAL_MARKERS = (
    "Fatal error",
    "fatal error",
    "Critical error",
    "=== Critical error ===",
    "Assertion failed",
    "Unhandled Exception",
    "SIGSEGV",
)
# ``/Game/Mods/<namespace>/…`` is how a mod's cooked assets appear in the log.
_MOD_PATH_RE = re.compile(r"/Game/Mods/([A-Za-z0-9_.-]{1,64})/")
_MAX_GROUPS = 40
_SAMPLE_LIMIT = 3
MAX_LINE = 400


def _sample(text: str) -> str:
    cleaned = " ".join(text.split())
    return cleaned[:MAX_LINE] if len(cleaned) > MAX_LINE else cleaned


@dataclass
class MissingGroup:
    namespace: str
    count: int = 0
    samples: list[str] = field(default_factory=list)

    def add(self, path: str) -> None:
        self.count += 1
        if len(self.samples) < _SAMPLE_LIMIT and path not in self.samples:
            self.samples.append(path[:200])

    def as_dict(self) -> dict[str, Any]:
        return {"namespace": self.namespace, "count": self.count, "samples": list(self.samples)}


class GameLogClassifier:
    """Cheap per-line classifier with a bounded, grouped summary."""

    def __init__(
        self,
        log: Logger,
        *,
        report_interval: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.log = log
        self.report_interval = report_interval
        self.clock = clock
        self.wall = wall
        self.groups: dict[str, MissingGroup] = {}
        self.other_missing = 0
        self.fatal_count = 0
        self.last_fatal: str | None = None
        self.last_fatal_at: float | None = None
        self.lines = 0
        self._last_report_at = 0.0
        self._reported_signature: tuple[int, int] | None = None

    # ---- hot path -------------------------------------------------------
    def feed(self, line: str) -> None:
        """Classify one line. Must stay allocation-light and never raise."""
        if not line:
            return
        self.lines += 1
        for marker in MISSING_PACKAGE_MARKERS:
            if marker in line:
                self._missing(line)
                return
        for marker in FATAL_MARKERS:
            if marker in line:
                self.fatal_count += 1
                self.last_fatal = _sample(line)
                self.last_fatal_at = self.wall()
                return

    def _missing(self, line: str) -> None:
        match = _MOD_PATH_RE.search(line)
        if match is None:
            self.other_missing += 1
            return
        namespace = match.group(1)
        group = self.groups.get(namespace)
        if group is None:
            if len(self.groups) >= _MAX_GROUPS:
                # Bounded: once the table is full, extra namespaces are counted
                # together rather than growing the dict without limit.
                self.other_missing += 1
                return
            group = MissingGroup(namespace=namespace)
            self.groups[namespace] = group
        group.add(_sample(line))

    # ---- reporting ------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        """Machine-readable view. Counts are exact; samples are bounded."""
        total = sum(group.count for group in self.groups.values()) + self.other_missing
        return {
            "missing_package_events": total,
            "missing_package_mapped": total - self.other_missing,
            "missing_package_unmapped": self.other_missing or None,
            "namespaces": [group.as_dict() for group in self.groups.values()],
            "fatal_events": self.fatal_count or None,
            "last_fatal": self.last_fatal,
            "last_fatal_at": self.last_fatal_at,
            "lines": self.lines or None,
            "mod_mapping": "unknown",
        }

    def report(self, *, force: bool = False, reason: str = "") -> bool:
        """Print one bounded summary when it changed. Returns True if printed."""
        total = sum(group.count for group in self.groups.values()) + self.other_missing
        signature = (total, self.fatal_count)
        if not force:
            if total == 0 and self.fatal_count == 0:
                return False
            if signature == self._reported_signature:
                return False
            # The first summary is printed as soon as it exists; after that the
            # interval applies, so a storm of new paths cannot flood the log.
            if (
                self._reported_signature is not None
                and self.clock() - self._last_report_at < self.report_interval
            ):
                return False
        self._reported_signature = signature
        self._last_report_at = self.clock()
        if total == 0 and self.fatal_count == 0:
            if force:
                self.log.info(
                    "game log clean",
                    lines=self.lines,
                    detail="no missing-package events and no fatal markers",
                )
            return False
        if total:
            detail = ", ".join(
                f"/Game/Mods/{group.namespace}/ x{group.count}"
                for group in self.groups.values()
            )
            if self.other_missing:
                detail = f"{detail}, unmapped x{self.other_missing}" if detail else f"unmapped x{self.other_missing}"
            sample = next(
                (group.samples[0] for group in self.groups.values() if group.samples),
                None,
            )
            self.log.warn(
                "game log: missing asset references (not fatal on their own)",
                events=total,
                namespaces=len(self.groups),
                groups=detail[:600],
                sample=sample or "",
                fatal=self.fatal_count,
                reason=reason,
                hint=(
                    "a missing cooked asset can come from a mod built for a different "
                    "server build or one that omits server-only assets; presence in the "
                    "modlist does not prove asset compatibility"
                ),
            )
        if self.fatal_count:
            self.log.error(
                "game log: fatal marker observed",
                count=self.fatal_count,
                last=self.last_fatal or "",
            )
        return True

    def reset(self) -> None:
        """Start a new game process with a clean slate (history is in the log)."""
        self.groups.clear()
        self.other_missing = 0
        self.fatal_count = 0
        self.last_fatal = None
        self.last_fatal_at = None
        self.lines = 0
        self._reported_signature = None
