"""age integration: round trip, wrong keys, tampering and fail-closed paths."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cond.encryption import AgeCipher, recipient_fingerprint
from cond.envcfg import EncryptionSettings
from cond.errors import EncryptionError

AGE = "age"
KEYGEN = "age-keygen"

pytestmark = pytest.mark.skipif(
    shutil.which(AGE) is None or shutil.which(KEYGEN) is None,
    reason="age and age-keygen are required for the encryption round trip",
)


def make_key(tmp_path: Path, name: str = "key.txt") -> tuple[Path, str]:
    key = tmp_path / name
    subprocess.run([KEYGEN, "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run([KEYGEN, "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    return key, recipient


def cipher(recipient: str, identity: Path | None = None) -> AgeCipher:
    settings = EncryptionSettings(
        enabled=True,
        recipient=recipient,
        identity_file=str(identity) if identity else "",
    )
    return AgeCipher(settings, _log())


def test_round_trip_and_permissions(tmp_path):
    key, recipient = make_key(tmp_path)
    source = tmp_path / "archive.tar.gz"
    source.write_bytes(b"world-data" * 1000)
    encrypted = tmp_path / "archive.tar.gz.age"

    cipher(recipient).encrypt(source, encrypted)
    assert encrypted.read_bytes().startswith(b"age-encryption.org/v1")
    assert encrypted.stat().st_mode & 0o077 == 0

    restored = tmp_path / "restored.tar.gz"
    cipher(recipient, key).decrypt(encrypted, restored)
    assert restored.read_bytes() == source.read_bytes()


def test_wrong_identity_is_refused(tmp_path):
    _, recipient = make_key(tmp_path, "one.txt")
    other, _ = make_key(tmp_path, "two.txt")
    source = tmp_path / "archive.tar.gz"
    source.write_bytes(b"secret world")
    encrypted = tmp_path / "archive.tar.gz.age"
    cipher(recipient).encrypt(source, encrypted)

    with pytest.raises(EncryptionError, match="could not decrypt"):
        cipher(recipient, other).decrypt(encrypted, tmp_path / "out.tar.gz")


def test_tampering_is_detected(tmp_path):
    key, recipient = make_key(tmp_path)
    source = tmp_path / "archive.tar.gz"
    source.write_bytes(b"world-data" * 1000)
    encrypted = tmp_path / "archive.tar.gz.age"
    cipher(recipient).encrypt(source, encrypted)

    payload = bytearray(encrypted.read_bytes())
    payload[-40] ^= 0xFF
    encrypted.write_bytes(bytes(payload))
    with pytest.raises(EncryptionError):
        cipher(recipient, key).decrypt(encrypted, tmp_path / "out.tar.gz")


def test_truncated_ciphertext_is_named_precisely(tmp_path):
    key, recipient = make_key(tmp_path)
    encrypted = tmp_path / "archive.tar.gz.age"
    encrypted.write_bytes(b"age-encryption.org/v1\n")
    with pytest.raises(EncryptionError, match="could not decrypt"):
        cipher(recipient, key).decrypt(encrypted, tmp_path / "out.tar.gz")

    encrypted.write_bytes(b"not-an-age-file")
    with pytest.raises(EncryptionError, match="not an age-encrypted file"):
        cipher(recipient, key).decrypt(encrypted, tmp_path / "out.tar.gz")


def test_missing_identity_is_refused(tmp_path):
    _, recipient = make_key(tmp_path)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")
    encrypted = tmp_path / "a.bin.age"
    cipher(recipient).encrypt(source, encrypted)
    with pytest.raises(EncryptionError, match="IDENTITY_FILE"):
        cipher(recipient).decrypt(encrypted, tmp_path / "out.bin")


def test_missing_binary_fails_closed(tmp_path):
    _, recipient = make_key(tmp_path)
    broken = cipher(recipient)
    broken._binary = "/nonexistent/age"
    broken._checked = None
    assert broken.available() is False
    with pytest.raises(EncryptionError, match="age binary"):
        broken.require()
    with pytest.raises(EncryptionError):
        broken.encrypt(tmp_path / "a.bin", tmp_path / "a.age")


def test_disabled_encryption_is_explicit(tmp_path):
    broken = AgeCipher(EncryptionSettings(enabled=False), _log())
    with pytest.raises(EncryptionError, match="not enabled"):
        broken.encrypt(tmp_path / "a", tmp_path / "b")


def test_recipient_fingerprint_is_stable_and_non_secret():
    key = "age1" + "q" * 58
    assert recipient_fingerprint(key) == recipient_fingerprint(key)
    assert len(recipient_fingerprint(key)) == 16
    assert key not in recipient_fingerprint(key)


def test_existing_destination_is_not_overwritten(tmp_path):
    _, recipient = make_key(tmp_path)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")
    destination = tmp_path / "a.age"
    destination.write_bytes(b"keep me")
    with pytest.raises(EncryptionError, match="refusing to overwrite"):
        cipher(recipient).encrypt(source, destination)
    assert destination.read_bytes() == b"keep me"

# --------------------------------------------------------------------------
# Agent D: opt-in low-priority helper processes (BACKUP_LOW_PRIORITY)
# --------------------------------------------------------------------------
def low_priority_cipher(recipient: str, identity: Path, enabled: bool) -> AgeCipher:
    settings = EncryptionSettings(enabled=True, recipient=recipient, identity_file=str(identity))
    object.__setattr__(settings, "low_priority", enabled)
    return AgeCipher(settings, _log())

def fake_age(monkeypatch, tmp_path):
    """Replace run_command with a recorder that writes the requested output."""
    from cond.fsutil import CommandResult

    captured: dict[str, list[str]] = {}

    def run(argv, **_kwargs):
        captured["argv"] = list(argv)
        output = Path(argv[list(argv).index("--output") + 1])
        output.write_bytes(b"age-encryption.org/v1\n")
        return CommandResult(argv=list(argv), returncode=0, output="")

    monkeypatch.setattr("cond.encryption.run_command", run)
    return captured

def test_low_priority_knob_wraps_the_age_child_with_nice(tmp_path, monkeypatch):
    key, recipient = make_key(tmp_path)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")
    monkeypatch.setattr("cond.encryption.shutil.which", lambda name: f"/usr/bin/{name}")
    captured = fake_age(monkeypatch, tmp_path)
    low_priority_cipher(recipient, key, True).encrypt(source, tmp_path / "a.age")
    argv = captured["argv"]
    assert argv[:6] == ["nice", "-n", "19", "ionice", "-c", "3"]
    assert "--encrypt" in argv and str(source) == argv[-1]
    assert argv[6] == "age"

def test_priority_wrapping_is_off_by_default(tmp_path, monkeypatch):
    key, recipient = make_key(tmp_path)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")
    monkeypatch.setattr("cond.encryption.shutil.which", lambda name: f"/usr/bin/{name}")
    captured = fake_age(monkeypatch, tmp_path)
    low_priority_cipher(recipient, key, False).encrypt(source, tmp_path / "a.age")
    assert captured["argv"][0] == "age"

def test_missing_priority_tools_never_block_the_encryption(tmp_path, monkeypatch):
    key, recipient = make_key(tmp_path)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")

    def which(name):
        return "/usr/bin/age" if name == "age" else None

    monkeypatch.setattr("cond.encryption.shutil.which", which)
    captured = fake_age(monkeypatch, tmp_path)
    low_priority_cipher(recipient, key, True).encrypt(source, tmp_path / "a.age")
    assert captured["argv"][0] == "age"

def test_the_knob_is_read_from_the_environment():
    from cond.envcfg import load_settings

    base = {"ADMIN_PASSWORD": "admin-secret-1"}
    plain = load_settings(base)
    assert plain.backup_low_priority is False
    assert getattr(plain.encryption, "low_priority", False) is False

    opted = load_settings({**base, "BACKUP_LOW_PRIORITY": "true"})
    assert opted.backup_low_priority is True
    assert getattr(opted.encryption, "low_priority", False) is True


def _log():
    import io

    from cond.log import Logger

    return Logger("debug", stream=io.StringIO())
