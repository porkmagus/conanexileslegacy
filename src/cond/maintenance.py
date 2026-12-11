"""Maintenance plans: one stop/restart at a time, with explicit reasons.

The daemon owns the lifecycle; this module only holds the decision logic so it
can be tested without processes, sockets or sleeping. A plan coalesces every
reason that is pending at the same moment into a single shutdown, which is the
whole point: a scheduled restart that coincides with a game update must not
stop the server twice.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

REASON_GAME_UPDATE = "game-update"
REASON_MODS = "mods"
REASON_SCHEDULED = "scheduled-restart"
REASON_MANUAL = "manual"

REASON_LABELS = {
    REASON_GAME_UPDATE: "game update",
    REASON_MODS: "mod update",
    REASON_SCHEDULED: "scheduled restart",
    REASON_MANUAL: "manual request",
}

POLICY_IMMEDIATE = "immediate"
POLICY_EMPTY = "empty"
POLICY_DEFER = "defer"
POLICIES = (POLICY_IMMEDIATE, POLICY_EMPTY, POLICY_DEFER)

PLAN_PLANNED = "planned"
PLAN_COUNTING = "counting"
PLAN_DEFERRED = "deferred"
PLAN_EXECUTING = "executing"
PLAN_DONE = "done"
PLAN_SKIPPED = "skipped"
PLAN_FAILED = "failed"
PLAN_CANCELLED = "cancelled"

ACTIVE_STATES = (PLAN_PLANNED, PLAN_COUNTING, PLAN_DEFERRED, PLAN_EXECUTING)


def describe_reasons(reasons: Sequence[str]) -> str:
    return ", ".join(REASON_LABELS.get(reason, reason) for reason in reasons)


@dataclass
class MaintenancePlan:
    plan_id: str
    reasons: list[str]
    due_at: float
    created_at: float
    policy: str = POLICY_IMMEDIATE
    deadline: float | None = None
    state: str = PLAN_PLANNED
    thresholds_sent: list[int] = field(default_factory=list)
    result: str = ""
    scheduled_slot: str | None = None
    attempts: int = 0
    player_count: int | None = None
    note: str = ""

    @classmethod
    def create(
        cls,
        reasons: Iterable[str],
        *,
        due_at: float,
        now: float,
        policy: str = POLICY_IMMEDIATE,
        scheduled_slot: str | None = None,
    ) -> MaintenancePlan:
        cleaned: list[str] = []
        for reason in reasons:
            if reason and reason not in cleaned:
                cleaned.append(reason)
        if not cleaned:
            raise ValueError("a maintenance plan needs at least one reason")
        return cls(
            plan_id=uuid.uuid4().hex[:12],
            reasons=cleaned,
            due_at=due_at,
            created_at=now,
            policy=policy,
            state=PLAN_COUNTING if due_at > now else PLAN_PLANNED,
            scheduled_slot=scheduled_slot,
        )

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def reason_text(self) -> str:
        return describe_reasons(self.reasons)

    def add_reasons(self, reasons: Iterable[str]) -> list[str]:
        """Merge reasons, preserving order. Returns the ones that were new."""
        added: list[str] = []
        for reason in reasons:
            if reason and reason not in self.reasons:
                self.reasons.append(reason)
                added.append(reason)
        return added

    def remaining(self, now: float) -> float:
        return self.due_at - now

    def mark_executing(self, now: float) -> None:
        self.state = PLAN_EXECUTING
        self.result = "running"
        self.deadline = max(self.deadline or 0.0, now)

    def mark_done(self, result: str) -> None:
        self.state = PLAN_DONE
        self.result = result

    def mark_failed(self, result: str) -> None:
        self.state = PLAN_FAILED
        self.result = result

    def mark_skipped(self, result: str) -> None:
        self.state = PLAN_SKIPPED
        self.result = result

    def mark_cancelled(self, result: str) -> None:
        self.state = PLAN_CANCELLED
        self.result = result

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "plan_id": self.plan_id,
            "reasons": list(self.reasons),
            "reason_text": self.reason_text,
            "due_at": self.due_at,
            "created_at": self.created_at,
            "policy": self.policy,
            "deadline": self.deadline,
            "state": self.state,
            "thresholds_sent": list(self.thresholds_sent),
            "result": self.result,
            "scheduled_slot": self.scheduled_slot,
            "attempts": self.attempts,
            "player_count": self.player_count,
        }
        if self.note:
            payload["note"] = self.note
        if now is not None:
            payload["remaining_seconds"] = max(0, int(self.due_at - now))
        return payload


def next_threshold(remaining: float, thresholds: Sequence[int], sent: Iterable[int]) -> int | None:
    """The most urgent countdown threshold that still makes sense to announce.

    A wake-up that jumps over more than one threshold announces the largest one
    that has not passed yet, instead of replaying three stale messages.
    """
    if remaining <= 0:
        return None
    sent_set = set(sent)
    for threshold in sorted(item for item in thresholds if item not in sent_set):
        if remaining <= threshold * 60:
            return threshold
    return None


def defer_decision(
    *,
    policy: str,
    players: int | None,
    now: float,
    deadline: float | None,
    force_after_defer: bool,
    attempts: int,
    max_attempts: int = 2,
) -> str:
    """Decide what a plan that reached its due time should do.

    Returns one of ``execute``, ``wait``, ``force``, ``requeue`` or ``skip``.

    An unknown player count is never treated as an empty server.
    """
    if policy == POLICY_IMMEDIATE:
        return "execute"
    if players == 0:
        return "execute"
    if deadline is None:
        deadline = now
    if now < deadline:
        return "wait"
    if policy == POLICY_EMPTY and force_after_defer:
        return "force"
    if policy == POLICY_EMPTY and attempts < max_attempts - 1:
        return "requeue"
    return "skip"


def countdown_message(threshold: int, reasons: Sequence[str]) -> str:
    unit = "minute" if threshold == 1 else "minutes"
    return f"Server restarting in {threshold} {unit} ({describe_reasons(reasons)})."


def shutdown_message(reasons: Sequence[str]) -> str:
    return f"Server is shutting down ({describe_reasons(reasons)})."
