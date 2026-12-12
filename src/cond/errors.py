"""Errors raised by the runtime.

Every operational failure that is expected during normal running (bad config,
Steam unreachable, verification failure, backup error) raises a subclass of
:class:`ConanError` with a stable ``code`` so tests and the CLI can act on the
class of failure instead of matching English text.
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CONFIG = 78  # EX_CONFIG from sysexits.h


class ConanError(Exception):
    """Base class for all operational errors."""

    code = "conan-error"
    exit_code = EXIT_FAILURE

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - trivial
        if self.hint:
            return f"{self.message} ({self.hint})"
        return self.message


class ConfigError(ConanError):
    code = "config"
    exit_code = EXIT_CONFIG


class SteamError(ConanError):
    code = "steam"


class Interrupted(ConanError):
    """A long job was stopped on purpose (container stop, operator request).

    It is not a failure: the caller reports it as a planned shutdown and exits
    cleanly, so a stop during a first install does not look like a crash.
    """

    code = "interrupted"


class VerificationError(ConanError):
    code = "verification"


class UpdateError(ConanError):
    code = "update"


class ModsError(ConanError):
    code = "mods"


class BackupError(ConanError):
    code = "backup"


class RestoreError(ConanError):
    code = "restore"


class ProcessError(ConanError):
    code = "process"


class NotReadyError(ConanError):
    code = "not-ready"


class A2SError(ConanError):
    code = "a2s"


class RconError(ConanError):
    code = "rcon"


class WorkshopError(ConanError):
    code = "workshop"


class NotifyError(ConanError):
    code = "notify"


class RemoteError(ConanError):
    """An S3-compatible storage operation failed or was refused."""

    code = "remote"


class EncryptionError(ConanError):
    """Client-side encryption is enabled but unavailable or failed."""

    code = "encryption"


class StorageError(ConanError):
    """A storage report or cleanup operation was refused."""

    code = "storage"


class DiagnosticsError(ConanError):
    """A diagnostic export could not be written safely."""

    code = "diagnostics"

