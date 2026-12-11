"""Valve KeyValues (VDF/ACF) parsing.

SteamCMD reports branch metadata as KeyValues; ``appmanifest_<appid>.acf`` is
the same format. The old shell implementation grepped for the literal word
``branches`` and the next ``buildid``, which silently succeeds on malformed or
truncated output. This parser builds the actual tree so callers can assert the
document shape, and so a missing or empty Legacy branch is an explicit error
instead of an empty string.

Grammar handled: quoted and bare tokens, nested ``{ }`` blocks, ``//`` comments,
optional ``[condition]`` prefixes, and duplicate keys (the last value wins,
which matches Steam's own reader for the fields we consume).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


class KVError(ValueError):
    """Raised when the document is not valid KeyValues."""


_WHITESPACE = " \t\r\n\f\v"
_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "r": "\r"}


def _tokens(text: str) -> Iterator[str]:
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in _WHITESPACE:
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            newline = text.find("\n", index)
            index = length if newline == -1 else newline + 1
            continue
        if char == "{" or char == "}":
            yield char
            index += 1
            continue
        if char == '"':
            index += 1
            buf: list[str] = []
            while index < length:
                char = text[index]
                if char == "\\" and index + 1 < length:
                    buf.append(_ESCAPES.get(text[index + 1], text[index + 1]))
                    index += 2
                    continue
                if char == '"':
                    index += 1
                    break
                buf.append(char)
                index += 1
            else:  # pragma: no cover - unterminated string
                raise KVError("unterminated quoted string")
            yield "".join(buf)
            continue
        # Bare token.
        start = index
        while index < length and text[index] not in _WHITESPACE and text[index] not in '{}"':
            index += 1
        yield text[start:index]


def parse(text: str) -> dict[str, Any]:
    """Parse a KeyValues document into nested dictionaries."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return _parse_block(_tokens(text), top_level=True)


def _parse_block(tokens: Iterator[str], top_level: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for token in tokens:
        if token == "}":
            if top_level:
                raise KVError("unexpected closing brace")
            return result
        if token == "{":
            raise KVError("value block without a key")
        key = token
        try:
            following = next(tokens)
        except StopIteration:  # pragma: no cover - truncated document
            raise KVError(f"key {key!r} has no value") from None
        if following == "{":
            result[key] = _parse_block(tokens)
        elif following == "}":
            raise KVError(f"key {key!r} has no value")
        else:
            result[key] = following
    if not top_level:
        raise KVError("unterminated block")
    return result


def lookup(document: dict[str, Any], *path: str, default: Any = None) -> Any:
    """Return a nested value, or ``default`` when any hop is missing."""
    current: Any = document
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return default
        current = current[key]
    return current


def find_mapping(document: dict[str, Any], key: str) -> dict[str, Any] | None:
    """Find the first nested mapping stored under ``key`` anywhere in the tree."""
    if not isinstance(document, dict):
        return None
    value = document.get(key)
    if isinstance(value, dict):
        return value
    for child in document.values():
        if isinstance(child, dict):
            found = find_mapping(child, key)
            if found is not None:
                return found
    return None


def branch_buildid(document: dict[str, Any], branch: str) -> str:
    """Return the build id for ``branch`` from ``app_info_print`` output.

    Raises :class:`KVError` when the branches table is missing, the branch is
    absent, or its build id is not a positive integer. Callers rely on that to
    fail closed instead of falling back to the public branch.
    """
    branches = find_mapping(document, "branches")
    if branches is None:
        raise KVError("no branches table in app info")
    entry = branches.get(branch)
    if not isinstance(entry, dict):
        raise KVError(f"branch {branch!r} is not present")
    buildid = entry.get("buildid")
    if not isinstance(buildid, str) or not buildid.isdigit() or int(buildid) <= 0:
        raise KVError(f"branch {branch!r} has no usable buildid: {buildid!r}")
    return buildid


def app_manifest(test_id: str, document: dict[str, Any]) -> dict[str, Any]:
    """Return the ``AppState`` mapping from an ACF document."""
    state = document.get(test_id)
    if not isinstance(state, dict):
        state = find_mapping(document, "AppState")
    if not isinstance(state, dict):
        raise KVError("no AppState in app manifest")
    return state
