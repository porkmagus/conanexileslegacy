"""Maintenance plan decisions: coalescing, thresholds and deferral policy."""

from __future__ import annotations

import pytest

from cond.maintenance import (
    PLAN_COUNTING,
    PLAN_DONE,
    PLAN_PLANNED,
    POLICY_DEFER,
    POLICY_EMPTY,
    POLICY_IMMEDIATE,
    REASON_GAME_UPDATE,
    REASON_MODS,
    REASON_SCHEDULED,
    MaintenancePlan,
    countdown_message,
    defer_decision,
    describe_reasons,
    next_threshold,
    shutdown_message,
)


def plan(*reasons: str, due: float = 2000.0, now: float = 1000.0, policy: str = POLICY_IMMEDIATE, slot=None):
    return MaintenancePlan.create(
        reasons or (REASON_SCHEDULED,),
        due_at=due,
        now=now,
        policy=policy,
        scheduled_slot=slot,
    )


def test_create_requires_a_reason_and_dedupes():
    with pytest.raises(ValueError):
        MaintenancePlan.create([], due_at=0, now=0)
    item = plan(REASON_MODS, REASON_MODS, REASON_GAME_UPDATE)
    assert item.reasons == [REASON_MODS, REASON_GAME_UPDATE]
    assert item.state == PLAN_COUNTING


def test_immediate_plan_starts_planned_and_future_plan_counts_down():
    assert plan(due=1000.0, now=1000.0).state == PLAN_PLANNED
    assert plan(due=1001.0, now=1000.0).state == PLAN_COUNTING


def test_reasons_merge_without_losing_order_or_duplicating():
    item = plan(REASON_SCHEDULED)
    added = item.add_reasons([REASON_MODS, REASON_SCHEDULED, REASON_GAME_UPDATE])
    assert added == [REASON_MODS, REASON_GAME_UPDATE]
    assert item.reasons == [REASON_SCHEDULED, REASON_MODS, REASON_GAME_UPDATE]
    assert item.reason_text == "scheduled restart, mod update, game update"


def test_plan_lifecycle_marks_are_terminal():
    item = plan()
    item.mark_executing(1000.0)
    assert item.state == "executing"
    item.mark_done("ok")
    assert item.state == PLAN_DONE and item.result == "ok"
    item.mark_failed("bad")
    assert item.state == "failed"
    item.mark_skipped("later")
    assert item.state == "skipped"
    item.mark_cancelled("stop")
    assert item.state == "cancelled"


def test_as_dict_reports_remaining_time():
    item = plan(due=1600.0, now=1000.0)
    payload = item.as_dict(now=1300.0)
    assert payload["remaining_seconds"] == 300
    assert payload["reasons"] == [REASON_SCHEDULED]
    assert payload["state"] == PLAN_COUNTING


def test_thresholds_are_announced_in_order_and_never_twice():
    thresholds = (15, 5, 1)
    assert next_threshold(20 * 60, thresholds, []) is None
    assert next_threshold(14 * 60, thresholds, []) == 15
    assert next_threshold(4 * 60, thresholds, []) == 5
    assert next_threshold(30, thresholds, []) == 1
    assert next_threshold(30, thresholds, [15, 5, 1]) is None
    assert next_threshold(0, thresholds, []) is None
    assert next_threshold(-30, thresholds, []) is None


def test_late_wakeup_announces_only_the_most_urgent_threshold():
    # Waking at 0.5 minutes remaining must not replay 15 and 5.
    assert next_threshold(30, (15, 5, 1), []) == 1


def test_defer_decision_matrix():
    base = {"policy": POLICY_EMPTY, "now": 100.0, "deadline": 200.0, "force_after_defer": False, "attempts": 0}
    assert defer_decision(players=3, **{**base, "policy": POLICY_IMMEDIATE}) == "execute"
    assert defer_decision(players=0, **base) == "execute"
    assert defer_decision(players=None, **base) == "wait"  # unknown is not zero
    assert defer_decision(players=3, **base) == "wait"
    assert defer_decision(players=3, **{**base, "now": 200.0}) == "requeue"
    assert defer_decision(players=3, **{**base, "now": 200.0, "attempts": 1}) == "skip"
    assert defer_decision(players=3, **{**base, "now": 200.0, "force_after_defer": True}) == "force"
    # The defer policy never forces players off the server.
    assert (
        defer_decision(players=3, **{**base, "now": 200.0, "policy": POLICY_DEFER, "force_after_defer": True})
        == "skip"
    )


def test_messages_are_human_and_singular_aware():
    assert countdown_message(1, [REASON_SCHEDULED]) == "Server restarting in 1 minute (scheduled restart)."
    assert countdown_message(5, [REASON_MODS, REASON_GAME_UPDATE]).startswith("Server restarting in 5 minutes")
    assert "mod update" in shutdown_message([REASON_MODS])
    assert describe_reasons(["unknown-reason"]) == "unknown-reason"
