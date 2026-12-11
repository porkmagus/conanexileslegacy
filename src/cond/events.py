"""Opt-in event notifications over a Discord webhook.

Design constraints, in order of importance:

1. **Off by default.** No URL, no network calls, no imports that phone home.
2. **Never on the critical path.** Events are queued; a full queue drops the
   event instead of delaying a restart, a backup or a shutdown.
3. **Bounded.** One HTTP timeout, a handful of retries, a capped ``Retry-After``
   and a shutdown deadline.
4. **Secret-safe.** The webhook URL is a credential. It is never logged and never
   appears in status output; errors carry a status code, not the URL.
5. **Mention-safe.** Every payload sets ``allowed_mentions: {parse: []}`` and
   escapes ``@everyone``/``@here`` in untrusted text as a second line of defence.

Only the official Discord webhook destination is accepted: HTTPS, a
``discord.com``/``discordapp.com`` host, and a ``/api/webhooks/<id>/<token>``
path. Redirects are refused, so a compromised or misconfigured endpoint cannot
bounce the token to another host.
"""

from __future__ import annotations

import contextlib
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .errors import NotifyError

CATEGORIES = (
    "ready",
    "maintenance",
    "countdown",
    "update",
    "mods",
    "backup",
    "restore",
    "crash",
    "stopped",
)
DEFAULT_CATEGORIES = frozenset(
    {"ready", "maintenance", "countdown", "update", "mods", "backup", "restore", "crash", "stopped"}
)

