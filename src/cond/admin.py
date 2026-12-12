"""Operator and player administration over the private RCON endpoint.

Only commands that the Legacy server documents are implemented. Anything else
reports *unsupported* instead of guessing at SQL, console syntax or a plugin
command that may not exist.

Safety properties
-----------------
* Identifiers are validated as small positive integers before they are placed
  in a command; a message is single-line, control-character free and bounded.
  RCON has no argument quoting, so a newline would be a second console command.
* Moderation is a mutation: the CLI requires ``--yes`` and prints exactly what
  it would send otherwise.
* Nothing here is written to metrics, diagnostics or webhooks. A player list is
  the server's own answer and stays on the operator's terminal; the logger only
  records the command name and its length.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from .errors import RconError
from .log import Logger

MAX_MESSAGE = 200
_ID_RE = re.compile(r"^[0-9]{1,20}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Commands are the documented Legacy console commands. ``whitelistplayer`` is
# included because the upstream server documentation lists it; a server build
# that does not know it answers with an error, which is surfaced, not hidden.
SUPPORTED = {
    "players": "listplayers",
    "broadcast": "broadcast",
    "kick": "kickplayer",
    "ban": "banplayer",
    "whitelist": "whitelistplayer",
}

_MUTATING = {"kick", "ban", "whitelist", "broadcast"}
_FAILURE_HINTS = (
    "unknown command",
    "unrecognized",
    "unrecognised",
    "not found",
    "invalid command",
    "no such",
    "syntax error",
)


class RconLike(Protocol):
    def execute(self, command: str) -> str: ...


@dataclass(frozen=True)
class AdminResult:
    """One command's outcome. ``response`` is the server's own text."""

    action: str
    command: str
    response: str
    unsupported: bool = False
    mutating: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "command": self.command,
            "response": self.response,
            "unsupported": self.unsupported,
            "mutating": self.mutating,
        }


def validate_player_id(value: str) -> str:
    text = value.strip()
    if not _ID_RE.match(text) or int(text) <= 0:
        raise RconError(
            f"{value!r} is not a player id",
            hint="copy the numeric PlayerID from `conand admin players`",
        )
    return text


def validate_message(value: str) -> str:
    text = value.strip()
    if not text:
        raise RconError("the broadcast message is empty")
    if _CONTROL_RE.search(text):
        raise RconError(
            "the message contains a control character",
            hint="RCON has no quoting: a newline would be a second console command",
        )
    if len(text) > MAX_MESSAGE:
        raise RconError(f"the message is longer than {MAX_MESSAGE} characters")
    return text


def _classify(response: str) -> bool:
    lowered = response.lower()
    return any(hint in lowered for hint in _FAILURE_HINTS)


class PlayerAdmin:
    def __init__(self, client: RconLike, log: Logger) -> None:
        self.client = client
        self.log = log

    def _run(self, action: str, command: str, *, mutating: bool) -> AdminResult:
        self.log.info("admin command", action=action, command=command.split(" ", 1)[0], length=len(command))
        response = self.client.execute(command)
        if not response.strip():
            raise RconError(f"the server returned no answer to {action}")
        return AdminResult(
            action=action,
            command=command,
            response=response.strip(),
            unsupported=_classify(response),
            mutating=mutating,
        )

    def players(self) -> AdminResult:
        return self._run("players", SUPPORTED["players"], mutating=False)

    def broadcast(self, message: str) -> AdminResult:
        return self._run("broadcast", f"{SUPPORTED['broadcast']} {validate_message(message)}", mutating=True)

    def kick(self, player_id: str) -> AdminResult:
        return self._run("kick", f"{SUPPORTED['kick']} {validate_player_id(player_id)}", mutating=True)

    def ban(self, player_id: str) -> AdminResult:
        return self._run("ban", f"{SUPPORTED['ban']} {validate_player_id(player_id)}", mutating=True)

    def whitelist(self, player_id: str) -> AdminResult:
        return self._run(
            "whitelist", f"{SUPPORTED['whitelist']} {validate_player_id(player_id)}", mutating=True
        )


def is_mutating(action: str) -> bool:
    return action in _MUTATING


def supported_actions() -> dict[str, str]:
    return dict(SUPPORTED)
