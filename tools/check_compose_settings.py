#!/usr/bin/env python3
"""Check that the canonical Compose file really is the whole contract.

The deployment promise is "one paste-ready file, no mandatory .env". That is
only true while the file lists every public setting. This gate makes the promise
mechanical instead of aspirational:

1. every variable the runtime reads (``src/cond/envcfg.py``) appears in
   ``docker-compose.yml`` — active or commented;
2. presence-sensitive variables (a mod list, a collection, a lockfile, gameplay
   and INI overrides, secrets with ``_FILE`` alternatives, RCON, metrics) are
   **commented**, so an absent variable never becomes an explicit empty one;
3. ``ADMIN_PASSWORD`` is a required interpolation, so a stack cannot boot with a
   default password;
4. the file has no ``env_file`` entry, so no ``.env`` is mandatory;
5. RCON and metrics ports are not published.

Run from anywhere: ``python3 tools/check_compose_settings.py``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
ENVCFG = ROOT / "src" / "cond" / "envcfg.py"
ENTRYPOINT = ROOT / "src" / "entrypoint.sh"

# Variables the runtime reads that are NOT part of the public contract: test
# hooks, path overrides used by the suite, and values only the entrypoint sets.
INTERNAL = {
    "CONAND_ROOT",
    "CONAND_WINE",
    "CONAND_BACKUPS",
    "CONAND_RUN",
    "CONAND_STEAMCMD_BIN",
    "CONAND_XVFB_BIN",
    "CONAND_WINE_BIN",
    "CONAND_JOBS",
}

# Settings whose *presence* is meaningful. Writing them as `${NAME:-}` would
# turn "not configured" into "configured empty", which is a different (and
# destructive, for MOD_IDS) request. They must stay commented out.
PRESENCE_SENSITIVE = {
    "SERVER_REGION",
    "SERVER_PROFILE",
    "PVP_ENABLED",
    "DROP_ON_DEATH",
    "XP_MULTIPLIER",
    "HARVEST_MULTIPLIER",
    "CRAFTING_MULTIPLIER",
    "CRAFTING_COST_MULTIPLIER",
    "MOD_IDS",
    "MOD_COLLECTION_ID",
    "MOD_LOCK_FILE",
    "MOD_CHECK_INTERVAL",
    "RESTART_SCHEDULE",
    "RESTART_DAYS",
    "MAINTENANCE_WARN_MINUTES",
    "MAINTENANCE_MAX_DEFER_SECONDS",
    "LOG_FILE",
    "RCON_PASSWORD",
    "RCON_PASSWORD_FILE",
    "DISCORD_WEBHOOK_URL",
    "DISCORD_WEBHOOK_URL_FILE",
    "DISCORD_EVENTS",
    "METRICS_BIND",
    "METRICS_PORT",
    "METRICS_SAMPLE_INTERVAL",
    "RESOURCE_DISK_WARN_PERCENT",
    "RESOURCE_MEMORY_WARN_PERCENT",
    "RESOURCE_THROTTLE_WARN_PERCENT",
    "RESOURCE_ALERT_COOLDOWN",
    "BACKUP_REMOTE_ENDPOINT",
    "BACKUP_REMOTE_BUCKET",
    "BACKUP_REMOTE_PREFIX",
    "BACKUP_REMOTE_REGION",
    "BACKUP_REMOTE_PATH_STYLE",
    "BACKUP_REMOTE_ALLOW_HTTP",
    "BACKUP_REMOTE_CA_BUNDLE",
    "BACKUP_REMOTE_TIMEOUT",
    "BACKUP_REMOTE_RETRIES",
    "BACKUP_REMOTE_MAX_BACKLOG",
    "BACKUP_REMOTE_RETENTION",
    "BACKUP_REMOTE_MIN_FREE_GB",
    "BACKUP_REMOTE_QUEUE_REASONS",
    "BACKUP_REMOTE_ACCESS_KEY_FILE",
    "BACKUP_REMOTE_SECRET_KEY_FILE",
    "BACKUP_REMOTE_SESSION_TOKEN_FILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "BACKUP_ENCRYPTION_ENABLED",
    "BACKUP_ENCRYPTION_RECIPIENT",
    "BACKUP_ENCRYPTION_RECIPIENT_FILE",
    "BACKUP_ENCRYPTION_IDENTITY_FILE",
}

_READER = re.compile(r'reader\.\w+\("([A-Z][A-Z0-9_]*)"')
_ENV_GET = re.compile(r'env\.get\("([A-Z][A-Z0-9_]*)"')
_ACTIVE = re.compile(r"^\s{6}([A-Z][A-Z0-9_]*):\s*(\S.*)?$")
_COMMENTED = re.compile(r"^\s*#\s*([A-Z][A-Z0-9_]*):")
_ENTRYPOINT_VAR = re.compile(r"\$\{?([A-Z][A-Z0-9_]*)(?::?-|:?\?|\})")


def runtime_variables() -> set[str]:
    text = ENVCFG.read_text(encoding="utf-8")
    names = set(_READER.findall(text)) | set(_ENV_GET.findall(text))
    if ENTRYPOINT.is_file():
        names |= set(_ENTRYPOINT_VAR.findall(ENTRYPOINT.read_text(encoding="utf-8")))
    return {name for name in names if name not in INTERNAL}


def document() -> tuple[set[str], set[str], list[str]]:
    text = COMPOSE.read_text(encoding="utf-8")
    active: set[str] = set()
    commented: set[str] = set()
    for line in text.splitlines():
        match = _ACTIVE.match(line)
        if match:
            active.add(match.group(1))
            continue
        match = _COMMENTED.match(line)
        if match:
            commented.add(match.group(1))
    return active, commented, text.splitlines()


def check(errors: list[str]) -> None:
    active, commented, lines = document()
    documented = active | commented

    missing = sorted(runtime_variables() - documented)
    if missing:
        errors.append(
            "docker-compose.yml does not document: "
            + ", ".join(missing)
            + " (add each as an active default or a commented example)"
        )

    leaked = sorted(PRESENCE_SENSITIVE & active)
    if leaked:
        errors.append(
            "presence-sensitive settings are active in docker-compose.yml: "
            + ", ".join(leaked)
            + " — comment them out so an absent variable stays absent"
        )

    if not re.search(
        r'^\s{6}ADMIN_PASSWORD:\s*"\$\{ADMIN_PASSWORD:\?', "\n".join(lines), re.MULTILINE
    ):
        errors.append(
            "ADMIN_PASSWORD must be a required interpolation "
            '("${ADMIN_PASSWORD:?…}") so a stack cannot boot with a default password'
        )

    if any(re.match(r"^\s{4}env_file:", line) for line in lines):
        errors.append("docker-compose.yml must not require env_file; the file has to stand alone")

    # ...but the documented legacy path must still be there, commented, so an
    # existing `.env` deployment has a supported migration.
    if not any(re.match(r"^\s{4}#\s*env_file:", line) for line in lines) or not any(
        re.match(r"^\s{4}#\s*-\s*\.env\s*$", line) for line in lines
    ):
        errors.append(
            "the commented legacy `env_file:` + `- .env` block is missing; "
            "existing .env deployments would have no supported migration path"
        )

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        # Only the ports section publishes anything; an environment entry such
        # as RCON_PORT: "${RCON_PORT:-25575}" is a variable, not a mapping.
        if stripped.startswith("- ") and (
            '"${RCON_PORT' in stripped or '"${METRICS_PORT' in stripped
        ):
            errors.append(f"a private port is published by default: {stripped}")

    for name, hint in (
        ("MOD_IDS", "an empty MOD_IDS removes managed mods"),
        ("CRASH_BRAKE_ENABLED", "the crash brake must be visible without a .env"),
    ):
        if name not in documented:
            errors.append(f"{name} is missing from docker-compose.yml ({hint})")

    # Every active setting must carry a value; a bare "KEY:" is a YAML null.
    for index, line in enumerate(lines, start=1):
        match = _ACTIVE.match(line)
        if match and not (match.group(2) or "").strip():
            errors.append(f"docker-compose.yml:{index}: {match.group(1)} has no value")


def main() -> int:
    errors: list[str] = []
    check(errors)
    if errors:
        for error in errors:
            print(f"FAIL {error}")
        return 1
    print("compose settings check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
