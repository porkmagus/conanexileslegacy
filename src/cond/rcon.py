"""Minimal Source RCON client (stdlib only).

Conan Exiles speaks the Source RCON protocol (the wiki calls it
Minecraft-compatible; the packet format is Valve's). Only two operations are
needed: authenticate, and run a command. Passwords are never placed on a
command line: the CLI reads them from the environment.

No command is invented here. The documented commands used by the runtime are
``broadcast`` (chat message) and, when the server confirms support, ``shutdown``.
Unsupported commands surface as a server error string, which callers treat as
"not available" rather than assuming success.
"""

from __future__ import annotations

import socket
import struct
import time

from .errors import RconError

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0


class RconClient:
    def __init__(self, host: str, port: int, password: str, *, timeout: float = 5.0) -> None:
        if not password:
            raise RconError("RCON password is empty")
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._request_id = 0

    # ---- transport ------------------------------------------------------
    def connect(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as error:
            raise RconError(f"cannot connect to RCON {self.host}:{self.port}: {error}") from None
        self._authenticate()

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _send(self, request_id: int, kind: int, body: str) -> None:
        assert self._sock is not None
        payload = struct.pack("<ii", request_id, kind) + body.encode("utf-8") + b"\x00\x00"
        self._sock.sendall(struct.pack("<i", len(payload)) + payload)

    def _read_packet(self) -> tuple[int, int, str]:
        assert self._sock is not None
        header = _recv_exact(self._sock, 4)
        (size,) = struct.unpack("<i", header)
        if size < 8 or size > 65536:
            raise RconError(f"invalid RCON packet size {size}")
        payload = _recv_exact(self._sock, size)
        request_id, kind = struct.unpack_from("<ii", payload, 0)
        body = payload[8:].rstrip(b"\x00").decode("utf-8", errors="replace")
        return request_id, kind, body

    def _authenticate(self) -> None:
        request_id = self._next_id()
        self._send(request_id, SERVERDATA_AUTH, self.password)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                response_id, kind, body = self._read_packet()
            except TimeoutError:
                break
            if response_id == -1:
                raise RconError("RCON authentication failed")
            # Conan answers with id 0 and the body "Authenticated."; other
            # implementations echo the request id. Accept either, instead of
            # blocking until the timeout on a server that did authenticate.
            if kind == SERVERDATA_AUTH_RESPONSE and body:
                return
            if response_id == request_id:
                return
        raise RconError("RCON authentication timed out")

    def execute(self, command: str) -> str:
        if self._sock is None:
            raise RconError("RCON client is not connected")
        request_id = self._next_id()
        self._send(request_id, SERVERDATA_EXECCOMMAND, command)
        chunks: list[str] = []
        deadline = time.monotonic() + self.timeout
        self._sock.settimeout(min(1.0, self.timeout))
        while time.monotonic() < deadline:
            try:
                response_id, kind, body = self._read_packet()
            except TimeoutError:
                if chunks:
                    break
                continue
            # Conan answers command packets with type 2 as well as type 0, so
            # both are accepted; anything else is protocol noise.
            if kind not in (SERVERDATA_RESPONSE_VALUE, SERVERDATA_AUTH_RESPONSE):
                continue
            chunks.append(body)
            # Conan can answer with the previous request id (the first command
            # after auth came back with the auth id), so stop on our id or when
            # the reply looks complete rather than waiting for a match that may
            # never arrive.
            if response_id == request_id or len(body) < 4000:
                break
        if not chunks:
            raise RconError(f"no response to RCON command {command.split(' ', 1)[0]!r}")
        return "".join(chunks)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> RconClient:
        self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buffer = bytearray()
    while len(buffer) < size:
        chunk = sock.recv(size - len(buffer))
        if not chunk:
            raise RconError("RCON connection closed by server")
        buffer.extend(chunk)
    return bytes(buffer)


def broadcast(host: str, port: int, password: str, message: str, *, timeout: float = 5.0) -> str:
    with RconClient(host, port, password, timeout=timeout) as client:
        return client.execute(f"broadcast {message}")
