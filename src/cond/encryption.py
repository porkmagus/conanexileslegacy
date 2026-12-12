"""Authenticated client-side encryption for offsite backups.

The archive is encrypted with `age <https://age-encryption.org>`_, a small,
maintained and interoperable tool. Nothing here implements cryptography: the
module builds one argv, runs the binary, and checks that it produced output.

Rules that the rest of the runtime relies on:

* Encryption is only used for the remote copy. The local archive stays exactly
  as it was.
* `age` is required when encryption is enabled. A missing binary, a malformed
  recipient or a failed run is a hard error - a plaintext upload is never used
  as a fallback.
* The recipient is a public key. The identity (private key) is only read by the
  restore path, so an upload-only host never needs it.
* Ciphertext is checked for the age header before a restore attempts to decrypt
  it, so a truncated or foreign object fails with a precise message.

Low-priority helpers (opt-in)
-----------------------------
With ``BACKUP_LOW_PRIORITY`` set, the external ``age`` child is launched
through ``nice -n 19`` and ``ionice -c 3`` when those tools exist. The kernel
caveats are real and deliberate:

* ``setpriority(2)`` and ``ioprio_set(2)`` are inherited across ``fork``/``exec``
  and cannot be raised back without ``CAP_SYS_NICE``, so the *runtime process
  itself* is never reniced - the Wine/game child it spawns would inherit the
  lowered priority forever. Only short-lived helper children are wrapped.
* In-process gzip, SHA-256 and the upload loop cannot be deprioritised per
  thread (Linux nice is a per-thread-group attribute); leaving them at normal
  priority is the safe choice. For whole-service prioritisation use cgroup v2
  ``CPUWeight``/``IOWeight`` on the conand systemd slice with the game in its
  own slice - that is the supported mechanism, not ``nice``.
* No privilege is ever used or required: a missing ``nice``/``ionice`` simply
  means the helper runs at normal priority (logged once).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from .envcfg import EncryptionSettings
from .errors import EncryptionError
from .fsutil import run_command
from .log import Logger

AGE_MAGIC = b"age-encryption.org/v1"
SUFFIX = ".age"
DEFAULT_BINARY = "age"
BINARY_ENV = "CONAND_AGE_BIN"
DEFAULT_TIMEOUT = 3600.0


def recipient_fingerprint(recipient: str) -> str:
    """A short, non-secret identifier for a public recipient."""
    return hashlib.sha256(recipient.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class CipherInfo:
    scheme: str
    recipient: str

    def as_dict(self) -> dict[str, str]:
        return {
            "scheme": self.scheme,
            "recipient": self.recipient,
            "fingerprint": recipient_fingerprint(self.recipient),
        }


class AgeCipher:
    """Encrypt and decrypt one file at a time with the ``age`` binary."""

    def __init__(
        self,
        settings: EncryptionSettings,
        log: Logger,
        *,
        binary: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.settings = settings
        self.log = log
        self._binary = binary or os.environ.get(BINARY_ENV) or DEFAULT_BINARY
        self.timeout = timeout
        self._checked: bool | None = None

    # ---- availability ---------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    @property
    def binary(self) -> str:
        return self._binary

    def available(self) -> bool:
        if self._checked is None:
            self._checked = shutil.which(self._binary) is not None
        return self._checked

    def require(self) -> None:
        """Fail closed when encryption is enabled but unusable."""
        if not self.settings.enabled:
            raise EncryptionError("encryption is not enabled")
        if not self.settings.recipient:
            raise EncryptionError(
                "BACKUP_ENCRYPTION_RECIPIENT is not set",
                hint="set an age public key (age1...) before enabling encryption",
            )
        if not self.available():
            raise EncryptionError(
                f"the age binary ({self._binary}) is not available",
                hint="install age in the image or point CONAND_AGE_BIN at it; "
                "plaintext is never uploaded as a fallback",
            )

    def info(self) -> CipherInfo:
        return CipherInfo(scheme="age-x25519", recipient=self.settings.recipient)

    # ---- priority -------------------------------------------------------
    def _priority_prefix(self) -> list[str]:
        """Opt-in nice/ionice wrappers for the helper child (see the module
        docstring for why the runtime process itself is never reniced)."""
        if not getattr(self.settings, "low_priority", False):
            return []
        prefix: list[str] = []
        if shutil.which("nice"):
            prefix += ["nice", "-n", "19"]
        if shutil.which("ionice"):
            prefix += ["ionice", "-c", "3"]
        if not prefix:
            self.log.warn(
                "BACKUP_LOW_PRIORITY is set but nice/ionice are not installed; the helper runs at normal priority"
            )
        else:
            self.log.debug("running the age helper at low priority", wrappers=len(prefix) // 2)
        return prefix

    # ---- operations -----------------------------------------------------
    def encrypt(self, source: Path, destination: Path) -> Path:
        """Encrypt ``source`` into ``destination`` (must not already exist)."""
        self.require()
        source = source.expanduser()
        if not source.is_file():
            raise EncryptionError(f"cannot encrypt {source.name}: file not found")
        if destination.exists():
            raise EncryptionError(f"refusing to overwrite {destination.name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.part")
        _unlink_quiet(temporary)
        result = run_command(
            [
                *self._priority_prefix(),
                self._binary,
                "--encrypt",
                "--recipient",
                self.settings.recipient,
                "--output",
                str(temporary),
                str(source),
            ],
            timeout=self.timeout,
        )
        if not result.ok:
            _unlink_quiet(temporary)
            raise EncryptionError(
                "age could not encrypt the archive",
                hint=_tail(result.output) or "check the recipient key",
            )
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        self.log.info(
            "archive encrypted",
            scheme="age-x25519",
            recipient=recipient_fingerprint(self.settings.recipient),
            source_bytes=source.stat().st_size,
            encrypted_bytes=destination.stat().st_size,
        )
        return destination

    def decrypt(self, source: Path, destination: Path, *, identity: str | None = None) -> Path:
        """Decrypt ``source`` into ``destination`` using the restore identity."""
        if not self.settings.enabled:
            raise EncryptionError("encryption is not enabled")
        if not self.available():
            raise EncryptionError(
                f"the age binary ({self._binary}) is not available",
                hint="install age or point CONAND_AGE_BIN at it",
            )
        identity_file = (identity or self.settings.identity_file).strip()
        if not identity_file:
            raise EncryptionError(
                "BACKUP_ENCRYPTION_IDENTITY_FILE is not set",
                hint="restoring an encrypted backup requires the age identity that matches its recipient",
            )
        if not Path(identity_file).is_file():
            raise EncryptionError(
                "the age identity file does not exist",
                hint="mount the identity file that belongs to this backup's recipient",
            )
        source = source.expanduser()
        if not source.is_file():
            raise EncryptionError(f"cannot decrypt {source.name}: file not found")
        if not _looks_like_age(source):
            raise EncryptionError(
                f"{source.name} is not an age-encrypted file",
                hint="the download is truncated, corrupt, or was never encrypted",
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.part")
        result = run_command(
            [
                *self._priority_prefix(),
                self._binary,
                "--decrypt",
                "--identity",
                identity_file,
                "--output",
                str(temporary),
                str(source),
            ],
            timeout=self.timeout,
        )
        if not result.ok:
            _unlink_quiet(temporary)
            raise EncryptionError(
                "age could not decrypt the archive",
                hint=_tail(result.output)
                or "the identity does not match the recipient, or the ciphertext is damaged",
            )
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        return destination


def _looks_like_age(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(len(AGE_MAGIC)) == AGE_MAGIC
    except OSError:
        return False


def _tail(text: str, limit: int = 300) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1][:limit]


def _unlink_quiet(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()
