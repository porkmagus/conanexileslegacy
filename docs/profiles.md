# Configuration profiles, validation and the wizard

Profiles are **bootstrap defaults**: a small, versioned set of settings you can
ask for by name instead of spelling out variables. They are not a second
configuration authority, and they never override an administrator.

```sh
conand profile list
conand profile show pve-casual
conand profile plan pvp          # read-only preview against the current INI files
conand profile apply pvp --yes   # explicit change of an existing install
```

## Precedence

1. An explicit `CONANEXILES_<File>_<Section>_<Key>` override wins.
2. An explicit convenience variable (`PVP_ENABLED`, `XP_MULTIPLIER`, …) wins.
3. A profile value, applied only where the variable above is **not set**.
4. Whatever the game's own defaults are for keys nobody wrote.

Two different mechanisms exist on purpose:

| Situation | Behaviour |
| --- | --- |
| `SERVER_PROFILE` set, server starts | Seeds **missing** keys only. A key already in the INI is never rewritten, so a restart cannot reset an edit. |
| `conand profile apply NAME` | Rewrites the profile's keys (still skipping variables you set explicitly), after copying the current INI files to `/backups/config-<stamp>/`. |

`custom` and an unset `SERVER_PROFILE` change nothing at all. Switching to
`vanilla` also changes nothing: it means "use the game's defaults", so the
project does not invent values for it.

## Profiles

Every key below already appears in the verified mapping table in
[configuration.md](configuration.md#ini-mapping); a profile only chooses values
for keys the runtime already writes. The *values* are this project's opinion,
not Funcom's defaults.

| Profile | PvP | Drop on death | XP | Harvest | Crafting cost |
| --- | --- | --- | --- | --- | --- |
| `vanilla` | — | — | — | — | — |
| `pve-casual` | off | off | ×2 | ×2 | — |
| `pve-hardcore` | off | on | ×1 | ×1 | — |
| `pvp` | on | on | ×1 | ×1 | — |
| `roleplay` | off | off | — | ×1.5 | — |
| `custom` | — | — | — | — | — |

`—` means the profile does not write that key at all. The corresponding INI
keys are `PVPEnabled`, `DropEquipmentOnDeath`, `PlayerXPRateMultiplier`,
`HarvestAmountMultiplier` and `CraftingCostMultiplier` in
`ServerSettings.ini [ServerSettings]`.

The profile data is stable and versioned (`schema: 1`); `conand profile show
NAME --json` prints exactly what it contains, and `profile list --json` is the
machine-readable index.

## Removing or changing a profile

* To stop seeding a profile, remove `SERVER_PROFILE`. Existing values stay where
  they are.
* To change values, run `conand profile apply` with the new profile (server
  stopped). The previous INI files are copied to `/backups/config-<stamp>/`
  first; copy them back to roll back.
* A profile change never touches the world database, the mod selection or the
  install.

## `conand config validate`

Read-only structural validation of the INI files in the config volume. It
reports:

* a file that cannot be read,
* a file with no `[section]` header,
* a line that is neither a section nor `key=value`,
* a key before any section,
* a duplicate key inside a section,
* `AdminPassword` in the INI diverging from `ADMIN_PASSWORD` (the next start
  rewrites it, so this is a warning, not an error).

Exit code `0` when clean, `1` when problems were found, `78` for an invalid
environment. `--json` prints `{ok, config_dir, files, issues, warnings}`.

## `conand config diff`

Shows exactly what a config apply would change, without writing:

```sh
conand config diff --json
```

Each entry is `{file, section, key, before, after, secret}`; `before`/`after`
become `***` for secret-looking keys. Exit code `0` means "nothing would change",
`1` means "there are changes" — useful in a pre-flight check.

## `conand config wizard`

Interactive on a TTY; fully noninteractive with `--answers`:

```sh
conand config wizard --output /backups/conan.env
conand config wizard --answers answers.json --output /backups/conan.env
```

```json
{
  "SERVER_NAME": "Sean's Server",
  "ADMIN_PASSWORD": "a-long-password",
  "MAX_PLAYERS": 30,
  "SERVER_PROFILE": "pve-casual"
}
```

The wizard:

* validates the whole environment with the same parser the container uses
  **before** it writes anything,
* writes a `.env` file with mode `0600`, never overwriting an existing file
  without `--force`,
* never prints a password, masks input with `getpass`, and never treats a value
  as shell syntax,
* refuses values that would be ambiguous in a `.env` file (newlines, `$`),
  quoting values that need it,
* prints a minimal Compose snippet that references the file — it does not start,
  stop or create a container.

Supported answer keys: `ADMIN_PASSWORD`, `SERVER_NAME`, `SERVER_PASSWORD`,
`MAX_PLAYERS`, `GAME_PORT`, `QUERY_PORT`, `SERVER_PROFILE`, `BACKUP_ENABLED`.
Unknown keys are rejected rather than ignored.
