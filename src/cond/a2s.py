"""Valve A2S (Source) server query client.

The Legacy UE4 server answers the standard ``A2S_INFO`` query on its query
port (UDP 27015 by default, the ``ServerQueryPort`` value). The runtime uses it
for readiness: a listening socket that answers with a complete info payload is
the only local signal that the world is actually loaded and accepting
connections. A reply does **not** prove the server is listed on Steam or
reachable from the internet; that stays a manual release gate.
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass

from .errors import A2SError

A2S_INFO_REQUEST = b"\xff\xff\xff\xffTSource Engine Query\x00"
HEADER = b"\xff\xff\xff\xff"


@dataclass(frozen=True)
class ServerInfo:
    name: str
    map_name: str
    folder: str
    game: str
    app_id: int
    players: int
    max_players: int
    bots: int
    server_type: str
    environment: str
    visibility: int
    vac: int
    version: str

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "map": self.map_name,
            "game": self.game,
            "app_id": self.app_id,
            "players": self.players,
            "max_players": self.max_players,
            "bots": self.bots,
            "version": self.version,
        }


class _Buffer:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.offset = 0

    def byte(self) -> int:
        if self.offset >= len(self.payload):
            raise A2SError("truncated A2S response")
        value = self.payload[self.offset]
        self.offset += 1
        return value

    def ushort(self) -> int:
        if self.offset + 2 > len(self.payload):
            raise A2SError("truncated A2S response")
        value = struct.unpack_from("<H", self.payload, self.offset)[0]
        self.offset += 2
        return value

    def string(self) -> str:
        end = self.payload.find(b"\x00", self.offset)
        if end == -1:
            raise A2SError("unterminated string in A2S response")
        raw = self.payload[self.offset : end]
        self.offset = end + 1
        return raw.decode("utf-8", errors="replace")


def parse_info(payload: bytes) -> ServerInfo:
    """Parse an ``A2S_INFO`` (type 0x49) payload, including the 4-byte header."""
    if not payload.startswith(HEADER):
        raise A2SError("response is not a Valve query packet")
    kind = payload[4:5]
    if kind not in (b"I", b"m"):
        raise A2SError(f"unexpected A2S response type {kind!r}")
    reader = _Buffer(payload)
    reader.offset = 5
    reader.byte()  # protocol version
    name = reader.string()
    map_name = reader.string()
    folder = reader.string()
    game = reader.string()
    app_id = reader.ushort()
    players = reader.byte()
    max_players = reader.byte()
    bots = reader.byte()
    server_type = chr(reader.byte())
    environment = chr(reader.byte())
    visibility = reader.byte()
    vac = reader.byte()
    version = reader.string()
    return ServerInfo(
        name=name,
        map_name=map_name,
        folder=folder,
        game=game,
        app_id=app_id,
        players=players,
        max_players=max_players,
        bots=bots,
        server_type=server_type,
        environment=environment,
        visibility=visibility,
        vac=vac,
        version=version,
    )


def query(
    host: str = "127.0.0.1",
    port: int = 27015,
    *,
    timeout: float = 5.0,
    attempts: int = 2,
) -> ServerInfo:
    """Send ``A2S_INFO`` and return the parsed reply.

    Raises :class:`A2SError` on timeout, refusal, or a malformed payload.
    """
    last_error = "no reply"
    for _attempt in range(max(1, attempts)):
        payload = _exchange(host, port, A2S_INFO_REQUEST, timeout)
        if payload is None:
            last_error = f"no reply from {host}:{port} within {timeout:g}s"
            continue
        if payload[4:5] == b"A":
            challenge = payload[5:9]
            if len(challenge) != 4:
                last_error = "malformed challenge"
                continue
            payload = _exchange(host, port, A2S_INFO_REQUEST + challenge, timeout)
            if payload is None:
                last_error = f"no reply after challenge from {host}:{port}"
                continue
        if payload[4:5] == b"E":
            raise A2SError(f"server rejected the query on {host}:{port}")
        try:
            return parse_info(payload)
        except A2SError as error:
            last_error = str(error)
    raise A2SError(last_error)


def _exchange(host: str, port: int, request: bytes, timeout: float) -> bytes | None:
    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(request, (host, port))
            try:
                payload, _address = sock.recvfrom(65535)
            except TimeoutError:
                return None
    except OSError as error:
        raise A2SError(f"query to {host}:{port} failed: {error}") from None
    if not payload.startswith(HEADER):
        return None
    return payload