ALLOWED_HOSTS = frozenset({"discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"})
_WEBHOOK_PATH = re.compile(r"^/api(?:/v\d+)?/webhooks/(?P<id>\d{5,25})/(?P<token>[A-Za-z0-9._-]{20,})$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MAX_TITLE = 200
MAX_DESCRIPTION = 1800
MAX_FIELD_VALUE = 900
MAX_FIELDS = 8
MAX_RESPONSE_BYTES = 64 * 1024
MAX_RETRY_AFTER = 30.0

USER_AGENT = "conanexileslegacy-conand/1.1 (+https://github.com/porkmagus/conanexileslegacy)"

COLORS = {
    "info": 0xB07A3C,  # warm bronze
    "warning": 0xD08A2E,  # amber
    "error": 0xB03A2E,  # iron red
}


@dataclass(frozen=True)
class Event:
    kind: str
    category: str
    title: str
    message: str
    severity: str = "info"
    fields: tuple[tuple[str, str], ...] = ()
    dedupe_key: str | None = None
    at: float | None = None

    def cache_key(self) -> str:
        return self.dedupe_key or f"{self.kind}:{self.title}"


@dataclass(frozen=True)
class NotifyConfig:
    enabled: bool = False
    url: str = ""
    events: frozenset[str] = DEFAULT_CATEGORIES
    server_name: str = "Conan Exiles Legacy"
    version: str = "1.1.0"

    @classmethod
    def from_settings(cls, settings: Any) -> NotifyConfig:
        return cls(
            enabled=bool(settings.discord_webhook_url),
            url=settings.discord_webhook_url,
            events=frozenset(settings.discord_events),
            server_name=settings.server_name,
            version=__version__,
        )

    def destination(self) -> str | None:
        """Host-only description of the destination; never includes the token."""
        if not self.enabled:
            return None
        try:
            return (urlsplit(self.url).hostname or "").lower() or None
        except ValueError:  # pragma: no cover - validated at config time
            return None


class TransportError(Exception):
    def __init__(self, message: str, *, retryable: bool, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after


def validate_webhook_url(value: str) -> str:
    """Return the normalised URL or raise ``ValueError`` with a safe message."""
    text = (value or "").strip()
    if not text:
        raise ValueError("the webhook URL is empty")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValueError("the webhook URL is not a valid URL") from None
    if parts.scheme != "https":
        raise ValueError("the webhook URL must use https://")
    if parts.username or parts.password:
        raise ValueError("the webhook URL must not embed credentials")
    if parts.query or parts.fragment:
        raise ValueError("the webhook URL must not contain a query string or fragment")
    if parts.port not in (None, 443):
        raise ValueError("the webhook URL must use the default HTTPS port")
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(
            "the webhook URL host must be one of: " + ", ".join(sorted(ALLOWED_HOSTS))
        )
    if not _WEBHOOK_PATH.match(parts.path):
        raise ValueError(
            "the webhook URL path must look like /api/webhooks/<id>/<token>"
        )
    return text


def parse_event_categories(value: str | None) -> tuple[str, ...]:
    """Parse ``DISCORD_EVENTS``. An empty string means "no events"."""
    if value is None:
        return tuple(sorted(DEFAULT_CATEGORIES))
    text = value.strip()
    if not text:
        return ()
    selected: list[str] = []
    for chunk in text.split(","):
        item = chunk.strip().lower()
        if not item:
            raise ValueError("DISCORD_EVENTS contains an empty entry")
        if item == "all":
            item = "all"
        if item != "all" and item not in CATEGORIES:
            raise ValueError(
                f"DISCORD_EVENTS entry {item!r} is not one of: " + ", ".join(CATEGORIES)
            )
        if item not in selected:
            selected.append(item)
    if "all" in selected:
        return tuple(sorted(CATEGORIES))
    return tuple(sorted(selected))


def sanitize(value: Any, limit: int) -> str:
    """One-line, control-free, mention-safe text of bounded length."""
    text = "" if value is None else str(value)
    text = _CONTROL.sub("", text)
    text = " ".join(text.split())
    # allowed_mentions already neutralises pings; this keeps the text readable
    # even if a client ignores it.
    text = text.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def build_payload(event: Event, config: NotifyConfig, *, wall: Callable[[], float] = time.time) -> dict[str, Any]:
    fields: list[dict[str, Any]] = []
    for name, value in event.fields[:MAX_FIELDS]:
        rendered = sanitize(value, MAX_FIELD_VALUE)
        if not rendered:
            continue
        fields.append({"name": sanitize(name, 100), "value": rendered, "inline": True})
    embed: dict[str, Any] = {
        "title": sanitize(event.title, MAX_TITLE),
        "description": sanitize(event.message, MAX_DESCRIPTION),
        "color": COLORS.get(event.severity, COLORS["info"]),
        "timestamp": datetime.fromtimestamp(event.at or wall(), UTC).isoformat(timespec="seconds"),
    }
    if fields:
        embed["fields"] = fields
    footer = sanitize(f"{config.server_name} · conand {config.version}", 2048)
    if footer:
        embed["footer"] = {"text": footer}
    return {
        "username": sanitize("Conan Exiles Legacy", 80),
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DiscordWebhookTransport:
    """One bounded POST to a validated Discord webhook."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 5.0,
        opener: Callable[[urllib.request.Request, float], Any] | None = None,
    ) -> None:
        self._url = validate_webhook_url(url)
        self.timeout = timeout
        self._opener = opener or self._default_open

    @staticmethod
    def _default_open(request: urllib.request.Request, timeout: float):
        opener = urllib.request.build_opener(_NoRedirect())
        return opener.open(request, timeout=timeout)

    def send(self, payload: Mapping[str, Any]) -> None:
        body = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with self._opener(request, self.timeout) as response:
                status = int(getattr(response, "status", 200))
                response.read(MAX_RESPONSE_BYTES)
            if status >= 400:
                raise TransportError(f"Discord webhook returned HTTP {status}", retryable=False)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                retry_after = _retry_after(error)
                raise TransportError(
                    "Discord rate-limited the webhook (HTTP 429)",
                    retryable=True,
                    retry_after=retry_after if retry_after is not None else 5.0,
                ) from None
            if 500 <= error.code < 600:
                raise TransportError(
                    f"Discord webhook returned HTTP {error.code}", retryable=True
                ) from None
            raise TransportError(
                f"Discord webhook rejected the message (HTTP {error.code})", retryable=False
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise TransportError(f"cannot reach Discord: {reason}", retryable=True) from None


def _retry_after(error: urllib.error.HTTPError) -> float | None:
    body = None
    try:
        body = error.read(8192)
    except Exception:
        body = None
    if body:
        try:
            document = json.loads(body.decode("utf-8"))
            value = document.get("retry_after")
            if value is not None:
                return max(0.0, min(MAX_RETRY_AFTER, float(value)))
        except (ValueError, TypeError, AttributeError):
            pass
    header = error.headers.get("Retry-After") if error.headers else None
    if header:
        try:
            return max(0.0, min(MAX_RETRY_AFTER, float(header)))
        except (TypeError, ValueError):
            return None
    return None


@dataclass
class NotificationStats:
    sent: int = 0
    failed: int = 0
    dropped: int = 0
    filtered: int = 0
    deduped: int = 0
    last_error: str | None = None
    last_sent_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "filtered": self.filtered,
            "deduped": self.deduped,
            "last_error": self.last_error,
            "last_sent_at": self.last_sent_at,
        }


class NotificationService:
    """Bounded, non-blocking queue in front of an injectable transport."""

    def __init__(
        self,
        config: NotifyConfig,
        transport: Any | None = None,
        *,
        dedupe_window: float = 60.0,
        queue_size: int = 64,
        max_attempts: int = 3,
        retry_base: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        log: Any | None = None,
    ) -> None:
        self.config = config
        self.transport = transport
        self.dedupe_window = dedupe_window
        self.queue_size = queue_size
        self.max_attempts = max(1, max_attempts)
        self.retry_base = retry_base
        self.clock = clock
        self.wall = wall
        self.sleep = sleep
        self.log = log
        self.stats = NotificationStats()
        self._queue: queue.Queue[Event | None] = queue.Queue(maxsize=queue_size)
        self._dedupe: dict[str, float] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._thread: threading.Thread | None = None

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if not self.config.enabled or self._thread is not None:
            return
        if self.transport is None:
            self.transport = DiscordWebhookTransport(self.config.url)
        self._thread = threading.Thread(target=self._run, name="notify", daemon=True)
        self._thread.start()

    def close(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._closed = True
        if self._thread is None:
            return
        with contextlib.suppress(queue.Full):  # full queue is already shutting down
            self._queue.put_nowait(None)
        self._thread.join(timeout)
        if self._thread.is_alive() and self.log is not None:
            self.log.warn("notification worker did not stop within its deadline", timeout=timeout)

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def event_enabled(self, event: Event) -> bool:
        return self.config.enabled and event.category in self.config.events

    # ---- producer --------------------------------------------------------
    def emit(self, event: Event) -> bool:
        """Queue one event. Never blocks and never raises."""
        if not self.event_enabled(event):
            self.stats.filtered += 1
            return False
        now = self.clock()
        with self._lock:
            key = event.cache_key()
            last = self._dedupe.get(key)
            if last is not None and now - last < self.dedupe_window:
                self.stats.deduped += 1
                return False
            self._dedupe[key] = now
            if len(self._dedupe) > 512:  # bound the map; keep the newest half
                ordered = sorted(self._dedupe.items(), key=lambda item: item[1], reverse=True)
                self._dedupe = dict(ordered[:256])
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                self.stats.dropped += 1
                if self.log is not None:
                    self.log.debug("notification queue full; dropping event", kind=event.kind)
                return False
        if self._thread is None:
            # No worker yet (emit before start): start lazily so an event is not
            # stranded in the queue.
            self.start()
        return True

    # ---- worker ----------------------------------------------------------
    def _run(self) -> None:
        while True:
            try:
                event = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._closed:
                    return
                continue
            if event is None:
                return
            if self._closed and self._queue.empty():
                return
            self._deliver(event)

    def _deliver(self, event: Event) -> bool:
        if self.transport is None:  # pragma: no cover - defensive
            self.stats.failed += 1
            self.stats.last_error = "no transport configured"
            return False
        payload = build_payload(event, self.config, wall=self.wall)
        delay = self.retry_base
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.transport.send(payload)
                self.stats.sent += 1
                self.stats.last_sent_at = self.wall()
                self.stats.last_error = None
                return True
            except TransportError as error:
                self.stats.last_error = error.message
                if not error.retryable or attempt >= self.max_attempts or self._closed:
                    break
                wait = error.retry_after if error.retry_after is not None else delay
                wait = max(0.0, min(MAX_RETRY_AFTER, wait))
                self.sleep(wait)
                delay = min(MAX_RETRY_AFTER, delay * 2)
            except Exception as error:
                self.stats.last_error = f"notification transport error: {error}"
                break
        self.stats.failed += 1
        if self.log is not None:
            self.log.warn("notification delivery failed", kind=event.kind, reason=self.stats.last_error)
        return False

    # ---- synchronous path ------------------------------------------------
    def send_blocking(self, event: Event, *, timeout: float = 10.0) -> bool:
        """Deliver one event now (CLI ``notify test`` and manual restores)."""
        if not self.event_enabled(event):
            raise NotifyError("notifications are disabled or this category is filtered out")
        if self.transport is None:
            self.transport = DiscordWebhookTransport(self.config.url)
        deadline = time.monotonic() + timeout
        payload = build_payload(event, self.config, wall=self.wall)
        delay = self.retry_base
        last_error = "notification failed"
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.transport.send(payload)
                self.stats.sent += 1
                self.stats.last_sent_at = self.wall()
                return True
            except TransportError as error:
                last_error = error.message
                if not error.retryable or attempt >= self.max_attempts:
                    break
                wait = error.retry_after if error.retry_after is not None else delay
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.sleep(min(wait, remaining))
                delay = min(MAX_RETRY_AFTER, delay * 2)
        self.stats.failed += 1
        self.stats.last_error = last_error
        raise NotifyError(last_error)

    def status(self) -> dict[str, Any]:
        payload = {
            "enabled": self.config.enabled,
            "destination": self.config.destination(),
            "events": sorted(self.config.events),
            "queued": self._queue.qsize(),
            "worker": bool(self._thread and self._thread.is_alive()),
            **self.stats.as_dict(),
        }
        return payload
