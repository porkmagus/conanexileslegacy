"""Configuration profiles: versioned bootstrap defaults, not a second authority.

A profile is a small, versioned set of *verified* Legacy settings with values
chosen by this project. It is deliberately not a game-settings database: every
key it writes already appears in the mapping table in :mod:`cond.config`, whose
sources are documented in ``docs/configuration.md``.

Rules
-----
* A profile never overrides an administrator. An explicit environment variable
  wins, and an advanced ``CONANEXILES_*`` override is applied afterwards.
* The daemon only **seeds missing keys**. A key that already exists in the INI
  is never rewritten on restart, so a profile cannot quietly reset edits.
  ``conand profile apply`` is the explicit way to change existing values.
* ``custom`` (and leaving ``SERVER_PROFILE`` unset) changes nothing at all.
* Profile data is stable, named and versioned. Unknown names are an error, never
  a silent fallback.
"""

from __future__ import annotations

from dataclasses import dataclass

PROFILE_SCHEMA = 1


@dataclass(frozen=True)
class ProfileSetting:
    """One INI value a profile can seed, and the variable that overrides it."""

    variable: str
    file: str
    section: str
    key: str
    value: str


@dataclass(frozen=True)
class Profile:
    name: str
    summary: str
    settings: tuple[ProfileSetting, ...] = ()
    version: int = PROFILE_SCHEMA

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": self.version,
            "name": self.name,
            "summary": self.summary,
            "settings": [
                {
                    "variable": item.variable,
                    "file": item.file,
                    "section": item.section,
                    "key": item.key,
                    "value": item.value,
                }
                for item in self.settings
            ],
        }


def _setting(variable: str, file: str, section: str, key: str, value: str) -> ProfileSetting:
    return ProfileSetting(variable=variable, file=file, section=section, key=key, value=value)


_SERVER = "ServerSettings"
_SERVER_SECTION = "ServerSettings"


PROFILES: dict[str, Profile] = {
    "vanilla": Profile(
        name="vanilla",
        summary="change nothing; the game's own defaults apply",
        settings=(),
    ),
    "pve-casual": Profile(
        name="pve-casual",
        summary="cooperative PvE, faster progression and harvesting",
        settings=(
            _setting("PVP_ENABLED", _SERVER, _SERVER_SECTION, "PVPEnabled", "False"),
            _setting("DROP_ON_DEATH", _SERVER, _SERVER_SECTION, "DropEquipmentOnDeath", "False"),
            _setting("XP_MULTIPLIER", _SERVER, _SERVER_SECTION, "PlayerXPRateMultiplier", "2.000000"),
            _setting("HARVEST_MULTIPLIER", _SERVER, _SERVER_SECTION, "HarvestAmountMultiplier", "2.000000"),
        ),
    ),
    "pve-hardcore": Profile(
        name="pve-hardcore",
        summary="PvE with the standard rates and equipment loss on death",
        settings=(
            _setting("PVP_ENABLED", _SERVER, _SERVER_SECTION, "PVPEnabled", "False"),
            _setting("DROP_ON_DEATH", _SERVER, _SERVER_SECTION, "DropEquipmentOnDeath", "True"),
            _setting("XP_MULTIPLIER", _SERVER, _SERVER_SECTION, "PlayerXPRateMultiplier", "1.000000"),
            _setting("HARVEST_MULTIPLIER", _SERVER, _SERVER_SECTION, "HarvestAmountMultiplier", "1.000000"),
        ),
    ),
    "pvp": Profile(
        name="pvp",
        summary="player conflict enabled, standard rates, equipment drops on death",
        settings=(
            _setting("PVP_ENABLED", _SERVER, _SERVER_SECTION, "PVPEnabled", "True"),
            _setting("DROP_ON_DEATH", _SERVER, _SERVER_SECTION, "DropEquipmentOnDeath", "True"),
            _setting("XP_MULTIPLIER", _SERVER, _SERVER_SECTION, "PlayerXPRateMultiplier", "1.000000"),
            _setting("HARVEST_MULTIPLIER", _SERVER, _SERVER_SECTION, "HarvestAmountMultiplier", "1.000000"),
        ),
    ),
    "roleplay": Profile(
        name="roleplay",
        summary="no PvP, no equipment loss, slightly richer harvesting",
        settings=(
            _setting("PVP_ENABLED", _SERVER, _SERVER_SECTION, "PVPEnabled", "False"),
            _setting("DROP_ON_DEATH", _SERVER, _SERVER_SECTION, "DropEquipmentOnDeath", "False"),
            _setting("HARVEST_MULTIPLIER", _SERVER, _SERVER_SECTION, "HarvestAmountMultiplier", "1.500000"),
        ),
    ),
    "custom": Profile(
        name="custom",
        summary="use only the variables you set yourself",
        settings=(),
    ),
}

PROFILE_NAMES: tuple[str, ...] = tuple(PROFILES)


def get(name: str) -> Profile:
    """Return a profile or raise ``KeyError`` with the supported names."""
    key = name.strip().lower()
    if key not in PROFILES:
        raise KeyError(key)
    return PROFILES[key]


def listing() -> list[dict[str, object]]:
    return [
        {
            "name": profile.name,
            "summary": profile.summary,
            "settings": len(profile.settings),
            "version": profile.version,
        }
        for profile in PROFILES.values()
    ]
