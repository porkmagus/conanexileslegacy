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
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WORKSHOP_ID_RE = re.compile(r"^[0-9]{1,20}$")


@dataclass(frozen=True)
class ModSelection:
    """Parsed ``MOD_IDS`` value.

    ``managed`` False means the variable was unset: keep whatever modlist the
    operator already has. ``managed`` True with no ids means manage an empty
    modlist (an explicit removal request).
    """

    managed: bool
    ids: tuple[int, ...] = ()

    @property
    def empty(self) -> bool:
        return self.managed and not self.ids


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
    keep_generations: int = 2
    # automation
    auto_update: bool = True
    update_interval: int = 1800
    backup_enabled: bool = True
    backup_interval: int = 21600
    backup_retention: int = 7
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
    # runtime
    log_level: str = "info"
    instance: str | None = None
    xvfb_enabled: bool = True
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

    try:
        settings.mods = parse_mod_ids(env.get("MOD_IDS") if "MOD_IDS" in env else None)
    except ConfigError as error:
        reader.errors.append(error.message)
        settings.mods = parse_mod_ids("")

    settings.mods_update_check = reader.flag("MOD_UPDATE_CHECK", False)
    settings.keep_generations = reader.integer("MOD_KEEP_GENERATIONS", 2, 1, 10)

    settings.auto_update = reader.flag("AUTO_UPDATE", True)
    settings.update_interval = reader.integer("UPDATE_INTERVAL", 1800, 60, 86400 * 7)
    settings.backup_enabled = reader.flag("BACKUP_ENABLED", True)
    settings.backup_interval = reader.integer("BACKUP_INTERVAL", 21600, 300, 86400 * 30)
    settings.backup_retention = reader.integer("BACKUP_RETENTION", 7, 1, 365)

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
