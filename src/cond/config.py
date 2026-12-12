"""Map the environment contract onto the Legacy INI files.

Precedence (documented in ``docs/configuration.md``):

1. A fresh install gets a minimal baseline file. The game fills every key it
   does not find with its own defaults, so this fork never bakes in a stale
   copy of somebody else's gameplay values.
2. Convenience variables (``SERVER_NAME`` … ``CRAFTING_MULTIPLIER``) are
   applied only when the operator supplied them. An absent variable leaves the
   existing INI untouched.
3. The upstream-compatible ``CONANEXILES_<File>_<Section>_<Key>`` overrides are
   applied last and win over a convenience variable for the same key.

Every write is atomic and idempotent; unrelated lines, comments and unknown
sections are preserved byte for byte. No value is ever evaluated by a shell.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .envcfg import Settings
from .errors import ConfigError
from .ini import IniDocument
from .log import Logger, looks_secret
from .paths import Paths
from .profiles import Profile
from .profiles import get as get_profile

# Files the upstream convention may target. Anything else is ignored with a
# warning, because a typo in a variable name must not create a new INI file
# that the game will never read.
INIFILES = {
    "Engine",
    "Game",
    "GameUserSettings",
    "ServerSettings",
    "Scalability",
    "Input",
    "DeviceProfiles",
    "Hardware",
    "GameplayTags",
    "GraniteCooked",
    "GraniteCookedMod",
    "CharacterLOD",
    "Compat",
    "EditorPerProjectUserSettings",
    "Lightmass",
}

_OVERRIDE_RE = re.compile(r"^CONANEXILES_([A-Za-z]+)_([^_]+)_(.+)$")

# Variables that select runtime behaviour rather than INI content.
RESERVED = {
    "CONANEXILES_INSTANCENAME",
    "CONANEXILES_MASTERSERVER",
    "CONANEXILES_MODS",
    "CONANEXILES_PORT",
    "CONANEXILES_QUERYPORT",
    "CONANEXILES_CMDSWITCHES",
    "CONANEXILES_SERVER_TYPE",
    "CONANEXILES_UPDATE_CHECK_INTERVAL",
    "CONANEXILES_UPDATE_SHUTDOWN_TIMER",
}


def _fmt_bool(value: bool) -> str:
    return "True" if value else "False"


def _fmt_bit(value: bool) -> str:
    return "1" if value else "0"


def _fmt_float(value: float) -> str:
    return f"{value:.6f}"


@dataclass(frozen=True)
class Mapped:
    variable: str
    file: str
    section: str
    key: str
    fmt: Any = str

    def format(self, value: Any) -> str:
        return self.fmt(value)


# Sources for every mapping are recorded in docs/configuration.md. They were
# taken from Funcom's own server documentation, the community server-settings
# reference, and the working upstream image; see the docs table for links.
CONVENIENCE: tuple[Mapped, ...] = (
    Mapped("SERVER_NAME", "Engine", "OnlineSubsystemSteam", "ServerName"),
    Mapped("SERVER_PASSWORD", "Engine", "OnlineSubsystemSteam", "ServerPassword"),
    Mapped("ADMIN_PASSWORD", "ServerSettings", "ServerSettings", "AdminPassword"),
    Mapped("MAX_PLAYERS", "Engine", "/Script/Engine.GameSession", "MaxPlayers"),
    Mapped("SERVER_REGION", "ServerSettings", "ServerSettings", "serverRegion"),
    Mapped("GAME_PORT", "Engine", "URL", "Port"),
    Mapped("QUERY_PORT", "Engine", "OnlineSubsystemSteam", "ServerQueryPort"),
    Mapped("PVP_ENABLED", "ServerSettings", "ServerSettings", "PVPEnabled", _fmt_bool),
    Mapped("DROP_ON_DEATH", "ServerSettings", "ServerSettings", "DropEquipmentOnDeath", _fmt_bool),
    Mapped("XP_MULTIPLIER", "ServerSettings", "ServerSettings", "PlayerXPRateMultiplier", _fmt_float),
    Mapped("HARVEST_MULTIPLIER", "ServerSettings", "ServerSettings", "HarvestAmountMultiplier", _fmt_float),
    Mapped("CRAFTING_MULTIPLIER", "ServerSettings", "ServerSettings", "CraftingCostMultiplier", _fmt_float),
    Mapped("RCON_ENABLED", "Game", "RconPlugin", "RconEnabled", _fmt_bit),
    Mapped("RCON_PASSWORD", "Game", "RconPlugin", "RconPassword"),
    Mapped("RCON_PORT", "Game", "RconPlugin", "RconPort"),
)

# Keys that must not be contradicted by an advanced override.
_GUARDED = {
    ("ServerSettings", "ServerSettings", "AdminPassword"): ("ADMIN_PASSWORD",),
    ("Game", "RconPlugin", "RconPassword"): ("RCON_PASSWORD",),
}


@dataclass
class ConfigResult:
    changes: list[str] = field(default_factory=list)
    game_port: int = 7777
    query_port: int = 27015
    first_install: bool = False
    warnings: list[str] = field(default_factory=list)
    profile: str | None = None
    profile_keys: list[str] = field(default_factory=list)
    profile_skipped: list[str] = field(default_factory=list)
    details: list[dict[str, object]] = field(default_factory=list)


class Configurator:
    """Applies settings to the INI files under the container's config folder."""

    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        log: Logger,
        env: Mapping[str, str] | None = None,
        *,
        profile: str | None = None,
        overwrite_profile: bool = False,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        self.env = dict(env or {})
        self.docs: dict[str, IniDocument] = {}
        self.result = ConfigResult()
        self.overwrite_profile = overwrite_profile
        name = profile if profile is not None else settings.profile
        self.profile: Profile | None = get_profile(name) if name else None
        if self.profile is not None:
            self.result.profile = self.profile.name

    # ---- document handling ---------------------------------------------
    def _path(self, name: str) -> Path:
        return self.paths.config_dir / f"{name}.ini"

    def _doc(self, name: str) -> IniDocument:
        if name not in self.docs:
            self.docs[name] = IniDocument.from_path(self._path(name))
        return self.docs[name]

    def _set(self, name: str, section: str, key: str, value: str) -> None:
        document = self._doc(name)
        before = document.get(section, key)
        if document.set(section, key, value):
            self.result.changes.append(f"{name}.ini [{section}] {key}")
            self.result.details.append(
                {
                    "file": f"{name}.ini",
                    "section": section,
                    "key": key,
                    "before": before,
                    "after": value,
                    "secret": looks_secret(key),
                }
            )
            shown = "***" if looks_secret(key) else value
            self.log.info("config set", file=f"{name}.ini", section=section, key=key, value=shown)

    # ---- fresh install --------------------------------------------------
    def _seed_fresh_install(self) -> None:
        server_settings = self._path("ServerSettings")
        if server_settings.exists():
            return
        self.result.first_install = True
        document = self._doc("ServerSettings")
        if not document.sections():
            document.lines.extend(
                [
                    "; Generated by conand on first start.",
                    "; The server fills in every key that is not listed here with its own default.",
                    "[ServerSettings]",
                ]
            )
            pvp = self.settings.pvp_enabled
            document.set("ServerSettings", "PVPEnabled", _fmt_bool(bool(pvp) if pvp is not None else False))
            document.set("ServerSettings", "AdminPassword", self.settings.admin_password)
            self.log.info("created first-install ServerSettings.ini")

    # ---- profiles --------------------------------------------------------
    def _apply_profile(self) -> None:
        """Seed profile values, never overriding the administrator.

        On a normal start only *missing* keys are seeded: once a key exists in
        the INI (from a previous run or a hand edit) the profile leaves it
        alone. ``overwrite_profile`` is the explicit ``profile apply`` path.
        """
        if self.profile is None or not self.profile.settings:
            return
        for item in self.profile.settings:
            if self.settings.is_set(item.variable):
                self.result.profile_skipped.append(f"{item.variable} (set explicitly)")
                continue
            current = self._doc(item.file).get(item.section, item.key)
            if current is not None and not self.overwrite_profile:
                self.result.profile_skipped.append(f"{item.key} (already present)")
                continue
            self._set(item.file, item.section, item.key, item.value)
            self.result.profile_keys.append(item.key)

    # ---- convenience variables -----------------------------------------
    def _apply_convenience(self) -> None:
        for mapping in CONVENIENCE:
            if not self.settings.is_set(mapping.variable):
                continue
            value = self._read_variable(mapping.variable)
            if value is None:
                continue
            self._set(mapping.file, mapping.section, mapping.key, mapping.format(value))

    def _read_variable(self, name: str) -> Any:
        settings = self.settings
        attribute = {
            "SERVER_NAME": "server_name",
            "SERVER_PASSWORD": "server_password",
            "ADMIN_PASSWORD": "admin_password",
            "MAX_PLAYERS": "max_players",
            "SERVER_REGION": "server_region",
            "GAME_PORT": "game_port",
            "QUERY_PORT": "query_port",
            "PVP_ENABLED": "pvp_enabled",
            "DROP_ON_DEATH": "drop_on_death",
            "XP_MULTIPLIER": "xp_multiplier",
            "HARVEST_MULTIPLIER": "harvest_multiplier",
            "CRAFTING_MULTIPLIER": "crafting_multiplier",
            "RCON_ENABLED": "rcon_enabled",
            "RCON_PASSWORD": "rcon_password",
            "RCON_PORT": "rcon_port",
        }.get(name)
        if attribute is None:  # pragma: no cover - table and map are in sync
            return None
        return getattr(settings, attribute)

    # ---- upstream advanced overrides -----------------------------------
    def _apply_overrides(self) -> None:
        for variable in sorted(self.env):
            if variable in RESERVED or not variable.startswith("CONANEXILES_"):
                continue
            match = _OVERRIDE_RE.match(variable)
            if not match:
                continue
            file_name, section, key = match.group(1), match.group(2), match.group(3)
            if file_name not in INIFILES:
                self.result.warnings.append(
                    f"ignoring {variable}: {file_name!r} is not a supported INI file name"
                )
                continue
            value = self.env[variable]
            if "\n" in value or "\r" in value:
                raise ConfigError(f"{variable} must not contain newlines")
            self._check_conflict(file_name, section, key, value, variable)
            self._set(file_name, section, key, value)

    def _check_conflict(self, file_name: str, section: str, key: str, value: str, variable: str) -> None:
        for (guard_file, guard_section, guard_key), owners in _GUARDED.items():
            if (file_name, section, key) != (guard_file, guard_section, guard_key):
                continue
            for owner in owners:
                if not self.settings.is_set(owner):
                    continue
                expected = getattr(self.settings, owner.lower())
                if expected != value:
                    raise ConfigError(
                        f"{variable} conflicts with {owner}",
                        hint=f"set only one of them; {owner} is the supported variable",
                    )

    # ---- effective values ----------------------------------------------
    def _effective(self) -> None:
        """Resolve ports, preferring an existing INI when its variable is unset."""
        game_port = self.settings.game_port
        query_port = self.settings.query_port
        engine = self._doc("Engine") if self._path("Engine").exists() else None
        if engine is not None:
            if not self.settings.is_set("GAME_PORT"):
                configured = engine.get("URL", "Port")
                if configured and configured.isdigit():
                    game_port = int(configured)
                    if game_port != self.settings.game_port:
                        self.result.warnings.append(
                            f"Engine.ini Port={game_port} is in use; set GAME_PORT to make it explicit"
                        )
            if not self.settings.is_set("QUERY_PORT"):
                configured = engine.get("OnlineSubsystemSteam", "ServerQueryPort")
                if configured and configured.isdigit():
                    query_port = int(configured)
                    if query_port != self.settings.query_port:
                        self.result.warnings.append(
                            f"Engine.ini ServerQueryPort={query_port} is in use; set QUERY_PORT to make it explicit"
                        )
        self.result.game_port = game_port
        self.result.query_port = query_port

    # ---- entry point ----------------------------------------------------
    def _prepare(self) -> None:
        self._seed_fresh_install()
        self._apply_profile()
        self._apply_convenience()
        self._apply_overrides()
        self._effective()

    def preview(self) -> ConfigResult:
        """Compute what ``apply`` would change, without touching the volume."""
        self._prepare()
        return self.result

    def apply(self) -> ConfigResult:
        self.paths.config_dir.mkdir(parents=True, exist_ok=True)
        self._prepare()

        # Write only files that actually changed.
        for name, document in self.docs.items():
            path = self._path(name)
            if document.write(path):
                self.log.debug("wrote config file", file=str(path))

        for warning in self.result.warnings:
            self.log.warn(warning)
        if self.result.changes:
            self.log.info("configuration applied", entries=len(self.result.changes))
        return self.result
