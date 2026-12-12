# Configuration reference

Everything is configured with environment variables. `ADMIN_PASSWORD` is the
only one you must set; everything else has a working default.

The runtime validates the whole environment at startup and refuses to start on a
bad value, listing every problem at once. It never guesses, and it never writes a
value you did not ask for.

## Where the settings go

The repository ships one canonical file, [`docker-compose.yml`](../docker-compose.yml),
that lists **every** supported setting and needs **no `.env`**: paste it into
Portainer's stack editor or run `docker compose up -d` next to it. Required
password aside, it boots with its defaults.

Three ways to set a value, in increasing precedence:

1. an `.env` file next to the Compose file (still supported, nothing breaks);
2. a shell/Portainer variable of the same name;
3. the value written directly in `docker-compose.yml`.

`${NAME:-default}` is used for settings where "unset" and "empty" mean the same
thing. Settings where they do **not** mean the same thing — `MOD_IDS`,
`MOD_COLLECTION_ID`, `MOD_LOCK_FILE`, the gameplay overrides, the `_FILE`
secret alternatives, RCON, metrics — are written as **commented** lines on
purpose. Uncommenting one opts in; leaving it commented leaves your volume
alone. `tools/check_compose_settings.py` fails CI if that ever drifts.

### Migrating from a `.env`-based deployment

Earlier versions shipped `env_file: .env`, so the whole `.env` was injected as
environment. Nothing breaks, but the two styles cover different things:

* **Values for settings that are active in `docker-compose.yml`** (server name,
  ports, backups, timeouts, crash recovery, …) still arrive from `.env`, because
  Compose loads `.env` for interpolation. Those lines are `${NAME:-default}`, so
  an existing value wins over the default and an explicit value in the file wins
  over both.
* **Presence-sensitive settings** (`MOD_IDS`, `MOD_COLLECTION_ID`, `MOD_LOCK_FILE`,
  `RCON_*`, `METRICS_*`, remote storage, gameplay overrides) are *commented* in
  the canonical file, so an `.env` no longer injects them by itself.

To keep an existing `.env` fully in charge — the exact previous behaviour with no
rewriting — uncomment the two lines in the service:

```yaml
    env_file:
      - .env
```

Then `docker compose config` shows the combined environment and you can delete
each variable from `.env` as you move it into the stack file. Precedence with
both in play: an explicit value under `environment:` beats an `env_file` value,
and an `env_file` value beats a `${NAME:-default}` fallback. This is the only
supported migration path and it uses no feature newer than Compose v2.0.

A failure you may see while migrating: `required variable ADMIN_PASSWORD is
missing a value`. That is the required-password interpolation doing its job — an
empty `ADMIN_PASSWORD=` counts as unset, so set a real value (8+ characters,
different from `SERVER_PASSWORD` and `RCON_PASSWORD`).

## Two rules that explain the rest

1. **Presence matters.** A variable that is *absent* (commented out in `.env` or
   in the Compose file) means "leave the existing setting alone". A variable
   that is *present and empty* means "set it to empty". The difference matters
   most for `MOD_IDS`.
2. **The INI files belong to the operator.** Only the specific key a variable
   maps to is rewritten. Comments, ordering, unknown sections and keys this project
   knows nothing about survive byte for byte.

Precedence, highest first:

1. `CONANEXILES_<File>_<Section>_<Key>` (the upstream-compatible escape hatch)
2. A convenience variable (`SERVER_NAME`, `PVP_ENABLED`, …)
3. The value already in the INI file
4. The server's own defaults, applied by the game on first load

A fresh install additionally gets a minimal `ServerSettings.ini` with
`AdminPassword` and `PVPEnabled` only. The game fills in every other key with
its own defaults, so this project cannot pin you to a stale snapshot of somebody
else's gameplay values.

