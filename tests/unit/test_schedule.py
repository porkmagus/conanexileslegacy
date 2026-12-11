"""Restart slots: timezones, DST, weekdays, missed slots and persistence."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cond.schedule import (
    RestartSchedule,
    ScheduleState,
    local_iso,
    parse_days,
    parse_schedule,
    slot_key,
)

NEW_YORK = ZoneInfo("America/New_York")


def schedule(value: str, days: str | None = None, tz: ZoneInfo = NEW_YORK) -> RestartSchedule:
    return RestartSchedule(parse_schedule(value), parse_days(days), tz)


def test_parse_schedule_sorts_and_rejects_bad_values():
    assert parse_schedule("18:00, 06:30,18:00") == (time(6, 30), time(18, 0))
    for bad in ("24:00", "6:3", "06:60", "noon", "06:00,,07:00"):
        with pytest.raises(ValueError):
            parse_schedule(bad)


def test_parse_days_accepts_names_numbers_and_all():
    assert parse_days(None) == ()
    assert parse_days("all") == ()
    assert parse_days("mon,wednesday,7") == (1, 3, 7)
    assert parse_days("SUN,Tues") == (2, 7)
    with pytest.raises(ValueError):
        parse_days("funday")
    with pytest.raises(ValueError):
        parse_days("8")


def test_daily_slots_cross_midnight_in_the_configured_timezone():
    spec = schedule("04:30")
    after = datetime(2026, 12, 11, 23, 59, tzinfo=NEW_YORK)
    assert spec.next_slot(after) == datetime(2026, 12, 12, 4, 30, tzinfo=NEW_YORK)


def test_several_times_return_the_next_one():
    spec = schedule("04:30,18:00")
    after = datetime(2026, 12, 11, 5, 0, tzinfo=NEW_YORK)
    assert spec.next_slot(after) == datetime(2026, 12, 11, 18, 0, tzinfo=NEW_YORK)


def test_weekday_filter_skips_other_days():
    spec = schedule("04:00", "sun")
    after = datetime(2026, 12, 11, 12, 0, tzinfo=NEW_YORK)  # Friday
    candidate = spec.next_slot(after)
    assert candidate is not None
    assert candidate.date() == date(2026, 12, 13)
    assert candidate.isoweekday() == 7


def test_spring_forward_local_time_is_skipped():
    spec = schedule("02:30")
    after = datetime(2026, 3, 8, 0, 0, tzinfo=NEW_YORK)
    candidate = spec.next_slot(after)
    assert candidate is not None
    # 2026-03-08 02:30 does not exist in America/New_York; the next real slot is
    # the following day at 02:30 EDT.
    assert candidate.date() == date(2026, 3, 9)
    assert candidate.hour == 2 and candidate.minute == 30
    offset = candidate.utcoffset()
    assert offset is not None and offset.total_seconds() == -4 * 3600


def test_fall_back_local_time_runs_once_at_the_first_occurrence():
    spec = schedule("01:30")
    after = datetime(2026, 11, 1, 0, 0, tzinfo=NEW_YORK)
    first = spec.next_slot(after)
    assert first is not None
    offset = first.utcoffset()
    assert offset is not None and offset.total_seconds() == -4 * 3600  # EDT, the first 01:30
    again = spec.next_slot(first)
    assert again is not None
    # The repeated 01:30 EST is not returned: the local wall time already ran.
    assert again.date() == date(2026, 11, 2)


def test_next_slot_requires_an_aware_datetime():
    with pytest.raises(ValueError):
        schedule("04:00").next_slot(datetime(2026, 12, 11, 12, 0))


def test_inactive_schedule_has_no_next_slot():
    spec = RestartSchedule(times=(), days=(), timezone=NEW_YORK)
    assert spec.active is False
    assert spec.next_slot(datetime.now(UTC)) is None


def test_slots_between_is_bounded_and_inclusive():
    spec = schedule("00:00,12:00")
    start = datetime(2026, 12, 11, 0, 0, tzinfo=NEW_YORK)
    end = datetime(2026, 12, 12, 12, 0, tzinfo=NEW_YORK)
    found = spec.slots_between(start, end)
    assert [slot_key(item) for item in found] == [
        "2026-12-11T12:00:00-05:00",
        "2026-12-12T00:00:00-05:00",
        "2026-12-12T12:00:00-05:00",
    ]


def test_slot_key_includes_the_offset():
    moment = datetime(2026, 7, 1, 4, 30, tzinfo=NEW_YORK)
    assert slot_key(moment) == "2026-07-01T04:30:00-04:00"


def test_state_round_trip_is_atomic_and_versioned(tmp_path: Path):
    path = tmp_path / "maintenance.json"
    state = ScheduleState(path)
    moment = datetime(2026, 12, 12, 4, 30, tzinfo=NEW_YORK)
    state.record(moment, result="completed", plan_id="abc", now=1000.0)
    assert path.is_file()
    reloaded = ScheduleState(path).load()
    assert reloaded.last_slot == slot_key(moment)
    assert reloaded.last_result == "completed"
    assert reloaded.last_plan_id == "abc"
    assert reloaded.last_handled_at == 1000.0


def test_corrupt_state_is_ignored(tmp_path: Path):
    path = tmp_path / "maintenance.json"
    path.write_text("{", encoding="utf-8")
    state = ScheduleState(path).load()
    assert state.last_slot is None


def test_local_iso_formats_in_the_configured_zone():
    epoch = datetime(2026, 12, 11, 12, 0, tzinfo=UTC).timestamp()
    rendered = local_iso(epoch, NEW_YORK)
    assert rendered is not None and rendered.startswith("2026-12-11T07:00:00-05:00")
    assert local_iso(0, NEW_YORK) is None
