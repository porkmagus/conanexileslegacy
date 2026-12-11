"""Discord notifications: validation, filtering, retries, queueing, secrets."""

from __future__ import annotations

import threading
import time

import pytest

from cond.errors import NotifyError
from cond.events import (
    DEFAULT_CATEGORIES,
    Event,
    NotificationService,
    NotifyConfig,
    TransportError,
    build_payload,
    parse_event_categories,
    sanitize,
    validate_webhook_url,
)

GOOD_URL = "https://discord.com/api/webhooks/123456789012345678/" + "a" * 64


def config(**overrides) -> NotifyConfig:
    base = {"enabled": True, "url": GOOD_URL, "events": DEFAULT_CATEGORIES}
    base.update(overrides)
    return NotifyConfig(**base)


class FakeTransport:
    def __init__(self, failures: list[Exception | None] | None = None) -> None:
        self.payloads: list[dict] = []
        self.failures = list(failures or [])

    def send(self, payload):
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        self.payloads.append(payload)


def event(**overrides) -> Event:
    base = {
        "kind": "server-ready",
        "category": "ready",
        "title": "Server ready",
        "message": "The world is loaded.",
    }
    base.update(overrides)
    return Event(**base)


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        GOOD_URL,
        "https://discordapp.com/api/webhooks/123456789012345678/" + "b" * 64,
        "https://canary.discord.com/api/webhooks/123456789012345678/" + "c" * 64,
        "https://discord.com/api/v10/webhooks/123456789012345678/" + "d" * 64,
    ],
)
def test_official_webhook_urls_are_accepted(url):
    assert validate_webhook_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://discord.com/api/webhooks/123/abc",
        "https://evil.example/api/webhooks/123456789012345678/" + "e" * 64,
        "https://discord.com/api/webhooks/1/short",
        "https://discord.com/api/webhooks/123456789012345678/" + "f" * 64 + "?wait=true",
        "https://user:pass@discord.com/api/webhooks/123456789012345678/" + "g" * 64,
        "https://discord.com:8443/api/webhooks/123456789012345678/" + "h" * 64,
        "",
    ],
)
def test_unsafe_or_malformed_webhook_urls_are_refused(url):
    with pytest.raises(ValueError):
        validate_webhook_url(url)


def test_validation_errors_never_echo_the_token():
    token = "s" * 64
    url = f"https://evil.example/api/webhooks/123456789012345678/{token}"
    with pytest.raises(ValueError) as caught:
        validate_webhook_url(url)
    assert token not in str(caught.value)


def test_event_categories_parse_and_validate():
    assert parse_event_categories(None) == tuple(sorted(DEFAULT_CATEGORIES))
    assert parse_event_categories("") == ()
    assert parse_event_categories("ready, mods,ready") == ("mods", "ready")
    assert "restore" in parse_event_categories("all")
    with pytest.raises(ValueError):
        parse_event_categories("ready,everything")


# ---------------------------------------------------------------------------
# payload
# ---------------------------------------------------------------------------
def test_sanitize_strips_controls_and_neutralises_mentions():
    text = sanitize("line\x00 one\n\n@everyone @here", 100)
    assert "\x00" not in text and "\n" not in text
    assert "@everyone" not in text and "@here" not in text
    assert "\u200b" in text


def test_payload_has_no_mentions_and_bounded_fields():
    item = event(
        fields=(("Server", "x" * 2000), ("Players", "3")),
    )
    payload = build_payload(item, config())
    assert payload["allowed_mentions"] == {"parse": []}
    embed = payload["embeds"][0]
    assert embed["title"] == "Server ready"
    assert len(embed["fields"][0]["value"]) <= 900
    assert embed["footer"]["text"].startswith("Conan Exiles Legacy")
    assert payload["username"] == "Conan Exiles Legacy"


