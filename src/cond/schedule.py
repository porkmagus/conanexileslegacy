"""Timezone-aware restart slots and their persisted state.

Calendar scheduling is wall-clock work: ``RESTART_SCHEDULE=04:30`` means 04:30
in the operator's ``TZ``, not 04:30 UTC and not "some hours from now". Delays
and backoff use monotonic time; only the calendar uses wall time.

DST rules, stated once and tested:

* A local time that does not exist (spring forward) is skipped for that day.
* A local time that exists twice (fall back) runs at the **first** occurrence
  and therefore at most once; the persisted slot key includes the UTC offset.
* Slots that passed while the daemon was not running are recorded and skipped.
  A container restart must never cause an immediate catch-up restart.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .ini import write_text_atomic

SCHEMA = 1
MAX_LOOKAHEAD_DAYS = 8
MAX_SLOTS = 64

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

_WEEKDAYS = {
    "mon": 1,
    "monday": 1,
    "tue": 2,
    "tues": 2,
    "tuesday": 2,
    "wed": 3,
    "wednesday": 3,
    "thu": 4,
    "thur": 4,
    "thurs": 4,
    "thursday": 4,
    "fri": 5,
    "friday": 5,
    "sat": 6,
    "saturday": 6,
    "sun": 7,
    "sunday": 7,
}


def parse_schedule(value: str) -> tuple[time, ...]:
    """Parse ``HH:MM`` or a comma-separated list of them, ascending."""
    times: list[time] = []
    for chunk in value.split(","):
        item = chunk.strip()
        if not item:
            raise ValueError("the schedule contains an empty entry")
        match = _TIME_RE.match(item)
        if not match:
            raise ValueError(f"{item!r} is not a 24-hour HH:MM time")
        moment = time(hour=int(match.group(1)), minute=int(match.group(2)))
        if moment not in times:
            times.append(moment)
    return tuple(sorted(times))


def parse_days(value: str | None) -> tuple[int, ...]:
    """Parse weekday names or ISO numbers. ``()`` means every day."""
    if value is None:
        return ()
    days: set[int] = set()
    for chunk in value.split(","):
        item = chunk.strip().lower()
        if not item:
            raise ValueError("the weekday list contains an empty entry")
        if item == "all":
            continue
        if item.isdigit():
            number = int(item)
            if not 1 <= number <= 7:
                raise ValueError(f"weekday {number} is out of range (1=Monday … 7=Sunday)")
            days.add(number)
            continue
        if item not in _WEEKDAYS:
            raise ValueError(f"{item!r} is not a weekday name")
        days.add(_WEEKDAYS[item])
    return tuple(sorted(days))


@dataclass(frozen=True)
class RestartSchedule:
    times: tuple[time, ...]
    days: tuple[int, ...] = ()
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))

    @property
    def active(self) -> bool:
        return bool(self.times)

    def resolve(self, day: date, moment: time) -> datetime | None:
        """Return the aware instant for a local wall time, or None if it does not exist."""
        naive = datetime.combine(day, moment)
        aware = naive.replace(tzinfo=self.timezone, fold=0)
        roundtrip = aware.astimezone(UTC).astimezone(self.timezone).replace(tzinfo=None)
        if roundtrip != naive:
            # Non-existent local time (spring forward). Skipping is the only
            # honest behaviour: the wall clock never showed this minute.
            return None
        return aware

    def next_slot(self, after: datetime) -> datetime | None:
        """First scheduled instant strictly after ``after`` (must be timezone-aware)."""
        if not self.active:
            return None
        if after.tzinfo is None:
            raise ValueError("next_slot needs a timezone-aware datetime")
        local_after = after.astimezone(self.timezone)
        for offset in range(MAX_LOOKAHEAD_DAYS):
            day = local_after.date() + timedelta(days=offset)
            if self.days and day.isoweekday() not in self.days:
                continue
            for moment in self.times:
                candidate = self.resolve(day, moment)
                if candidate is not None and candidate > after:
                    return candidate
        return None  # pragma: no cover - 8 days covers every weekly schedule

    def slots_between(self, start: datetime, end: datetime) -> list[datetime]:
        """Scheduled instants in ``(start, end]``, bounded to ``MAX_SLOTS``."""
        found: list[datetime] = []
        cursor = start
        while len(found) < MAX_SLOTS:
            candidate = self.next_slot(cursor)
            if candidate is None or candidate > end:
                break
            found.append(candidate)
            cursor = candidate
        return found


def slot_key(moment: datetime) -> str:
    """Stable key for a slot: local wall time plus its UTC offset."""
    return moment.isoformat()


@dataclass
class ScheduleState:
    """The little that must survive a restart: which slot was handled last."""

    path: Path
    last_slot: str | None = None
    last_handled_at: float | None = None
    last_result: str | None = None
    last_plan_id: str | None = None

    def load(self) -> ScheduleState:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            return self
        self.last_slot = str(data["last_slot"]) if data.get("last_slot") else None
        try:
            self.last_handled_at = float(data["last_handled_at"]) if data.get("last_handled_at") else None
        except (TypeError, ValueError):
            self.last_handled_at = None
        self.last_result = str(data["last_result"]) if data.get("last_result") else None
        self.last_plan_id = str(data["last_plan_id"]) if data.get("last_plan_id") else None
        return self

    def record(self, moment: datetime, *, result: str, plan_id: str | None = None, now: float) -> None:
        self.last_slot = slot_key(moment)
        self.last_handled_at = now
        self.last_result = result
        if plan_id:
            self.last_plan_id = plan_id
        self.save()

    def save(self) -> None:
        payload = {
            "schema": SCHEMA,
            "last_slot": self.last_slot,
            "last_handled_at": self.last_handled_at,
            "last_result": self.last_result,
            "last_plan_id": self.last_plan_id,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self.path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o640)

    def as_dict(self) -> dict[str, object]:
        return {
            "last_slot": self.last_slot,
            "last_handled_at": self.last_handled_at,
            "last_result": self.last_result,
            "last_plan_id": self.last_plan_id,
        }


def local_iso(epoch: float, timezone: ZoneInfo) -> str | None:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, timezone).isoformat(timespec="seconds")
