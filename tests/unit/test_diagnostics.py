"""Diagnostics export: redaction, allowlists, bounded logs, no overwrite."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path

import pytest

from cond.diagnostics import export, redact_text
from cond.errors import DiagnosticsError

SECRETS = {
    "webhook": "https://discord.com/api/webhooks/123456789012345678/supersecrettokenvalue123456",
    "aws": "AKIAABCDEFGHIJKLMNOP",
    "age": "AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ",
    "admin": "admin-password-sentinel",
    "server": "server-password-sentinel",
    "rcon": "rcon-password-sentinel",
}


def read_bundle(path: Path) -> dict[str, bytes]:
    with tarfile.open(path, "r:gz") as archive:
        return {
            member.name: archive.extractfile(member).read()
            for member in archive.getmembers()
            if member.isfile()
        }


def test_redact_text_removes_secret_shapes():
    text = (
        f"webhook {SECRETS['webhook']} key {SECRETS['aws']} identity {SECRETS['age']} "
        "password=hunter2 Authorization: Bearer abcdefghijkl"
    )
    cleaned = redact_text(text)
    for secret in (SECRETS["webhook"], SECRETS["aws"], SECRETS["age"], "hunter2", "abcdefghijkl"):
        assert secret not in cleaned
    assert "webhook" in cleaned


def test_export_contains_only_allowlisted_files(paths, make_settings, log):
    settings = make_settings(
        admin_password=SECRETS["admin"],
        server_password=SECRETS["server"],
        discord_webhook_url=SECRETS["webhook"],
    )
    (paths.root / ".env").write_text("ADMIN_PASSWORD=" + SECRETS["admin"], encoding="utf-8")
    (paths.saved_dir).mkdir(parents=True)
    (paths.saved_dir / "game.db").write_bytes(b"world")
    output = paths.root.parent / "diag.tar.gz"
    manifest = export(settings, paths, log, output)

    files = read_bundle(output)
    assert set(files) == {
        "README.txt",
        "manifest.json",
        "version.json",
        "settings.json",
        "status.json",
        "metrics.txt",
        "doctor.json",
        "backups.json",
        "remote.json",
    }
    assert ".env" not in files
    assert manifest["redacted"] is True
    for entry in manifest["files"]:
        assert hashlib.sha256(files[entry["name"]]).hexdigest() == entry["sha256"]


def test_secrets_never_appear_in_the_bundle(paths, make_settings, log):
    settings = make_settings(
        admin_password=SECRETS["admin"],
        server_password=SECRETS["server"],
        rcon_password=SECRETS["rcon"],
        discord_webhook_url=SECRETS["webhook"],
    )
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(
        json.dumps(
            {
                "state": "degraded",
                "message": f"webhook {SECRETS['webhook']} failed with password={SECRETS['admin']}",
                "health_error": f"token {SECRETS['aws']}",
                "updated_at": 1,
            }
        ),
        encoding="utf-8",
    )
    output = paths.root.parent / "diag.tar.gz"
    export(settings, paths, log, output)
    blob = b"\n".join(read_bundle(output).values()).decode("utf-8", errors="replace")
    for name, secret in SECRETS.items():
        assert secret not in blob, f"{name} leaked into the diagnostics bundle"


def test_logs_are_opt_in_and_redacted(paths, make_settings, log, tmp_path):
    log_file = tmp_path / "conand.log"
    log_file.write_text(
        "\n".join(
            [
                f"webhook {SECRETS['webhook']}",
                f"identity {SECRETS['age']}",
                f"password={SECRETS['admin']}",
                "player Alice joined from 10.0.0.5",  # not a secret; logs are opt-in only
                "state: ready",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    settings = make_settings(log_file=str(log_file), admin_password=SECRETS["admin"])
    without = paths.root.parent / "without.tar.gz"
    export(settings, paths, log, without)
    assert not any(name.startswith("logs/") for name in read_bundle(without))

    with_logs = paths.root.parent / "with.tar.gz"
    manifest = export(settings, paths, log, with_logs, include_logs=True)
    files = read_bundle(with_logs)
    assert "logs/runtime.log" in files
    text = files["logs/runtime.log"].decode()
    assert SECRETS["webhook"] not in text
    assert SECRETS["age"] not in text
    assert SECRETS["admin"] not in text
    assert "state: ready" in text
    assert any(entry["name"] == "logs/runtime.log" for entry in manifest["files"])


def test_logs_are_size_capped(paths, make_settings, log, tmp_path):
    log_file = tmp_path / "big.log"
    log_file.write_text(("x" * 200 + "\n") * 5000, encoding="utf-8")
    settings = make_settings(log_file=str(log_file))
    output = paths.root.parent / "diag.tar.gz"
    export(settings, paths, log, output, include_logs=True)
    data = read_bundle(output)["logs/runtime.log"]
    assert len(data) <= 512 * 1024


def test_export_never_overwrites(paths, make_settings, log):
    output = paths.root.parent / "diag.tar.gz"
    export(make_settings(), paths, log, output)
    with pytest.raises(DiagnosticsError, match="already exists"):
        export(make_settings(), paths, log, output)


def test_export_refuses_symlink_targets(paths, make_settings, log, tmp_path):
    target = tmp_path / "real.bin"
    target.write_bytes(b"keep")
    link = paths.root.parent / "link.tar.gz"
    link.symlink_to(target)
    with pytest.raises(DiagnosticsError):
        export(make_settings(), paths, log, link)
    assert target.read_bytes() == b"keep"


def test_export_rejects_a_missing_parent(paths, make_settings, log, tmp_path):
    with pytest.raises(DiagnosticsError):
        export(make_settings(), paths, log, tmp_path / "absent" / "diag.tar.gz")


def test_export_writes_private_file(paths, make_settings, log):
    output = paths.root.parent / "diag.tar.gz"
    export(make_settings(), paths, log, output)
    assert output.stat().st_mode & 0o077 == 0


def test_export_is_read_only_for_the_volumes(paths, make_settings, log):
    def snapshot() -> dict[str, tuple[int, int]]:
        return {
            str(path): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in sorted(paths.root.rglob("*"))
            if path.is_file()
        }

    before = snapshot()
    export(make_settings(), paths, log, paths.root.parent / "diag.tar.gz")
    assert snapshot() == before