## Container variables

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `ADMIN_PASSWORD` | — (**required**) | 8+ chars, not a placeholder | In-game admin password |
| `SERVER_NAME` | `Conan Exiles Legacy` | 1–200 chars | Advertised server name |
| `SERVER_PASSWORD` | *(empty)* | any string | Join password; empty means open |
| `MAX_PLAYERS` | `20` | 1–200 | Player cap. Applied as `-MaxPlayers=` on the launch command; the `Engine.ini` key alone is ignored by this build (verified live) |
| `SERVER_REGION` | *(unset)* | 0–5 | Server-browser filter: 0 Europe, 1 North America, 2 Asia, 3 Australia, 4 South America, 5 Japan |
| `GAME_PORT` | `7777` | 1–65534 | Game UDP port; `GAME_PORT+1` is the pinger |
| `PINGER_PORT` | `GAME_PORT+1` | must equal `GAME_PORT+1` | Deployment guard: lets the runtime reject a published mapping that would black-hole server-list pings |
| `QUERY_PORT` | `27015` | 1–65535 | A2S/UDP query port; must differ from the game port and its neighbour |
| `PVP_ENABLED` | *(unset)* | boolean | PvP on/off |
| `DROP_ON_DEATH` | *(unset)* | boolean | Drops equipped items on death (`DropEquipmentOnDeath`) |
| `XP_MULTIPLIER` | *(unset)* | 0.01–100 | `PlayerXPRateMultiplier` |
| `HARVEST_MULTIPLIER` | *(unset)* | 0.01–100 | `HarvestAmountMultiplier` |
| `CRAFTING_MULTIPLIER` | *(unset)* | 0.01–100 | **Cost** multiplier (`CraftingCostMultiplier`); below 1 is cheaper. `CRAFTING_COST_MULTIPLIER` is accepted as an alias |
| `SERVER_PROFILE` | *(unset)* | `vanilla`/`pve-casual`/`pve-hardcore`/`pvp`/`roleplay`/`custom` | Bootstrap defaults for verified keys, seeded only where a key is missing and no explicit variable is set. See [profiles.md](profiles.md) |
| `MOD_IDS` | *(unset)* | comma-separated ids | Managed Workshop list in load order. Mutually exclusive with `MOD_COLLECTION_ID` and `MOD_LOCK_FILE` |
| `MOD_COLLECTION_ID` | *(unset)* | one collection id | Resolve a public Workshop collection; no Steam account or API key needed |
| `MOD_LOCK_FILE` | *(unset)* | path to a lockfile | Pin exact bytes: the lock's ids are used and every staged pak is verified before activation. See [mod-locks.md](mod-locks.md) |
| `MOD_UPDATE_CHECK` | `false` | boolean | Re-download Workshop items each update tick to detect mod updates |
| `MOD_CHECK_INTERVAL` | *(unset)* | 60–604800 | Independent mod poll interval in seconds; collections are compared by metadata first |
| `MOD_ALLOW_EMPTY` | `false` | boolean | Allow an empty resolved collection to clear managed mods (explicit opt-in) |
| `MOD_SKIP_UNAVAILABLE` | `false` | boolean | Activate the remaining items when one is private, removed, nested or for another app |
| `MOD_KEEP_GENERATIONS` | `2` | 1–10 | How many previous mod generations stay on disk |
| `AUTO_UPDATE` | `true` | boolean | Poll Steam for new Legacy builds |
| `UPDATE_INTERVAL` | `1800` | 60–604800 | Seconds between update checks |
| `BACKUP_ENABLED` | `true` | boolean | Scheduled world backups |
| `BACKUP_INTERVAL` | `21600` | 300–2592000 | Seconds between backups (default 6 h) |
| `BACKUP_RETENTION` | `7` | 1–365 | Archives kept in `/backups` |
| `BACKUP_COMPRESSION_LEVEL` | `9` | 1–9 | gzip level for new archives. 9 is the existing format; lower levels trade a larger archive for less CPU during a backup (see [performance.md](performance.md#gzip-level-on-a-32-mib-mixed-entropy-world)) |
| `RESTART_SCHEDULE` | *(unset)* | `HH:MM`, comma-separated | Local daily restart times; unset or empty disables scheduling |
| `RESTART_DAYS` | all | `mon`…`sun` or `1`–`7` | Weekdays for the schedule |
| `MAINTENANCE_WARN_MINUTES` | `15,5,1` | descending minutes, or empty | RCON countdown thresholds; announcements need RCON |
| `MAINTENANCE_PLAYER_POLICY` | `immediate` | `immediate`/`empty`/`defer` | What happens when players are online at the due time |
| `MAINTENANCE_MAX_DEFER_SECONDS` | `3600` | 0–604800 | Upper bound on waiting for an empty server |
| `MAINTENANCE_FORCE_AFTER_DEFER` | `false` | boolean | Allow the `empty` policy to force a restart at the deadline |
| `PUID` / `PGID` | `1000` / `1000` | 1–2³¹−1 | UID/GID the game runs as |
| `TZ` | `UTC` | IANA name | Container and log timezone |
| `RCON_ENABLED` | `false` | boolean | Enable the game's RCON plugin |
| `RCON_PASSWORD` | *(empty)* | 8+ chars, ≠ admin | RCON password; required when RCON is on |
| `RCON_PORT` | `25575` | 1–65535 | RCON TCP port |
| `DISCORD_WEBHOOK_URL` | *(unset)* | official Discord webhook URL | Opt-in event notifications; mutually exclusive with the file input |
| `DISCORD_WEBHOOK_URL_FILE` | *(unset)* | readable file path | Read the webhook URL from a mounted secret instead of the environment |
| `DISCORD_EVENTS` | all categories | comma list | Event categories to send; an empty value disables sending |
| `SHUTDOWN_TIMEOUT` | `120` | 10–900 | Seconds to wait after SIGINT before SIGTERM |
| `STOP_ESCALATION_TIMEOUT` | `20` | 5–300 | Seconds to wait after SIGTERM before SIGKILL |
| `STARTUP_TIMEOUT` | `600` | 60–3600 | Grace period for the first successful query |
| `HEALTH_INTERVAL` | `15` | 2–600 | Seconds between A2S checks |
| `UPDATE_TIMEOUT` | `3600` | 300–86400 | Seconds allowed for one SteamCMD step |
| `STEAM_TIMEOUT` | `180` | 30–1800 | Seconds allowed for Steam metadata calls |
| `STEAM_RETRIES` | `2` | 0–5 | Retries for a failed update step |
| `DISK_MIN_FREE_GB` | `10` | 1–1000 | Refuse install/update below this free space |
| `LOG_LEVEL` | `info` | `debug`/`info`/`warn`/`error` | Runtime log verbosity |
| `XVFB_ENABLED` | `true` | boolean | Keep the headless X server (needed by Wine) |
| `CONANEXILES_INSTANCENAME` | *(unset)* | `[A-Za-z0-9._-]{1,64}` | Legacy `-userdir` mode; advanced, see [migration](migration.md) |
| `SKIP_OWNERSHIP_FIX` | `false` | boolean | Do not change volume ownership (for externally managed network volumes) |
| `CRASH_BRAKE_ENABLED` | `true` | boolean | Stop automatic relaunches after a crash burst; see [Crash recovery](#crash-recovery) |
| `CRASH_BRAKE_MAX_CRASHES` | `5` | 1–1000 | Crashes inside the window that engage the brake |
| `CRASH_BRAKE_WINDOW_SECONDS` | `1800` | 60–604800 | Length of the crash-counting window |

Booleans accept `true/false`, `1/0`, `yes/no`, `on/off` in any case. Anything
else is a configuration error.

`SERVER_PASSWORD` and `RCON_PASSWORD` are taken verbatim (no trimming).
`ADMIN_PASSWORD` must differ from both, and is never written to a log.

## Optional subsystems (v1.2)

All of these are off unless enabled. None of them is required by the default
Compose stack, and none of them adds an exposed port by default.

### Remote backups

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `BACKUP_REMOTE_ENABLED` | `false` | boolean | Master switch for offsite uploads |
| `BACKUP_REMOTE_ENDPOINT` | *(unset)* | `https://host[:port]` | Required when enabled; no credentials, path, query or fragment |
| `BACKUP_REMOTE_BUCKET` | *(unset)* | S3 bucket name | Required when enabled; the runtime never creates it |
| `BACKUP_REMOTE_PREFIX` | *(unset)* | `a/b/c` | Required; must be unique to this server |
| `BACKUP_REMOTE_REGION` | `us-east-1` | region name, `auto` accepted | Signing region |
| `BACKUP_REMOTE_PATH_STYLE` | `true` | boolean | Path-style addressing (most compatible) |
| `BACKUP_REMOTE_TIMEOUT` | `30` | 5–600 | Connect/read timeout per request |
| `BACKUP_REMOTE_RETRIES` | `4` | 0–10 | Transport retries per request |
| `BACKUP_REMOTE_MAX_BACKLOG` | `20` | 1–200 | Refuse new uploads beyond this many unfinished |
| `BACKUP_REMOTE_MIN_FREE_GB` | `2` | 0–1000 | Pause uploads below this on `/backups` (`0` disables) |
| `BACKUP_REMOTE_RETENTION` | *(unset)* | 1–365 | Verified remote backups to keep; unset = never prune |
| `BACKUP_REMOTE_QUEUE_REASONS` | `scheduled,manual,pre-update` | list | Local reasons uploaded automatically |
| `BACKUP_REMOTE_ALLOW_HTTP` | `false` | boolean | Explicit opt-in for a trusted local/test endpoint |
| `BACKUP_REMOTE_CA_BUNDLE` | *(unset)* | file path | Extra CA for a private endpoint |
| `BACKUP_REMOTE_ACCESS_KEY_FILE` | *(unset)* | file path | Explicit credential; with the secret file, not the ambient key |
| `BACKUP_REMOTE_SECRET_KEY_FILE` | *(unset)* | file path | Explicit secret file |
| `BACKUP_REMOTE_SESSION_TOKEN_FILE` | *(unset)* | file path | Temporary session token file |

Credentials otherwise come from the standard AWS chain. Encrypted uploads:

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `BACKUP_ENCRYPTION_ENABLED` | `false` | boolean | Encrypt the archive before upload; fails closed |
| `BACKUP_ENCRYPTION_RECIPIENT` | *(unset)* | `age1…` | Public recipient; mutually exclusive with the file input |
| `BACKUP_ENCRYPTION_RECIPIENT_FILE` | *(unset)* | file path | Recipient read from a mounted file |
| `BACKUP_ENCRYPTION_IDENTITY_FILE` | *(unset)* | file path | Private key used only to restore |

### Metrics and resource warnings

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `METRICS_ENABLED` | `false` | boolean | Serve `GET /metrics` |
| `METRICS_BIND` | `127.0.0.1` | IP literal | Loopback by default; `0.0.0.0` only on a dedicated network |
| `METRICS_PORT` | `9109` | 1–65535 | Must differ from game, pinger, query and RCON ports |
| `METRICS_SAMPLE_INTERVAL` | `15` | 5–300 | Sampler period, seconds |
| `RESOURCE_DISK_WARN_PERCENT` | *(unset)* | 1–100 | Warn below this free percentage on `/backups` |
| `RESOURCE_MEMORY_WARN_PERCENT` | *(unset)* | 1–100 | Warn above this used percentage of the cgroup limit |
| `RESOURCE_THROTTLE_WARN_PERCENT` | *(unset)* | 1–100 | Warn above this throttled-period ratio |
| `RESOURCE_ALERT_COOLDOWN` | `3600` | 60–86400 | Minimum seconds between repeats of one warning |
| `LOG_FILE` | *(unset)* | absolute path | Optional bounded rotating log for diagnostics |

### Ports

`GAME_PORT` and `QUERY_PORT` are passed on the command line **and** written to
the INI files, so the INI and the process agree. If `GAME_PORT` is not set and an
existing `Engine.ini` already contains a different `Port`, the runtime keeps the
existing value and warns — it does not silently move a running world to another
port. Publish the ports you actually use.

The server reserves `GAME_PORT + 1` (UDP) for the server-list pinger and this
cannot be changed by configuration; publish it too.

## Crash recovery

The runtime relaunches a crashed game process with a capped exponential backoff
(15 s doubling to 5 minutes). A burst of crashes trips a **brake** that stops the
relaunches, which is what keeps a broken mod or a bad build from melting the box
at 2 a.m.

| Variable | Default | Accepted | Effect |
| --- | --- | --- | --- |
| `CRASH_BRAKE_ENABLED` | `true` | boolean | `false` clears any persisted lockout at boot and keeps retrying with bounded backoff |
| `CRASH_BRAKE_MAX_CRASHES` | `5` | 1–1000 | Crashes inside the window that engage the brake |
| `CRASH_BRAKE_WINDOW_SECONDS` | `1800` | 60–604800 | The counting window |

The brake decision is persisted (`/conanexiles/.conand/crash-state.json`) so an
external auto-healer restarting the container does not silently reset it. While
it is engaged the container **stays up** with no game process: `conand status`,
`doctor`, `diagnostics` and the container log all keep working, and the
supervisor keeps listening for the one recovery command.

```bash
docker exec -it <container> conand crash-brake reset
```

That single command:

* queues one authenticated-by-file-permissions request in the volume
  (`/conanexiles/.conand/maintenance-request.json`, mode `0600`);
* the live supervisor acknowledges it, clears the **in-memory** lockout, clears
  the persisted one and launches the verified game **once**;
* the command prints the supervisor's own outcome — `accepted: the game is
  starting`, `brake cleared; the game was already running and was not
  restarted`, or `not resumed: …` with the reason — and exits non-zero if the
  request was queued but never acknowledged.

Variants, all documented in `conand crash-brake reset --help`:

| Command | Use |
| --- | --- |
| `conand crash-brake reset` | The normal path. Live supervisor when there is one, persisted reset when there is not. |
| `conand crash-brake reset --resume` | The same thing, said out loud; useful in scripts that want the intent recorded. |
| `conand crash-brake reset --offline` | Never send a request. Use when the container is stopped, or when you want the next start to read a cleared state. |
| `conand crash-brake reset --timeout 30` | Wait longer for the acknowledgment on a slow host. |

`conand crash-brake status` reports the policy in force, the crash count, the
lock time, whether a supervisor is running, and the exact recovery command.

Notes that matter:

* **Resetting does not repair anything.** It clears the lockout and the backoff;
  it never touches the world, the active mod generation, the install or the
  backups. If the crash was a bad mod or a bad build, fix that first.
* **Turning the brake off is a policy, not a bypass.** With
  `CRASH_BRAKE_ENABLED=false` a previously persisted lockout is ignored, crash
  evidence is still recorded, and retries continue with the same bounded
  backoff. A configuration, branch, integrity or permission failure still stops
  the runtime — the brake never authorised an unsafe launch, and disabling it
  does not either.
* **A healthy server is never bounced.** `reset` on a running server clears the
  (already clear) brake and leaves the process alone.
* **Crash evidence is kept.** Each crash writes a bounded report under
  `/conanexiles/.conand/crash-reports/` (exit code and signal, startup phase,
  uptime, build, mod generation, A2S freshness, cgroup memory counters when
  readable, the last 40 game-log lines). Ten reports are retained; neither a
  reset nor disabling the brake deletes them.
* **Docker restart still works** as a fallback after a reset, for example when
  you changed environment variables that only a new container picks up. It is a
  fallback, not the recovery workflow.
* Deleting `/conanexiles/.conand/crash-state.json` is never the recommended
  path: it also throws away the record of what happened.

## INI mapping

Each convenience variable writes exactly one key. Sources: Funcom's
[dedicated server documentation](https://conanexiles.com/dedicated-servers) for
ports and file locations, the community
[server settings reference](https://conanexiles.fandom.com/wiki/Server_Configuration)
for `ServerSettings.ini` keys, and the working upstream image for the
`[OnlineSubsystemSteam]` placement used by this Legacy build. Every mapping below is covered by unit tests, and the ones marked *live* were
re-confirmed against a real Legacy server during acceptance (G3).

| Variable | File | Section | Key | Type |
| --- | --- | --- | --- | --- |
| `SERVER_NAME` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerName` | string (**live**: echoed by A2S) |
| `SERVER_PASSWORD` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerPassword` | string |
| `SERVER_REGION` | `ServerSettings.ini` | `ServerSettings` | `serverRegion` | integer 0–5 |
| `ADMIN_PASSWORD` | `ServerSettings.ini` | `ServerSettings` | `AdminPassword` | string |
| `PVP_ENABLED` | `ServerSettings.ini` | `ServerSettings` | `PVPEnabled` | `True`/`False` |
| `DROP_ON_DEATH` | `ServerSettings.ini` | `ServerSettings` | `DropEquipmentOnDeath` | `True`/`False` |
| `XP_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `PlayerXPRateMultiplier` | `%.6f` |
| `HARVEST_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `HarvestAmountMultiplier` | `%.6f` |
| `CRAFTING_MULTIPLIER` | `ServerSettings.ini` | `ServerSettings` | `CraftingCostMultiplier` | `%.6f` |
| `MAX_PLAYERS` | `Engine.ini` + launch switch | `/Script/Engine.GameSession` | `MaxPlayers` / `-MaxPlayers=` | integer (**live**: the switch is authoritative) |
| `GAME_PORT` | `Engine.ini` | `URL` | `Port` | integer |
| `PINGER_PORT` | *(none)* | — | — | deployment-only; the game always binds `GAME_PORT+1` |
| `QUERY_PORT` | `Engine.ini` | `OnlineSubsystemSteam` | `ServerQueryPort` | integer (**live**: SourceServerQueries bound the port) |
| `RCON_ENABLED` | `Game.ini` | `RconPlugin` | `RconEnabled` | `1`/`0` |
| `RCON_PASSWORD` | `Game.ini` | `RconPlugin` | `RconPassword` | string |
| `RCON_PORT` | `Game.ini` | `RconPlugin` | `RconPort` | integer |

Deliberately **not** mapped, because the correct key or semantic could not be
verified: nudity level, purge pacing, decay rates, building damage windows,
`ServerCommunity`, avatar toggles, `MaxNudity`, and the rest of the ~200
`ServerSettings.ini` keys. Use the advanced override below for those.

`DROP_ON_DEATH` covers equipped equipment only. Conan has separate keys for the
shortcut bar and the backpack; set them explicitly if you want them changed.

`CRAFTING_MULTIPLIER` is a **cost** multiplier, matching the engine key. It is
not a speed multiplier; `ItemConvertionMultiplier` (note the engine's spelling)
is the crafting-time key and is not mapped.

## Advanced overrides (upstream compatible)

Any key in a known INI file can be set with:

```
CONANEXILES_<File>_<Section>_<Key>=<value>
```

Examples:

```dotenv
CONANEXILES_ServerSettings_ServerSettings_MaxNudity=2
CONANEXILES_ServerSettings_ServerSettings_ClanMaxSize=12
CONANEXILES_Engine_/Script/Engine.GameSession_MaxPlayers=30
CONANEXILES_Game_RconPlugin_RconMaxKarma=60
CONANEXILES_Engine_Core.Log_LogStreaming=Warning
```

Rules:

- `<File>` must be one of the INI names this image manages (`Engine`, `Game`,
  `ServerSettings`, `GameUserSettings`, `Scalability`, `Input`, `DeviceProfiles`,
  `Hardware`, `GameplayTags`, `GraniteCooked`, `GraniteCookedMod`,
  `CharacterLOD`, `Compat`, `EditorPerProjectUserSettings`, `Lightmass`).
  Anything else is ignored with a warning instead of creating an INI the game
  will never read.
- Sections cannot contain an underscore (the file/section separator), keys can.
- Values are written verbatim; newlines are rejected.
- These win over convenience variables.
- They cannot contradict `ADMIN_PASSWORD` or `RCON_PASSWORD`. Setting
  `…_AdminPassword` to a different value is a configuration error, not a silent
  override.
- They are **not** interpreted as shell code, ever.

## Mod sources

Exactly one source of truth may be set:

| `MOD_IDS` | `MOD_COLLECTION_ID` | Result |
| --- | --- | --- |
| unset | unset | preserve the existing `modlist.txt` (manual mode) |
| set, including empty | unset | exact v1.0 behaviour: managed list; empty means managed-empty |
| unset | set and non-empty | resolve the collection on every start |
| unset | present but empty | treated as unset, with a warning; nothing is removed |
| set, including empty | set and non-empty | configuration error |

`CONANEXILES_MODS` is still accepted as the legacy alias for `MOD_IDS` when
`MOD_IDS` itself is unset. When both are present, `MOD_IDS` wins and a warning
is logged.

A collection is resolved through the official Steam Web API
(`ISteamRemoteStorage/GetCollectionDetails` + `GetPublishedFileDetails`). No
Steam account or API key is required for public items. Order is the author's
`sortorder`, with API order as a stable tie-break; it is never sorted by id,
title or popularity. Nested collections are rejected rather than flattened.

An item that is private, removed, belongs to another app, or is a nested
collection is a **skipped** item. With the default `MOD_SKIP_UNAVAILABLE=false`
the whole activation fails and the previous generation keeps running. An empty
collection is refused unless `MOD_ALLOW_EMPTY=true`. A transient Steam failure
never clears the active set.

`conand mods collection <id>` previews a collection without touching the live
world; `--json` is machine-readable and `--offline` uses the last validated
cache. See [mods.md](mods.md).

## Maintenance scheduling

`RESTART_SCHEDULE` uses the configured IANA `TZ`. `04:30` means 04:30 local
time, not 04:30 UTC and not "four hours from now".

* A nonexistent local time (spring forward) is skipped for that day.
* An ambiguous local time (fall back) runs at the first occurrence, once.
* A slot that passed while the container was not running is recorded as missed
  and is **not** replayed; a restart never triggers an immediate catch-up.
* Scheduled restarts reuse the installed build and mod generations. They only
  run SteamCMD when a game-update reason was merged into the same plan.

`MAINTENANCE_PLAYER_POLICY`:

| Value | Behaviour |
| --- | --- |
| `immediate` | restart at the due time even with players online (the v1.0 update behaviour) |
| `empty` | wait for an empty server up to `MAINTENANCE_MAX_DEFER_SECONDS`; then requeue once, and skip unless `MAINTENANCE_FORCE_AFTER_DEFER=true` |
| `defer` | postpone to the next scheduled slot when players are online; never force a restart |

An unknown or stale player count is treated as **unknown**, never as zero.

`conand status` and `conand maintenance status` expose the plan, its reasons,
the next slot and the last result. `conand maintenance request` asks the running
daemon for one immediate restart and `conand maintenance cancel` cancels a
countdown; both use a service-user-owned request file under
`/conanexiles/.conand/`, never a network endpoint. See
[automation.md](automation.md).

## Discord notifications

Notifications are off unless `DISCORD_WEBHOOK_URL` or
`DISCORD_WEBHOOK_URL_FILE` is set. Only official Discord hosts are accepted
(`discord.com`, `discordapp.com`, `canary.discord.com`, `ptb.discord.com`),
HTTPS only, no redirects, no query string. The URL is a credential: it is never
logged and `conand status` shows only the destination host.

`DISCORD_EVENTS` filters categories: `ready`, `maintenance`, `countdown`,
`update`, `mods`, `backup`, `restore`, `crash`, `stopped`, or `all`. Events are
queued and bounded; a full queue drops events instead of blocking a restart, a
backup or a shutdown. `conand notify test --yes` sends exactly one manual test
message. See [notifications.md](notifications.md).

## Validation examples

```text
$ conand config
configuration error: invalid configuration:
  - MAX_PLAYERS must be between 1 and 200, got 0
  - QUERY_PORT must not be GAME_PORT+1: that UDP port is the server-list pinger
hint: see docs/configuration.md for the supported variables
```

The container exits with code 78 (`EX_CONFIG`) so an orchestrator can tell a
configuration problem from a crash.

## What is never logged

Values are logged only for keys the runtime considers non-secret. Anything whose
name contains `password`, `secret`, `token` or `key` is printed as `***`. RCON
passwords are not passed on a command line (they would show in `ps` and in
`docker inspect`); the CLI reads them from the environment.