def test_config_destination_never_contains_the_token():
    status_url = config().destination()
    assert status_url == "discord.com"
    assert "a" * 64 not in str(status_url)


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------
def test_filtered_events_are_not_queued():
    transport = FakeTransport()
    service = NotificationService(config(events=frozenset({"mods"})), transport)
    assert service.emit(event(category="ready")) is False
    assert service.stats.filtered == 1


def test_duplicate_events_are_suppressed_within_the_window():
    transport = FakeTransport()
    service = NotificationService(config(), transport, dedupe_window=60.0, clock=lambda: 100.0)
    assert service.emit(event()) is True
    assert service.emit(event()) is False
    assert service.stats.deduped == 1


def test_a_full_queue_drops_events_instead_of_blocking():
    transport = FakeTransport()
    service = NotificationService(config(), transport, queue_size=1, dedupe_window=0.0)
    service._thread = threading.Thread()  # prevent lazy autostart for this check
    assert service.emit(event(title="one")) is True
    assert service.emit(event(title="two")) is False
    assert service.emit(event(title="three")) is False
    assert service.stats.dropped == 2


def test_worker_delivers_a_sanitized_payload():
    transport = FakeTransport()
    service = NotificationService(config(), transport)
    service.start()
    try:
        assert service.emit(event(message="hello @everyone")) is True
        assert wait_for(lambda: len(transport.payloads) == 1)
        assert "@everyone" not in transport.payloads[0]["embeds"][0]["description"]
        assert service.stats.sent == 1
    finally:
        service.close()


def test_429_is_retried_after_retry_after_without_sleeping_for_real():
    sleeps: list[float] = []
    transport = FakeTransport([TransportError("limited", retryable=True, retry_after=2.0)])
    service = NotificationService(config(), transport, sleep=sleeps.append, retry_base=0)
    service.start()
    try:
        service.emit(event())
        assert wait_for(lambda: service.stats.sent == 1)
        assert sleeps == [2.0]
    finally:
        service.close()


def test_5xx_is_retried_and_4xx_is_permanent():
    retryable = FakeTransport(
        [TransportError("boom", retryable=True), TransportError("boom", retryable=True), None]
    )
    service = NotificationService(config(), retryable, sleep=lambda _s: None, retry_base=0)
    service.start()
    try:
        service.emit(event())
        assert wait_for(lambda: service.stats.sent == 1)
    finally:
        service.close()

    permanent = FakeTransport([TransportError("bad request", retryable=False)])
    service = NotificationService(config(), permanent, sleep=lambda _s: None)
    service.start()
    try:
        service.emit(event(title="another"))
        assert wait_for(lambda: service.stats.failed == 1)
        assert permanent.payloads == []
        assert service.stats.last_error == "bad request"
    finally:
        service.close()


def test_a_transport_bug_does_not_kill_the_worker():
    class Exploding(FakeTransport):
        def send(self, payload):
            raise RuntimeError("bug in transport")

    transport = Exploding()
    service = NotificationService(config(), transport)
    service.start()
    try:
        service.emit(event())
        assert wait_for(lambda: service.stats.failed == 1)
        assert service._thread is not None and service._thread.is_alive()
    finally:
        service.close()


def test_shutdown_is_bounded_when_the_transport_blocks():
    class Blocking:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        def send(self, payload):
            self.started.set()
            self.release.wait(5)

    transport = Blocking()
    service = NotificationService(config(), transport)
    service.start()
    service.emit(event())
    assert transport.started.wait(2)
    started = time.monotonic()
    service.close(timeout=0.1)
    assert time.monotonic() - started < 2
    transport.release.set()


def test_send_blocking_reports_failure_as_a_notify_error():
    transport = FakeTransport([TransportError("nope", retryable=False)])
    service = NotificationService(config(), transport, sleep=lambda _s: None)
    with pytest.raises(NotifyError, match="nope"):
        service.send_blocking(event(), timeout=1)


def test_status_reports_no_secret():
    service = NotificationService(config(), FakeTransport())
    status = service.status()
    assert status["enabled"] is True
    assert status["destination"] == "discord.com"
    assert "a" * 64 not in str(status)
    assert status["events"]
