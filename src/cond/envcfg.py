"""Environment contract: validation and typed settings.

Design rules
------------
* Presence is meaningful. ``MOD_IDS`` unset means "leave the modlist alone";
  ``MOD_IDS=""`` means "manage an empty modlist". The reader therefore checks
  membership, never truthiness.
* Passwords are taken verbatim (no stripping); everything else is trimmed.
* A bad value is an error, never a silent fallback. All errors are collected
  and reported together so one container start shows every problem.
* No value is ever interpreted as shell code. Nothing here builds commands.
* Secrets are never echoed: a malformed webhook URL produces a message about
  the shape of the URL, not the URL itself.
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time as clock_time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError
from .events import DEFAULT_CATEGORIES, parse_event_categories, validate_webhook_url
from .maintenance import POLICIES
from .profiles import PROFILES
from .schedule import parse_days, parse_schedule

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WORKSHOP_ID_RE = re.compile(r"^[0-9]{1,20}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
# bech32 data characters only: no '1', 'b', 'i' or 'o'.
_AGE_RECIPIENT_RE = re.compile(r"^age1[02-9ac-hj-np-z]{20,200}$")
_BACKUP_REASONS = ("scheduled", "manual", "pre-update", "pre-restore", "shutdown")


@dataclass(frozen=True)
class ModSelection:
    """Parsed mod selection.

    ``managed`` False means the variable was unset: keep whatever modlist the
    operator already has. ``managed`` True with no ids means manage an empty
    modlist (an explicit removal request). ``source`` records whether the ids
    came from ``MOD_IDS`` or must be resolved from a Workshop collection, so a
    collection-backed set is never mistaken for an explicit list.
    """

    managed: bool
    ids: tuple[int, ...] = ()
    source: str = "manual"
    collection_id: int | None = None

    @property
    def empty(self) -> bool:
        return self.managed and not self.ids


@dataclass(frozen=True)
class ModLockSettings:
    """Optional pinned lockfile. Disabled unless ``MOD_LOCK_FILE`` is set."""

    path: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.path)


@dataclass(frozen=True)
class RemoteSettings:
    """Optional S3-compatible offsite storage. Disabled unless enabled."""

    enabled: bool = False
    endpoint: str = ""
    bucket: str = ""
    prefix: str = ""
    region: str = "us-east-1"
    path_style: bool = True
    allow_http: bool = False
    ca_bundle: str = ""
    timeout: int = 30
    retries: int = 4
    max_backlog: int = 20
    retention: int | None = None
    min_free_gb: float = 2.0
    queue_reasons: tuple[str, ...] = ("scheduled", "manual", "pre-update")
    access_key_file: str = ""
    secret_key_file: str = ""
    session_token_file: str = ""

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.endpoint and self.bucket and self.prefix)

    @property
    def endpoint_host(self) -> str:
        """Host (with port) for human output. Never includes credentials."""
        return urlsplit(self.endpoint).netloc if self.endpoint else ""

    def queues(self, reason: str) -> bool:
        return self.enabled and reason in self.queue_reasons


@dataclass(frozen=True)
class EncryptionSettings:
    """Optional client-side encryption of the archive before upload."""

    enabled: bool = False
    recipient: str = ""
    identity_file: str = ""

    def queues_encrypted(self) -> bool:
        return self.enabled and bool(self.recipient)


@dataclass(frozen=True)
class MetricsSettings:
    enabled: bool = False
    bind: str = "127.0.0.1"
    port: int = 9109
    interval: int = 15


@dataclass(frozen=True)
class ResourceSettings:
    """Warning thresholds. Unset means the corresponding warning is off."""

    disk_warn_percent: float | None = None
    memory_warn_percent: float | None = None
    throttle_warn_percent: float | None = None
    alert_cooldown: int = 3600

    @property
    def any_warning(self) -> bool:
        return any(
            value is not None
            for value in (self.disk_warn_percent, self.memory_warn_percent, self.throttle_warn_percent)
        )


@dataclass
class Settings:
    # server identity
    server_name: str = "Conan Exiles Legacy"
    server_password: str = ""
    admin_password: str = ""
    max_players: int = 20
    server_region: int | None = None
    # networking
    game_port: int = 7777
    pinger_port: int = 7778
    query_port: int = 27015
    # gameplay
    pvp_enabled: bool | None = None
    drop_on_death: bool | None = None
    xp_multiplier: float | None = None
    harvest_multiplier: float | None = None
    crafting_multiplier: float | None = None
    # mods
    mods: ModSelection = field(default_factory=lambda: ModSelection(managed=False))
    mods_update_check: bool = False
    mods_check_interval: int | None = None
    mod_allow_empty: bool = False
    mod_skip_unavailable: bool = False
    keep_generations: int = 2
    mod_lock: ModLockSettings = field(default_factory=ModLockSettings)
    # automation
    auto_update: bool = True
    update_interval: int = 1800
    profile: str | None = None
    backup_enabled: bool = True
    backup_interval: int = 21600
    backup_retention: int = 7
    backup_compression_level: int = 9
    restart_schedule: tuple[clock_time, ...] = ()
    restart_days: tuple[int, ...] = ()
    maintenance_warn_minutes: tuple[int, ...] = (15, 5, 1)
    maintenance_player_policy: str = "immediate"
    maintenance_max_defer_seconds: int = 3600
    maintenance_force_after_defer: bool = False
    # notifications
    discord_webhook_url: str = ""
    discord_events: tuple[str, ...] = tuple(sorted(DEFAULT_CATEGORIES))
    # identity and environment
    puid: int = 1000
    pgid: int = 1000
    tz: str = "UTC"
    # rcon (optional, private)
    rcon_enabled: bool = False
    rcon_password: str = ""
    rcon_port: int = 25575
    # timeouts
    shutdown_timeout: int = 120
    stop_escalation_timeout: int = 20
    startup_timeout: int = 600
    health_interval: int = 15
    update_timeout: int = 3600
    steam_timeout: int = 180
    steam_retries: int = 2
    disk_min_free_gb: float = 10.0
    # crash recovery: one authoritative policy, read by the daemon and the CLI
    crash_brake_enabled: bool = True
    crash_brake_max_crashes: int = 5
    crash_brake_window_seconds: int = 1800
    # runtime
    log_level: str = "info"
    log_file: str = ""
    instance: str | None = None
    xvfb_enabled: bool = True
    # optional subsystems (all dormant unless enabled)
    remote: RemoteSettings = field(default_factory=RemoteSettings)
    encryption: EncryptionSettings = field(default_factory=EncryptionSettings)
    metrics: MetricsSettings = field(default_factory=MetricsSettings)
    resources: ResourceSettings = field(default_factory=ResourceSettings)
    # diagnostics
    present: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()

    def is_set(self, name: str) -> bool:
        """True when the operator supplied the variable at all (even empty)."""
        return name in self.present


class _Reader:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.env = env
        self.errors: list[str] = []
        self.warnings: list[str] = []

    # ---- primitives ----------------------------------------------------
    def present(self, name: str) -> bool:
        return name in self.env

    def raw(self, name: str) -> str | None:
        return self.env.get(name)

    def text(self, name: str, default: str) -> str:
        value = self.env.get(name)
        if value is None:
            return default
        return value.strip()

    def password(self, name: str, default: str = "") -> str:
        return self.env.get(name, default)

    def integer(self, name: str, default: int, low: int, high: int) -> int:
        value = self.env.get(name)
        if value is None:
            return default
        try:
            number = int(value.strip(), 10)
        except ValueError:
            self.errors.append(f"{name} must be an integer, got {value!r}")
            return default
        if not low <= number <= high:
            self.errors.append(f"{name} must be between {low} and {high}, got {number}")
            return default
        return number

    def optional_integer(self, name: str, low: int, high: int) -> int | None:
        value = self.env.get(name)
        if value is None or value.strip() == "":
            return None
        try:
            number = int(value.strip(), 10)
        except ValueError:
            self.errors.append(f"{name} must be an integer, got {value!r}")
            return None
        if not low <= number <= high:
            self.errors.append(f"{name} must be between {low} and {high}, got {number}")
            return None
        return number

    def number(self, name: str, low: float, high: float) -> float | None:
        value = self.env.get(name)
        if value is None or value.strip() == "":
            return None
        try:
            number = float(value.strip())
        except ValueError:
            self.errors.append(f"{name} must be a number, got {value!r}")
            return None
        if math.isnan(number) or math.isinf(number):
            self.errors.append(f"{name} must be a finite number, got {value!r}")
            return None
        if not low <= number <= high:
            self.errors.append(f"{name} must be between {low:g} and {high:g}, got {number:g}")
            return None
        return number

    def flag(self, name: str, default: bool) -> bool:
        value = self.env.get(name)
        if value is None or value.strip() == "":
            return default
        lowered = value.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        self.errors.append(f"{name} must be a boolean (true/false), got {value!r}")
        return default

    def optional_flag(self, name: str) -> bool | None:
        if name not in self.env:
            return None
        value = self.env[name].strip().lower()
        if value == "":
            return None
        if value in _TRUE:
            return True
        if value in _FALSE:
            return False
        self.errors.append(f"{name} must be a boolean (true/false), got {self.env[name]!r}")
        return None


def parse_mod_ids(value: str | None) -> ModSelection:
    """Parse ``MOD_IDS``; ``None`` means the variable was not supplied."""
    if value is None:
        return ModSelection(managed=False)
    text = value.strip()
    if not text:
        return ModSelection(managed=True)
    ids: list[int] = []
    seen: set[int] = set()
    for chunk in text.split(","):
        item = chunk.strip()
        if not item:
            raise ConfigError(
                "MOD_IDS contains an empty entry",
                hint="use a comma-separated list such as 111111,222222",
            )
        if not _WORKSHOP_ID_RE.match(item):
            raise ConfigError(
                f"MOD_IDS entry {item!r} is not a numeric Workshop id",
                hint="Workshop ids are positive decimal numbers",
            )
        number = int(item)
        if number <= 0:
            raise ConfigError(f"MOD_IDS entry {item!r} must be greater than zero")
        if number in seen:
            raise ConfigError(
                f"MOD_IDS lists Workshop id {number} more than once",
                hint="remove the duplicate; the order of first appearance is the load order",
            )
        seen.add(number)
        ids.append(number)
    return ModSelection(managed=True, ids=tuple(ids))


def _lock_ids(path: Path) -> tuple[int, ...]:
    """Read only the ordered ids from a lockfile.

    ``envcfg`` cannot import :mod:`cond.modlock` (which imports :mod:`cond.mods`,
    which imports this module), so the two fields needed to build the selection
    are validated here and the full lock is validated when the manager stages.
    """
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("lockfile must be a JSON object")
    if int(data.get("schema", 0)) != 1:
        raise ValueError(f"unsupported lockfile schema {data.get('schema')!r}")
    ids = data.get("ids")
    if not isinstance(ids, list) or not all(isinstance(item, int) and item > 0 for item in ids):
        raise ValueError("lockfile ids must be a list of positive integers")
    return tuple(int(item) for item in ids)


def parse_collection_id(value: str) -> int:
    """Parse one public Workshop collection id."""
    text = value.strip()
    if not _WORKSHOP_ID_RE.match(text) or int(text) <= 0:
        raise ConfigError(
            f"MOD_COLLECTION_ID {value!r} is not a numeric Workshop id",
            hint="copy the id from the collection URL: .../sharedfiles/filedetails/?id=<id>",
        )
    return int(text)


def parse_warn_minutes(value: str) -> tuple[int, ...]:
    """Parse descending countdown thresholds. An empty value disables them."""
    text = value.strip()
    if not text:
        return ()
    minutes: list[int] = []
    for chunk in text.split(","):
        item = chunk.strip()
        if not item:
            raise ValueError("the list contains an empty entry")
        try:
            number = int(item, 10)
        except ValueError:
            raise ValueError(f"{item!r} is not a whole number of minutes") from None
        if not 1 <= number <= 1440:
            raise ValueError(f"{number} is out of range (1-1440)")
        if number in minutes:
            raise ValueError(f"{number} is listed twice")
        minutes.append(number)
    if minutes != sorted(minutes, reverse=True):
        raise ValueError("the thresholds must be in descending order, e.g. 15,5,1")
    return tuple(minutes)


def _webhook_url(reader: _Reader) -> str:
    inline = reader.password("DISCORD_WEBHOOK_URL", "").strip()
    path = reader.text("DISCORD_WEBHOOK_URL_FILE", "")
    if inline and path:
        reader.errors.append(
            "DISCORD_WEBHOOK_URL and DISCORD_WEBHOOK_URL_FILE are mutually exclusive"
        )
        return ""
    url = inline
    if path and not inline:
        try:
            from pathlib import Path

            url = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            reader.errors.append(
                "DISCORD_WEBHOOK_URL_FILE cannot be read",
            )
            return ""
        if not url:
            reader.errors.append("DISCORD_WEBHOOK_URL_FILE is empty")
            return ""
    if not url:
        return ""
    try:
        return validate_webhook_url(url)
    except ValueError as error:
        # The message describes the URL's shape; the URL itself is a secret.
        reader.errors.append(f"DISCORD_WEBHOOK_URL is invalid: {error}")
        return ""


def _remote_endpoint(reader: _Reader, *, allow_http: bool) -> str:
    value = reader.text("BACKUP_REMOTE_ENDPOINT", "")
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"}:
        reader.errors.append("BACKUP_REMOTE_ENDPOINT must start with https:// (or http:// with BACKUP_REMOTE_ALLOW_HTTP)")
        return ""
    if parsed.scheme == "http" and not allow_http:
        reader.errors.append(
            "BACKUP_REMOTE_ENDPOINT uses http:// but BACKUP_REMOTE_ALLOW_HTTP is false"
        )
        return ""
    if not parsed.hostname:
        reader.errors.append("BACKUP_REMOTE_ENDPOINT has no host")
        return ""
    if parsed.username or parsed.password:
        reader.errors.append(
            "BACKUP_REMOTE_ENDPOINT must not embed credentials; use the credential environment or _FILE inputs"
        )
        return ""
    if parsed.query or parsed.fragment:
        reader.errors.append("BACKUP_REMOTE_ENDPOINT must not contain a query or a fragment")
        return ""
    if parsed.path not in ("", "/"):
        reader.errors.append("BACKUP_REMOTE_ENDPOINT must be an origin (scheme, host, optional port) with no path")
        return ""
    try:
        _port = parsed.port  # property access validates the port
    except ValueError:
        reader.errors.append("BACKUP_REMOTE_ENDPOINT has an invalid port")
        return ""
    return value.rstrip("/")


def _remote_settings(reader: _Reader) -> RemoteSettings:
    enabled = reader.flag("BACKUP_REMOTE_ENABLED", False)
    allow_http = reader.flag("BACKUP_REMOTE_ALLOW_HTTP", False)
    endpoint = _remote_endpoint(reader, allow_http=allow_http)
    bucket = reader.text("BACKUP_REMOTE_BUCKET", "")
    prefix = reader.text("BACKUP_REMOTE_PREFIX", "").strip("/")
    region = reader.text("BACKUP_REMOTE_REGION", "us-east-1")

    if enabled and not endpoint:
        reader.errors.append("BACKUP_REMOTE_ENDPOINT is required when BACKUP_REMOTE_ENABLED is true")
    if enabled and not bucket:
        reader.errors.append("BACKUP_REMOTE_BUCKET is required when BACKUP_REMOTE_ENABLED is true")
    if bucket:
        if not _BUCKET_RE.match(bucket) or ".." in bucket:
            reader.errors.append(
                "BACKUP_REMOTE_BUCKET must be a valid S3 bucket name (lowercase letters, digits, dots and dashes, 3-63 characters)"
            )
        try:
            ipaddress.ip_address(bucket)
        except ValueError:
            pass
        else:
            reader.errors.append("BACKUP_REMOTE_BUCKET must not be an IP address")
    if enabled and not prefix:
        reader.errors.append(
            "BACKUP_REMOTE_PREFIX is required when BACKUP_REMOTE_ENABLED is true; use a prefix unique to this server"
        )
    if prefix and ("//" in prefix or ".." in prefix or not _PREFIX_RE.match(prefix)):
        reader.errors.append(
            "BACKUP_REMOTE_PREFIX may only contain letters, digits, dot, dash, underscore and single slashes"
        )
    if not _REGION_RE.match(region):
        reader.errors.append(f"BACKUP_REMOTE_REGION {region!r} is not a valid region name")
        region = "us-east-1"

    retention_value = reader.optional_integer("BACKUP_REMOTE_RETENTION", 1, 365)
    reasons_text = reader.raw("BACKUP_REMOTE_QUEUE_REASONS")
    if reasons_text is None:
        queue_reasons = ("scheduled", "manual", "pre-update")
    else:
        queue_reasons_list: list[str] = []
        for chunk in reasons_text.split(","):
            item = chunk.strip().lower()
            if not item:
                continue
            if item not in _BACKUP_REASONS:
                reader.errors.append(
                    f"BACKUP_REMOTE_QUEUE_REASONS entry {item!r} is not one of "
                    + ", ".join(_BACKUP_REASONS)
                )
                continue
            if item not in queue_reasons_list:
                queue_reasons_list.append(item)
        queue_reasons = tuple(queue_reasons_list)

    access_file = reader.text("BACKUP_REMOTE_ACCESS_KEY_FILE", "")
    secret_file = reader.text("BACKUP_REMOTE_SECRET_KEY_FILE", "")
    token_file = reader.text("BACKUP_REMOTE_SESSION_TOKEN_FILE", "")
    if bool(access_file) != bool(secret_file):
        reader.errors.append(
            "BACKUP_REMOTE_ACCESS_KEY_FILE and BACKUP_REMOTE_SECRET_KEY_FILE must be set together"
        )
    if token_file and not access_file:
        reader.errors.append("BACKUP_REMOTE_SESSION_TOKEN_FILE requires the access/secret key files")
    if access_file:
        if reader.raw("AWS_ACCESS_KEY_ID") or reader.raw("AWS_SECRET_ACCESS_KEY"):
            reader.errors.append(
                "set either the BACKUP_REMOTE_*_FILE inputs or the standard AWS_ACCESS_KEY_ID variables, not both"
            )
        for name, value in (
            ("BACKUP_REMOTE_ACCESS_KEY_FILE", access_file),
            ("BACKUP_REMOTE_SECRET_KEY_FILE", secret_file),
        ):
            if not Path(value).is_file():
                reader.errors.append(f"{name} does not exist ({value})")

    ca_bundle = reader.text("BACKUP_REMOTE_CA_BUNDLE", "")
    if ca_bundle and not Path(ca_bundle).is_file():
        reader.errors.append(f"BACKUP_REMOTE_CA_BUNDLE does not exist ({ca_bundle})")

    min_free = reader.number("BACKUP_REMOTE_MIN_FREE_GB", 0.0, 1000.0)
    return RemoteSettings(
        enabled=enabled,
        endpoint=endpoint,
        bucket=bucket,
        prefix=prefix,
        region=region,
        path_style=reader.flag("BACKUP_REMOTE_PATH_STYLE", True),
        allow_http=allow_http,
        ca_bundle=ca_bundle,
        timeout=reader.integer("BACKUP_REMOTE_TIMEOUT", 30, 5, 600),
        retries=reader.integer("BACKUP_REMOTE_RETRIES", 4, 0, 10),
        max_backlog=reader.integer("BACKUP_REMOTE_MAX_BACKLOG", 20, 1, 200),
        retention=retention_value,
        min_free_gb=2.0 if min_free is None else min_free,
        queue_reasons=queue_reasons,
        access_key_file=access_file,
        secret_key_file=secret_file,
        session_token_file=token_file,
    )


def _encryption_settings(reader: _Reader) -> EncryptionSettings:
    enabled = reader.flag("BACKUP_ENCRYPTION_ENABLED", False)
    inline = reader.text("BACKUP_ENCRYPTION_RECIPIENT", "")
    path = reader.text("BACKUP_ENCRYPTION_RECIPIENT_FILE", "")
    if inline and path:
        reader.errors.append(
            "BACKUP_ENCRYPTION_RECIPIENT and BACKUP_ENCRYPTION_RECIPIENT_FILE are mutually exclusive"
        )
        inline = ""
    if path and not inline:
        try:
            inline = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            reader.errors.append("BACKUP_ENCRYPTION_RECIPIENT_FILE cannot be read")
            inline = ""
    if inline and not _AGE_RECIPIENT_RE.match(inline):
        reader.errors.append(
            "BACKUP_ENCRYPTION_RECIPIENT must be an age X25519 public key (age1...) or a file containing one"
        )
        inline = ""
    if enabled and not inline:
        reader.errors.append("BACKUP_ENCRYPTION_RECIPIENT is required when BACKUP_ENCRYPTION_ENABLED is true")
    identity = reader.text("BACKUP_ENCRYPTION_IDENTITY_FILE", "")
    if identity and not Path(identity).is_file():
        reader.errors.append(f"BACKUP_ENCRYPTION_IDENTITY_FILE does not exist ({identity})")
    return EncryptionSettings(enabled=enabled, recipient=inline, identity_file=identity)


def _metrics_settings(reader: _Reader) -> MetricsSettings:
    enabled = reader.flag("METRICS_ENABLED", False)
    bind = reader.text("METRICS_BIND", "127.0.0.1")
    try:
        ipaddress.ip_address(bind)
    except ValueError:
        reader.errors.append(f"METRICS_BIND must be an IP address, got {bind!r}")
        bind = "127.0.0.1"
    return MetricsSettings(
        enabled=enabled,
        bind=bind,
        port=reader.integer("METRICS_PORT", 9109, 1, 65535),
        interval=reader.integer("METRICS_SAMPLE_INTERVAL", 15, 5, 300),
    )


def _resource_settings(reader: _Reader) -> ResourceSettings:
    return ResourceSettings(
        disk_warn_percent=reader.number("RESOURCE_DISK_WARN_PERCENT", 1.0, 100.0),
        memory_warn_percent=reader.number("RESOURCE_MEMORY_WARN_PERCENT", 1.0, 100.0),
        throttle_warn_percent=reader.number("RESOURCE_THROTTLE_WARN_PERCENT", 1.0, 100.0),
        alert_cooldown=reader.integer("RESOURCE_ALERT_COOLDOWN", 3600, 60, 86400),
    )



def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Validate the environment and return typed settings."""
    env = os.environ if env is None else env
    reader = _Reader(env)

    settings = Settings()
    settings.present = frozenset(env.keys())

    settings.server_name = reader.text("SERVER_NAME", Settings.server_name)
    if not settings.server_name:
        reader.errors.append("SERVER_NAME must not be empty")
        settings.server_name = Settings.server_name
    if len(settings.server_name) > 200:
        reader.errors.append("SERVER_NAME must be 200 characters or fewer")
        settings.server_name = settings.server_name[:200]

    settings.server_password = reader.password("SERVER_PASSWORD")
    settings.admin_password = reader.password("ADMIN_PASSWORD")

    settings.max_players = reader.integer("MAX_PLAYERS", 20, 1, 200)
    settings.server_region = reader.optional_integer("SERVER_REGION", 0, 5)

    settings.game_port = reader.integer("GAME_PORT", 7777, 1, 65534)
    settings.pinger_port = reader.integer("PINGER_PORT", settings.game_port + 1, 1, 65535)
    settings.query_port = reader.integer("QUERY_PORT", 27015, 1, 65535)

    settings.pvp_enabled = reader.optional_flag("PVP_ENABLED")
    settings.drop_on_death = reader.optional_flag("DROP_ON_DEATH")
    settings.xp_multiplier = reader.number("XP_MULTIPLIER", 0.01, 100.0)
    settings.harvest_multiplier = reader.number("HARVEST_MULTIPLIER", 0.01, 100.0)
    crafting = reader.number("CRAFTING_MULTIPLIER", 0.01, 100.0)
    if crafting is None:
        crafting = reader.number("CRAFTING_COST_MULTIPLIER", 0.01, 100.0)
    settings.crafting_multiplier = crafting

    # ---- mods: one source of truth ------------------------------------
    if "MOD_IDS" in env:
        mods_value: str | None = env["MOD_IDS"]
        if "CONANEXILES_MODS" in env:
            reader.warnings.append("CONANEXILES_MODS is ignored because MOD_IDS is set")
    elif "CONANEXILES_MODS" in env:
        mods_value = env["CONANEXILES_MODS"]
    else:
        mods_value = None

    collection_id: int | None = None
    collection_raw = env.get("MOD_COLLECTION_ID")
    if collection_raw is not None:
        if not collection_raw.strip():
            reader.warnings.append(
                "MOD_COLLECTION_ID is empty; treating it as unset (nothing is removed)"
            )
        else:
            try:
                collection_id = parse_collection_id(collection_raw)
            except ConfigError as error:
                reader.errors.append(error.message)

    if collection_id is not None and mods_value is not None:
        reader.errors.append(
            "MOD_IDS and MOD_COLLECTION_ID are mutually exclusive: set exactly one source "
            "of truth for the managed mod list"
        )

    if collection_id is not None:
        settings.mods = ModSelection(
            managed=True,
            ids=(),
            source="collection",
            collection_id=collection_id,
        )
    else:
        try:
            settings.mods = parse_mod_ids(mods_value)
        except ConfigError as error:
            reader.errors.append(error.message)
            settings.mods = parse_mod_ids("")

    settings.mods_update_check = reader.flag("MOD_UPDATE_CHECK", False)
    settings.mods_check_interval = reader.optional_integer("MOD_CHECK_INTERVAL", 60, 86400 * 7)
    settings.mod_allow_empty = reader.flag("MOD_ALLOW_EMPTY", False)
    settings.mod_skip_unavailable = reader.flag("MOD_SKIP_UNAVAILABLE", False)
    settings.keep_generations = reader.integer("MOD_KEEP_GENERATIONS", 2, 1, 10)
    lock_path = reader.text("MOD_LOCK_FILE", "")
    if lock_path:
        if mods_value is not None or collection_id is not None:
            reader.errors.append(
                "MOD_LOCK_FILE is mutually exclusive with MOD_IDS, MOD_COLLECTION_ID and CONANEXILES_MODS: "
                "the lockfile is the source of truth for the pinned generation"
            )
        else:
            try:
                settings.mods = ModSelection(managed=True, ids=_lock_ids(Path(lock_path)), source="lock")
            except (OSError, ValueError, TypeError) as error:
                reader.errors.append(f"MOD_LOCK_FILE cannot be used: {error}")
    settings.mod_lock = ModLockSettings(path=lock_path)

    settings.auto_update = reader.flag("AUTO_UPDATE", True)
    settings.update_interval = reader.integer("UPDATE_INTERVAL", 1800, 60, 86400 * 7)
    settings.backup_enabled = reader.flag("BACKUP_ENABLED", True)
    settings.backup_interval = reader.integer("BACKUP_INTERVAL", 21600, 300, 86400 * 30)
    settings.backup_retention = reader.integer("BACKUP_RETENTION", 7, 1, 365)
    settings.backup_compression_level = reader.integer("BACKUP_COMPRESSION_LEVEL", 9, 1, 9)

    profile_value = env.get("SERVER_PROFILE")
    if profile_value is not None:
        profile_name = profile_value.strip().lower()
        if not profile_name:
            reader.warnings.append("SERVER_PROFILE is empty; no profile is applied")
        elif profile_name not in PROFILES:
            reader.errors.append(
                f"SERVER_PROFILE must be one of {', '.join(PROFILES)}, got {profile_value!r}"
            )
        else:
            settings.profile = profile_name

    # ---- automation: schedule and player policy -----------------------
    schedule_value = env.get("RESTART_SCHEDULE")
    if schedule_value is not None and schedule_value.strip():
        try:
            settings.restart_schedule = parse_schedule(schedule_value)
        except ValueError as error:
            reader.errors.append(f"RESTART_SCHEDULE {error}")
    days_value = env.get("RESTART_DAYS")
    try:
        settings.restart_days = parse_days(days_value)
    except ValueError as error:
        reader.errors.append(f"RESTART_DAYS {error}")
    if days_value is not None and not settings.restart_schedule:
        reader.warnings.append("RESTART_DAYS has no effect while RESTART_SCHEDULE is unset")

    warn_value = env.get("MAINTENANCE_WARN_MINUTES")
    if warn_value is not None:
        try:
            settings.maintenance_warn_minutes = parse_warn_minutes(warn_value)
        except ValueError as error:
            reader.errors.append(f"MAINTENANCE_WARN_MINUTES {error}")

    policy = reader.text("MAINTENANCE_PLAYER_POLICY", "immediate").lower()
    if policy not in POLICIES:
        reader.errors.append(
            "MAINTENANCE_PLAYER_POLICY must be one of " + ", ".join(POLICIES) + f", got {policy!r}"
        )
        policy = "immediate"
    settings.maintenance_player_policy = policy

    settings.maintenance_max_defer_seconds = reader.integer(
        "MAINTENANCE_MAX_DEFER_SECONDS", 3600, 0, 86400 * 7
    )
    settings.maintenance_force_after_defer = reader.flag("MAINTENANCE_FORCE_AFTER_DEFER", False)
    if settings.maintenance_force_after_defer and policy != "empty":
        reader.warnings.append(
            "MAINTENANCE_FORCE_AFTER_DEFER only applies to MAINTENANCE_PLAYER_POLICY=empty; "
            f"it has no effect with {policy!r}"
        )
    if settings.maintenance_warn_minutes and warn_value is not None and not settings.restart_schedule:
        reader.warnings.append(
            "MAINTENANCE_WARN_MINUTES only affects scheduled restarts; "
            "polling-triggered updates stay immediate"
        )

    # ---- notifications -------------------------------------------------
    settings.discord_webhook_url = _webhook_url(reader)
    try:
        settings.discord_events = parse_event_categories(env.get("DISCORD_EVENTS"))
    except ValueError as error:
        reader.errors.append(f"DISCORD_EVENTS {error}")
    if settings.discord_webhook_url and not settings.discord_events:
        reader.warnings.append(
            "DISCORD_WEBHOOK_URL is set but DISCORD_EVENTS selects no events; nothing will be sent"
        )

    settings.puid = reader.integer("PUID", 1000, 1, 2**31 - 1)
    settings.pgid = reader.integer("PGID", 1000, 1, 2**31 - 1)
    settings.tz = reader.text("TZ", "UTC")
    try:
        ZoneInfo(settings.tz)
    except (ZoneInfoNotFoundError, ValueError):
        reader.errors.append(f"TZ {settings.tz!r} is not a known timezone")
        settings.tz = "UTC"

    settings.rcon_enabled = reader.flag("RCON_ENABLED", False)
    settings.rcon_password = reader.password("RCON_PASSWORD")
    settings.rcon_port = reader.integer("RCON_PORT", 25575, 1, 65535)

    settings.shutdown_timeout = reader.integer("SHUTDOWN_TIMEOUT", 120, 10, 900)
    settings.stop_escalation_timeout = reader.integer("STOP_ESCALATION_TIMEOUT", 20, 5, 300)
    settings.startup_timeout = reader.integer("STARTUP_TIMEOUT", 600, 60, 3600)
    settings.health_interval = reader.integer("HEALTH_INTERVAL", 15, 2, 600)
    settings.update_timeout = reader.integer("UPDATE_TIMEOUT", 3600, 300, 86400)
    settings.steam_timeout = reader.integer("STEAM_TIMEOUT", 180, 30, 1800)
    settings.steam_retries = reader.integer("STEAM_RETRIES", 2, 0, 5)
    settings.disk_min_free_gb = reader.number("DISK_MIN_FREE_GB", 1.0, 1000.0) or 10.0

    settings.crash_brake_enabled = reader.flag("CRASH_BRAKE_ENABLED", True)
    settings.crash_brake_max_crashes = reader.integer("CRASH_BRAKE_MAX_CRASHES", 5, 1, 1000)
    settings.crash_brake_window_seconds = reader.integer("CRASH_BRAKE_WINDOW_SECONDS", 1800, 60, 604800)
    if not settings.crash_brake_enabled:
        reader.warnings.append(
            "CRASH_BRAKE_ENABLED is false: automatic restarts continue with bounded backoff "
            "and a persisted crash lockout is ignored; crash evidence is still recorded"
        )
    if (
        settings.crash_brake_enabled
        and settings.crash_brake_window_seconds < settings.crash_brake_max_crashes * 60
    ):
        reader.warnings.append(
            "CRASH_BRAKE_WINDOW_SECONDS is shorter than CRASH_BRAKE_MAX_CRASHES minutes; "
            "the brake will rarely engage"
        )

    settings.log_level = reader.text("LOG_LEVEL", "info").lower()
    if settings.log_level not in {"debug", "info", "warn", "warning", "error"}:
        reader.errors.append(f"LOG_LEVEL must be debug, info, warn or error, got {settings.log_level!r}")
        settings.log_level = "info"

    instance = env.get("CONANEXILES_INSTANCENAME")
    if instance is not None:
        instance = instance.strip()
        if instance:
            if not _INSTANCE_RE.match(instance):
                reader.errors.append(
                    "CONANEXILES_INSTANCENAME may only contain letters, digits, dot, dash and underscore"
                )
            else:
                settings.instance = instance

    settings.xvfb_enabled = reader.flag("XVFB_ENABLED", True)
    settings.log_file = reader.text("LOG_FILE", "")
    if settings.log_file and not settings.log_file.startswith("/"):
        reader.errors.append("LOG_FILE must be an absolute path")

    # ---- optional subsystems -------------------------------------------
    settings.remote = _remote_settings(reader)
    settings.encryption = _encryption_settings(reader)
    settings.metrics = _metrics_settings(reader)
    settings.resources = _resource_settings(reader)
    if settings.encryption.enabled and not settings.remote.enabled:
        reader.warnings.append(
            "BACKUP_ENCRYPTION_ENABLED only affects remote uploads; BACKUP_REMOTE_ENABLED is false"
        )
    if settings.remote.enabled and not settings.backup_enabled:
        reader.warnings.append(
            "BACKUP_REMOTE_ENABLED is true but BACKUP_ENABLED is false; nothing new will be queued"
        )
    if settings.metrics.enabled and settings.metrics.port in {
        settings.game_port,
        settings.pinger_port,
        settings.query_port,
        settings.rcon_port,
    }:
        reader.errors.append(
            "METRICS_PORT must differ from GAME_PORT, PINGER_PORT, QUERY_PORT and RCON_PORT"
        )
    if settings.resources.any_warning and not settings.metrics.enabled:
        reader.warnings.append(
            "resource thresholds are evaluated by the runtime and do not require METRICS_ENABLED"
        )

    # ---- cross-field validation ---------------------------------------
    if not settings.admin_password:
        reader.errors.append(
            "ADMIN_PASSWORD is required",
        )
    else:
        if len(settings.admin_password) < 8:
            reader.errors.append("ADMIN_PASSWORD must be at least 8 characters")
        if settings.admin_password.strip().lower() in {"changeme", "admin", "password", "conan"}:
            reader.errors.append("ADMIN_PASSWORD must not be a default or placeholder value")
        if settings.server_password and settings.admin_password == settings.server_password:
            reader.errors.append("ADMIN_PASSWORD must differ from SERVER_PASSWORD")

    if settings.rcon_enabled:
        if not settings.rcon_password:
            reader.errors.append("RCON_PASSWORD is required when RCON_ENABLED is true")
        elif len(settings.rcon_password) < 8:
            reader.errors.append("RCON_PASSWORD must be at least 8 characters")
        elif settings.rcon_password == settings.admin_password:
            reader.errors.append("RCON_PASSWORD must differ from ADMIN_PASSWORD")
        if settings.rcon_port in (settings.game_port, settings.query_port):
            reader.errors.append("RCON_PORT must differ from GAME_PORT and QUERY_PORT")

    if settings.pinger_port != settings.game_port + 1:
        reader.errors.append(
            f"PINGER_PORT must be GAME_PORT+1 ({settings.game_port + 1}): the server binds that "
            "port itself, so a mismatched published mapping would black-hole server-list pings"
        )
    if settings.query_port == settings.game_port:
        reader.errors.append("QUERY_PORT must differ from GAME_PORT")
    if settings.query_port == settings.game_port + 1:
        reader.errors.append(
            "QUERY_PORT must not be GAME_PORT+1: that UDP port is the server-list pinger"
        )

    # ---- Agent D (backup/storage): my own reader block ------------------
    # BACKUP_LOW_PRIORITY=true wraps the external age encrypt/decrypt helper
    # in nice/ionice when those tools exist. Kernel caveats (documented in
    # cond.encryption): nice (setpriority(2)) and ioprio are inherited by
    # child processes and cannot be raised back without privileges, so the
    # runtime process itself - and any Wine/game child it spawns later - is
    # deliberately never reniced; only the short-lived helper child is.
    settings.backup_low_priority = reader.flag("BACKUP_LOW_PRIORITY", False)
    object.__setattr__(settings.encryption, "low_priority", settings.backup_low_priority)

    if reader.errors:
        raise ConfigError(
            "invalid configuration:\n  - " + "\n  - ".join(reader.errors),
            hint="see docs/configuration.md for the supported variables",
        )

    settings.warnings = tuple(reader.warnings)
    return settings


def apply_timezone(settings: Settings) -> None:
    """Make the process (and therefore log timestamps) use ``TZ``."""
    os.environ["TZ"] = settings.tz
    if hasattr(time, "tzset"):  # not available on Windows, irrelevant for the image
        time.tzset()
