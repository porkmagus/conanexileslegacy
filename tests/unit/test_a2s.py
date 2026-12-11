"""A2S query: the only honest local readiness signal."""

from __future__ import annotations

import socket
import struct
import threading
import time

import pytest

from cond.a2s import parse_info, query
from cond.errors import A2SError


def info_payload(
    *,
    name: str = "Legacy Test",
    map_name: str = "ConanSandbox",
    players: int = 2,
    max_players: int = 20,
    bots: int = 0,
) -> bytes:
    body = (
        b"\xff\xff\xff\xffI"
        + bytes([17])
        + name.encode() + b"\x00"
        + map_name.encode() + b"\x00"
        + b"ConanSandbox\x00"
        + b"Conan Exiles\x00"
        + struct.pack("<H", 443030 & 0xFFFF)  # A2S carries a 16-bit app id
        + bytes([players, max_players, bots])
        + b"d"  # dedicated
        + b"l"  # linux
        + bytes([0, 0])  # visibility, vac
        + b"1.2.3\x00"
    )
    return body


class UdpServer(threading.Thread):
    def __init__(self, responder) -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.responder = responder
        self._stop = threading.Event()
        self.requests: list[bytes] = []

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                payload, address = self.sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            self.requests.append(payload)
            reply = self.responder(payload)
            if reply:
                self.sock.sendto(reply, address)

    def stop(self) -> None:
        self._stop.set()
        self.sock.close()


def test_parse_info_reads_the_documented_fields():
    info = parse_info(info_payload())
    assert info.name == "Legacy Test"
    assert info.map_name == "ConanSandbox"
    assert info.app_id == 443030 & 0xFFFF
    assert info.players == 2
    assert info.max_players == 20
    assert info.server_type == "d"


def test_query_against_a_local_udp_server():
    server = UdpServer(lambda _payload: info_payload(players=7))
    server.start()
    try:
        info = query("127.0.0.1", server.port, timeout=1.0)
        assert info.players == 7
        assert server.requests[0].startswith(b"\xff\xff\xff\xffTSource Engine Query\x00")
    finally:
        server.stop()


def test_challenge_is_answered_and_retried():
    challenge = b"\xde\xad\xbe\xef"

    def responder(payload: bytes) -> bytes:
        if payload.endswith(challenge):
            return info_payload(name="After Challenge")
        return b"\xff\xff\xff\xffA" + challenge

    server = UdpServer(responder)
    server.start()
    try:
        info = query("127.0.0.1", server.port, timeout=1.0)
        assert info.name == "After Challenge"
        assert len(server.requests) == 2
    finally:
        server.stop()


def test_no_reply_raises():
    server = UdpServer(lambda _payload: b"")
    server.start()
    try:
        with pytest.raises(A2SError, match="no reply"):
            query("127.0.0.1", server.port, timeout=0.2, attempts=1)
    finally:
        server.stop()


def test_malformed_payload_raises():
    with pytest.raises(A2SError):
        parse_info(b"not a valve packet")
    with pytest.raises(A2SError):
        parse_info(b"\xff\xff\xff\xffI" + bytes([17]) + b"truncated")
    with pytest.raises(A2SError):
        parse_info(b"\xff\xff\xff\xffZ" + b"?")


def test_rejection_packet_raises():
    server = UdpServer(lambda _payload: b"\xff\xff\xff\xffE" + b"nope")
    server.start()
    try:
        with pytest.raises(A2SError, match="rejected"):
            query("127.0.0.1", server.port, timeout=0.5, attempts=1)
    finally:
        server.stop()


def test_query_time_is_bounded():
    started = time.monotonic()
    with pytest.raises(A2SError):
        query("127.0.0.1", 1, timeout=0.1, attempts=1)
    assert time.monotonic() - started < 2.0
