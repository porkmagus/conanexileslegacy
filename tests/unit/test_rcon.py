"""Source RCON client, exercised against a local protocol-faithful server."""

from __future__ import annotations

import socket
import struct
import threading

import pytest

from cond.errors import RconError
from cond.rcon import RconClient, broadcast


class FakeRconServer(threading.Thread):
    def __init__(self, password: str = "rcon-secret") -> None:
        super().__init__(daemon=True)
        self.password = password
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.commands: list[str] = []
        self._stop = threading.Event()
        self.authenticated = False
        self._auth_id = 0
        self.reply = "Message has been broadcast."

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with connection:
                self._handle(connection)

    def _read_packet(self, connection: socket.socket) -> tuple[int, int, str] | None:
        header = connection.recv(4)
        if len(header) < 4:
            return None
        (size,) = struct.unpack("<i", header)
        payload = b""
        while len(payload) < size:
            chunk = connection.recv(size - len(payload))
            if not chunk:
                return None
            payload += chunk
        request_id, kind = struct.unpack_from("<ii", payload, 0)
        body = payload[8:].rstrip(b"\x00").decode()
        return request_id, kind, body

    def _send(self, connection: socket.socket, request_id: int, kind: int, body: str) -> None:
        payload = struct.pack("<ii", request_id, kind) + body.encode() + b"\x00\x00"
        connection.sendall(struct.pack("<i", len(payload)) + payload)

    def _handle(self, connection: socket.socket) -> None:
        packet = self._read_packet(connection)
        if packet is None:
            return
        request_id, kind, body = packet
        if kind != 3:
            return
        if body != self.password:
            self._send(connection, -1, 2, "")
            return
        self.authenticated = True
        # Conan: auth replies with id 0 and a body; command replies reuse the
        # auth id and type 2.
        self._auth_id = request_id
        self._send(connection, 0, 2, "Authenticated.")
        packet = self._read_packet(connection)
        if packet is None:
            return
        _request_id, _kind, body = packet
        self.commands.append(body)
        self._send(connection, self._auth_id, 2, self.reply)

    def stop(self) -> None:
        self._stop.set()
        self.sock.close()


def test_authenticate_and_execute():
    server = FakeRconServer()
    server.start()
    try:
        with RconClient("127.0.0.1", server.port, "rcon-secret", timeout=2) as client:
            reply = client.execute("listplayers")
        assert reply == "Message has been broadcast."
        assert server.commands == ["listplayers"]
        assert server.authenticated
    finally:
        server.stop()


def test_wrong_password_is_reported():
    server = FakeRconServer(password="expected-secret")
    server.start()
    try:
        with pytest.raises(RconError, match="authentication failed"):
            RconClient("127.0.0.1", server.port, "wrong-secret", timeout=1).connect()
    finally:
        server.stop()


def test_connection_refused_is_reported():
    with pytest.raises(RconError, match="cannot connect"):
        RconClient("127.0.0.1", 1, "secret", timeout=0.3).connect()


def test_empty_password_is_refused_locally():
    with pytest.raises(RconError, match="empty"):
        RconClient("127.0.0.1", 25575, "", timeout=1)


def test_broadcast_helper_builds_the_documented_command():
    server = FakeRconServer()
    server.start()
    try:
        broadcast("127.0.0.1", server.port, "rcon-secret", "Server is shutting down.", timeout=2)
        assert server.commands == ["broadcast Server is shutting down."]
    finally:
        server.stop()
