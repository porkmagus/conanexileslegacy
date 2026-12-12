"""``conand diagnostics export``: a small, redacted, review-before-sharing bundle.

The bundle is built from allowlists, not by filtering raw data. It contains:

    README.txt          what is inside and what was deliberately left out
    manifest.json       schema, version, per-file SHA-256, generation time
    version.json        runtime and interpreter versions
    settings.json       sanitized effective settings (no secrets, no paths to keys)
    status.json         a bounded subset of the runtime state
    metrics.txt         the same Prometheus text the endpoint would render
    doctor.json         the offline doctor report
    backups.json        local archive summaries (names, sizes, build, mod ids)
    remote.json         queue depth and configuration summary (no credentials)
    logs/runtime.log    only with --include-logs; redacted and size-capped

Never included: ``.env``, raw INI files, the world database, raw environment
variables, webhook URLs, passwords, access keys, age identities, player names,
player ids or chat. The export refuses to overwrite an existing file and is
written with mode 0600.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .backup import BackupManager
from .envcfg import Settings
from .errors import ConanError, DiagnosticsError
from .log import Logger
from .metrics import collect, render
from .paths import Paths
from .remotequeue import RemoteQueue

SCHEMA = 1
MAX_LOG_BYTES = 512 * 1024
MAX_LOG_LINES = 4000
MAX_BACKUPS = 50

_WEBHOOK = re.compile(r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\S+", re.IGNORECASE)
_AGE_IDENTITY = re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]+")
_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_AUTH_HEADER = re.compile(r"(?i)\b(authorization|bearer)\b\s*[:=]?\s*[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET = re.compile(
    r"(?i)\b([a-z0-9_]*(?:password|secret|token|api[_-]?key|access[_-]?key)[a-z0-9_]*)\s*[=:]\s*(\S+)"
)


def redact_text(text: str) -> str:
    """Remove the secret shapes that can appear in logs or error strings."""
    text = _WEBHOOK.sub("https://discord.com/api/webhooks/<redacted>", text)
    text = _AGE_IDENTITY.sub("AGE-SECRET-KEY-<redacted>", text)
    text = _AWS_KEY.sub("<aws-access-key>", text)
    text = _AUTH_HEADER.sub(lambda match: f"{match.group(1)} <redacted>", text)
    text = _KV_SECRET.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    return text


def _sanitize_settings(settings: Settings) -> dict[str, Any]:
    """An allowlist. Nothing here is a secret or a path to one."""
    from .encryption import recipient_fingerprint

    return {
        "runtime": {
            "version": __version__,
            "log_level": settings.log_level,
            "tz": settings.tz,
            "puid": settings.puid,
            "pgid": settings.pgid,
            "instance": settings.instance,
            "xvfb_enabled": settings.xvfb_enabled,
        },
        "server": {
            "name": redact_text(settings.server_name),
            "max_players": settings.max_players,
            "region": settings.server_region,
            "password_set": bool(settings.server_password),
            "admin_password_set": bool(settings.admin_password),
        },
        "ports": {
            "game": settings.game_port,
            "pinger": settings.pinger_port,
            "query": settings.query_port,
            "rcon_enabled": settings.rcon_enabled,
            "rcon_port": settings.rcon_port if settings.rcon_enabled else None,
        },
        "automation": {
            "auto_update": settings.auto_update,
            "update_interval": settings.update_interval,
            "shutdown_timeout": settings.shutdown_timeout,
            "startup_timeout": settings.startup_timeout,
            "disk_min_free_gb": settings.disk_min_free_gb,
            "restart_slots": len(settings.restart_schedule),
            "restart_days": list(settings.restart_days),
            "maintenance_player_policy": settings.maintenance_player_policy,
            "maintenance_warn_minutes": list(settings.maintenance_warn_minutes),
        },
        "mods": {
            "managed": settings.mods.managed,
            "source": settings.mods.source,
            "count": len(settings.mods.ids),
            "collection": settings.mods.collection_id,
            "keep_generations": settings.keep_generations,
        },
        "backups": {
            "enabled": settings.backup_enabled,
            "interval": settings.backup_interval,
            "retention": settings.backup_retention,
        },
        "remote": {
            "enabled": settings.remote.enabled,
            "configured": settings.remote.configured,
            "endpoint_host": settings.remote.endpoint_host,
            "bucket": settings.remote.bucket,
            "prefix": settings.remote.prefix,
            "region": settings.remote.region,
            "path_style": settings.remote.path_style,
            "allow_http": settings.remote.allow_http,
            "timeout": settings.remote.timeout,
            "retries": settings.remote.retries,
            "max_backlog": settings.remote.max_backlog,
            "retention": settings.remote.retention,
            "queue_reasons": list(settings.remote.queue_reasons),
        },
        "encryption": {
            "enabled": settings.encryption.enabled,
            "recipient_fingerprint": (
                recipient_fingerprint(settings.encryption.recipient) if settings.encryption.recipient else None
            ),
            "identity_configured": bool(settings.encryption.identity_file),
        },
        "metrics": {
            "enabled": settings.metrics.enabled,
            "bind": settings.metrics.bind,
            "port": settings.metrics.port,
            "interval": settings.metrics.interval,
        },
        "resources": {
            "disk_warn_percent": settings.resources.disk_warn_percent,
            "memory_warn_percent": settings.resources.memory_warn_percent,
            "throttle_warn_percent": settings.resources.throttle_warn_percent,
            "alert_cooldown": settings.resources.alert_cooldown,
        },
        "notifications": {
            "enabled": bool(settings.discord_webhook_url),
            "events": list(settings.discord_events),
        },
    }


def _status_view(paths: Paths) -> dict[str, Any]:
    from .daemon import read_state

    state = read_state(paths)
    if state is None:
        return {"state": None, "note": "no runtime state file"}
    allowed = (
        "version",
        "state",
        "message",
        "since",
        "updated_at",
        "started_at",
        "pid",
        "build",
        "available_build",
        "players",
        "max_players",
        "health_ok",
        "health_checked_at",
        "health_error",
        "generation",
        "next_update_check",
        "next_backup",
        "next_mod_check",
        "next_restart",
        "next_restart_local",
        "crashes",
        "query_port",
        "health_latency",
        "last_backup_at",
        "last_backup_ok",
        "last_backup_bytes",
        "last_backup_duration",
        "version_string",
    )
    payload = {key: getattr(state, key, None) for key in allowed}
    for key in ("message", "health_error"):
        if isinstance(payload.get(key), str):
            payload[key] = redact_text(payload[key])
    payload["maintenance"] = _bounded_plan(state.maintenance)
    payload["mods_state"] = _bounded_mods(state.mods_state)
    payload["remote"] = _bounded_remote(state.remote)
    return payload


def _bounded_plan(plan: Any) -> Any:
    if not isinstance(plan, dict):
        return None
    keys = ("schema", "plan_id", "state", "reasons", "policy", "due_at", "deadline", "result", "attempts", "player_count")
    return {key: plan.get(key) for key in keys if key in plan}


def _bounded_mods(state: Any) -> Any:
    if not isinstance(state, dict):
        return None
    plan = state.get("plan") if isinstance(state.get("plan"), dict) else None
    return {
        "schema": state.get("schema"),
        "source": state.get("source"),
        "collection_id": state.get("collection_id"),
        "result": state.get("result"),
        "generation": state.get("generation"),
        "ids": state.get("ids"),
        "error": state.get("error"),
        "plan": (
            {
                key: plan.get(key)
                for key in ("has_changes", "added", "removed", "changed", "reordered", "fingerprint_before", "fingerprint_after")
                if key in plan
            }
            if plan
            else None
        ),
    }


def _bounded_remote(state: Any) -> Any:
    if not isinstance(state, dict):
        return None
    keys = (
        "depth",
        "pending",
        "running",
        "failed",
        "uploaded",
        "oldest_pending_age",
        "last_success_at",
        "enabled",
        "bucket",
        "prefix",
        "endpoint",
        "encryption",
        "retention",
    )
    return {key: state.get(key) for key in keys if key in state}


def _backups_view(settings: Settings, paths: Paths, log: Logger) -> list[dict[str, Any]]:
    manager = BackupManager(settings, paths, log)
    entries: list[dict[str, Any]] = []
    for archive in manager.archives()[:MAX_BACKUPS]:
        try:
            info = manager.verify(archive)
        except ConanError as error:
            entries.append({"name": archive.name, "valid": False, "error": error.message})
            continue
        entries.append(
            {
                "name": archive.name,
                "valid": True,
                "backup_id": info.backup_id,
                "created_at": info.created_at,
                "reason": info.reason,
                "build": info.build,
                "mod_ids": list(info.mod_ids),
                "size": info.size,
                "sha256": info.sha256,
            }
        )
    return entries


def _remote_view(settings: Settings, paths: Paths, log: Logger) -> dict[str, Any]:
    if not settings.remote.enabled:
        return {"enabled": False}
    queue = RemoteQueue(paths.remote_queue, log, max_backlog=settings.remote.max_backlog)
    return {
        "enabled": True,
        "configured": settings.remote.configured,
        "endpoint_host": settings.remote.endpoint_host,
        "bucket": settings.remote.bucket,
        "prefix": settings.remote.prefix,
        "queue": queue.stats(),
    }


def _log_tail(settings: Settings) -> bytes | None:
    if not settings.log_file:
        return None
    try:
        path = Path(settings.log_file)
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > MAX_LOG_BYTES:
                handle.seek(size - MAX_LOG_BYTES)
            data = handle.read(MAX_LOG_BYTES)
    except OSError:
        return None
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()[-MAX_LOG_LINES:]
    return redact_text("\n".join(lines) + "\n").encode("utf-8")


def export(
    settings: Settings,
    paths: Paths,
    log: Logger,
    output: Path,
    *,
    include_logs: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Write the bundle and return its manifest. Never overwrites a file."""
    target = Path(output).expanduser()
    if not target.is_absolute():
        target = target.resolve()
    if target.exists() or target.is_symlink():
        raise DiagnosticsError(
            f"{target} already exists",
            hint="choose a new file name; an existing export is never overwritten",
        )
    if not target.parent.is_dir():
        raise DiagnosticsError(f"{target.parent} is not a directory")

    generated = time.time() if now is None else now
    from .daemon import read_state
    from .doctor import run as doctor_run

    payloads: dict[str, bytes] = {}
    live_state = read_state(paths)
    snapshot = collect(paths, state=live_state.as_dict() if live_state is not None else None)
    payloads["version.json"] = _json(
        {
            "runtime": __version__,
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "machine": os.uname().machine if hasattr(os, "uname") else "unknown",
            "generated_at": _iso(generated),
        }
    )
    payloads["settings.json"] = _json(_sanitize_settings(settings))
    payloads["status.json"] = _json(_status_view(paths))
    payloads["metrics.txt"] = render(snapshot)
    payloads["doctor.json"] = _json(doctor_run(settings, paths, log).as_dict())
    payloads["backups.json"] = _json(_backups_view(settings, paths, log))
    payloads["remote.json"] = _json(_remote_view(settings, paths, log))
    if include_logs:
        data = _log_tail(settings)
        if data is not None:
            payloads["logs/runtime.log"] = data
    payloads["README.txt"] = _readme(include_logs, have_logs="logs/runtime.log" in payloads).encode("utf-8")

    manifest = {
        "schema": SCHEMA,
        "version": __version__,
        "generated_at": _iso(generated),
        "redacted": True,
        "files": [
            {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in sorted(payloads.items())
        ],
    }
    payloads["manifest.json"] = _json(manifest)

    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        raise DiagnosticsError(f"{target} already exists") from None
    except OSError as error:
        raise DiagnosticsError(f"cannot create {target}: {error.strerror}") from None

    try:
        with (
            os.fdopen(descriptor, "wb") as handle,
            gzip.GzipFile(fileobj=handle, mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as archive,
        ):
            for name, data in sorted(payloads.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o600
                info.mtime = int(generated)
                archive.addfile(info, io.BytesIO(data))
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        import contextlib

        with contextlib.suppress(OSError):
            target.unlink()
        raise
    os.chmod(target, 0o600)
    log.info("diagnostics exported", path=str(target), bytes=target.stat().st_size)
    return manifest


def _json(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _readme(include_logs: bool, have_logs: bool) -> str:
    lines = [
        "Conan Exiles Legacy — diagnostic export",
        "",
        "What is inside:",
        "  version.json    runtime, Python and platform versions",
        "  settings.json   sanitized effective settings (no secret values)",
        "  status.json     bounded runtime state (no player names or IPs)",
        "  metrics.txt     the Prometheus text this instance would serve",
        "  doctor.json     offline doctor report",
        "  backups.json    local archive summaries",
        "  remote.json     offsite queue depth and storage summary",
        "  manifest.json   this list with sizes and SHA-256 of every file",
        "",
        "What was deliberately left out: .env, raw INI files, the world database,",
        "raw environment variables, webhook URLs, passwords, access keys, age",
        "identities, player names, player ids and chat.",
        "",
        f"Logs included: {'yes (redacted, size-capped)' if include_logs and have_logs else 'no'}",
        "",
        "Review this archive before sharing it. Redaction removes known secret",
        "shapes, but it cannot know every detail of your deployment.",
        "",
    ]
    return "\n".join(lines)
