# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions follow SemVer.

## Unreleased — 1.1.0

Release target **1.1.0**, candidate **1.1.0-rc.1**. This entry covers the whole
milestone: Workshop collections, mod diagnostics, one maintenance scheduler,
optional Discord notifications, and a redesigned landing page. The v1.0 runtime
is unchanged in behaviour when none of the new options are set.

Nothing here is published yet: the registry carries `latest`, `1.0.0` and
`1.0.0-rc.1`, all the same digest, and none of them contains this v1.1 runtime.
Publishing the candidate and promoting it are owner-controlled steps in the
[release runbook](docs/release-runbook.md).

### Added

- **Workshop collections.** `MOD_COLLECTION_ID` resolves one public collection
  through the official Steam Web API (`GetCollectionDetails` +
  `GetPublishedFileDetails`), with no Steam account and no API key. Author
  `sortorder` is preserved (gaps included), duplicates are removed first-wins,
  and nested collections, wrong-app items and unavailable items are explicit
  statuses instead of silent skips. Bounded responses, timeouts, retries,
  backoff and no redirects.
- **Explicit destructive-change policy.** `MOD_ALLOW_EMPTY` and
  `MOD_SKIP_UNAVAILABLE` are required before a collection can clear the active
  set or drop an unusable item. A transient failure never clears it.
- **Collection preview and cache.** `conand mods collection <id>` (human and
  `--json`, plus `--offline`) lists every child and the exact `MOD_IDS`
  equivalent. The last validated resolution is cached atomically and is never
  used to authorise an activation by itself.
- **Deterministic mod change plans.** Staged SHA-256 values are compared with the
  active generation and classified as added, removed, changed, reordered,
  unchanged or unavailable. `conand mods plan` stages without activating.
- **Per-item retries.** A single deleted/private item no longer restarts the
  download of the whole list; failures are reported per id.
- **Mod diagnostics.** `conand mods status [--json] [--verify] [--online]`
  reports mode, source, generation, load order, per-mod files/bytes/hash state,
  missing paks, wrong app and the last operation's error. Read-only: no locks,
  no live-world changes.
- **Independent mod polling.** `MOD_CHECK_INTERVAL` polls mods separately from
  `UPDATE_INTERVAL`. Collections are compared by metadata first (two small API
  calls) and only re-downloaded when they changed; content hashes remain the
  authority.
- **Scheduled restarts.** `RESTART_SCHEDULE` / `RESTART_DAYS` use the configured
  IANA `TZ`. DST rules: nonexistent local times are skipped, ambiguous times run
  once, missed slots are never replayed after a restart, and a suspended host
  does not execute a late slot.
- **Player-aware maintenance.** `MAINTENANCE_PLAYER_POLICY=immediate|empty|defer`,
  `MAINTENANCE_MAX_DEFER_SECONDS` and `MAINTENANCE_FORCE_AFTER_DEFER`. An unknown
  or stale A2S count is never treated as empty. One plan coalesces scheduled
  restarts, game updates, mod changes and manual requests into a single stop.
- **Countdown and manual control.** `MAINTENANCE_WARN_MINUTES` announces each
  threshold once over RCON when it is configured. `conand maintenance status`,
  `request` and `cancel` use a service-user-owned request file, request ids and
  idempotent consumption; there is no network admin endpoint.
- **Additive status keys.** `conand status` now reports `maintenance`,
  `next_restart`, `next_restart_local`, `mods_state` and `notify` without
  changing existing keys.
- **Optional Discord notifications.** `DISCORD_WEBHOOK_URL` or
  `DISCORD_WEBHOOK_URL_FILE`, `DISCORD_EVENTS` categories, official-host
  allowlist, HTTPS only, no redirects, no mentions, secret redaction, bounded
  queue, 429/5xx retry with capped `Retry-After`, permanent 4xx drop, and a
  bounded shutdown. `conand notify status` / `test [--yes]`.
- **New landing page and original artwork.** Rewritten README with a
  paste-ready Portainer stack, one-command Compose path, feature grid,
  configuration table, single-source Compose embedding and original SVG artwork
  (hero, emblem, feature icons, architecture diagram) plus a 1280×640 social
  preview rendered locally.
- **Tests.** 108 new unit tests: collection ordering/caching/HTTP failures, DST
  and missed slots, plan coalescing, deferral/force/requeue, unknown player
  counts, countdown thresholds, notification retries/redaction/saturation,
  mod plans, diagnostics and the new CLI. Integration suite extended for the new
  read-only commands and configuration errors.

### Changed

- Runtime version is `1.1.0`; the state file schema is version 2 (additive,
  backward compatible — v1.0 state files are read with defaults).
- Mod generation materialisation takes an explicit staging directory instead of
  globbing for it, and writes `mods-state.json` after every managed operation.
- The scheduled-update path now creates a maintenance plan instead of stopping
  the game inline. With the default `immediate` policy the observable behaviour
  for existing deployments is unchanged.
- A scheduled plan absorbs a game update detected inside its warning window, so
  one restart performs both operations.

### Fixed

- `next_threshold` now selects the most urgent threshold instead of the first
  descending one, so a late wakeup announces "1 minute" rather than "15".
- A first start with no schedule state no longer reports eight days of "missed"
  restarts; missed slots require a known previous handling time.
- The maintenance plan state is persisted on every transition instead of waiting
  for the five-second status sample, so `conand status` never shows a stale plan.
- Entrypoint setup logs go to stderr, so `docker run <image> conand … --json`
  produces parseable stdout instead of mixing progress lines into the JSON.

### Known limitations

- No public metadata field distinguishes Legacy from Enhanced mods; both use app
  440900. Download success is not a compatibility verdict.
- A collection's `sortorder` is author-defined and can change; pin `MOD_IDS` when
  the order must be immutable.
- `RESTART_SCHEDULE` has one time list for all selected days.
- Discord is the only notification transport. There is no bot and no inbound
  command surface.
- The README describes the features on `main`; the published image is still
  `1.0.0` until the owner publishes and promotes `1.1.0-rc.1`.

## 1.0.0 — 2026-12-11

First stable image, promoted byte-for-byte from `1.0.0-rc.1`. `latest`, `1.0.0`
and `1.0.0-rc.1` resolve to the same digest
(`sha256:026512653b34bf07b99a21147756e116df00659ffb0ff78670270d58061658c3`). No
GitHub Release or git tag was created yet. The notes below describe the 1.0
runtime.

Release candidate on `main` (the branch was renamed from `master` and the project
left its upstream fork on 2026-12-11). Acceptance gates G1–G3 and G5–G9 were
verified against the real Legacy depot (build `24269196`) on a native AMD64 host.
G2's character-creation/reconnect step, G5's modded client join and G4's public
listing are still open; G4 was waived for the merge only. See
`docs/release-checklist.md`.

### Added

- Prebuilt-first deployment: `docker-compose.yml` pulls the published image and
  `docker-compose.build.yml` is the build overlay; a paste-ready Portainer stack
  with no `env_file` and a hard failure when `ADMIN_PASSWORD` is missing.
- `PINGER_PORT` validation: the runtime refuses to start unless it equals
  `GAME_PORT+1`, so a custom game port cannot silently black-hole pings.
- `tools/check_compose.sh`, `tools/check_docs.py`, `tools/check_workflows.py` and
  `tools/release-dry-run.sh`: deployment, documentation, workflow and
  release-promotion checks that run in CI.
- Issue templates (bug, install help, feature), a release-notes template and a
  release runbook.
- Single lifecycle owner (`conand`) replacing supervisor + Redis: state machine,
  process supervision, bounded shutdown escalation, crash backoff and crash-loop
  protection.
- Real health checking: `conand healthcheck` exits healthy only when the game's
  A2S query port answers (or during planned maintenance), not when a Wine process
  merely exists.
- Installed-build verification for the Legacy branch: build id, manifest, branch
  marker and shipping executable must agree before launch; no public/Enhanced
  fallback.
- Update journal with interrupted-update recovery: verify and continue, or fail
  closed with instructions. No unverified install is ever launched.
- Atomic Workshop mod generations with per-pak hashes, preserved previous
  generation, managed-empty vs preserve semantics, and deterministic nested-pak
  discovery.
- SQLite-snapshot backups (WAL-safe), checksummed archives with manifests,
  retention, disk-space checks, and an offline restore with mandatory pre-restore
  safety copy, path-traversal protection and post-restore integrity checks.
- Configuration contract (`SERVER_NAME`, `SERVER_PASSWORD`, `ADMIN_PASSWORD`,
  `MAX_PLAYERS`, `SERVER_REGION`, `GAME_PORT`, `QUERY_PORT`, `PVP_ENABLED`,
  `DROP_ON_DEATH`, `XP_MULTIPLIER`, `HARVEST_MULTIPLIER`, `CRAFTING_MULTIPLIER`,
  `MOD_IDS`, `AUTO_UPDATE`, `UPDATE_INTERVAL`, `BACKUP_ENABLED`,
  `BACKUP_INTERVAL`, `BACKUP_RETENTION`, `PUID`, `PGID`, `TZ`, optional RCON)
  with validation, presence semantics and explicit precedence.
- Non-root game execution with PUID/PGID mapping, one-time narrow ownership
  adoption, capability drop, and a clear failure when the volume is not writable.
- 135 unit tests and a container integration suite (fake SteamCMD, fake game,
  protocol-faithful RCON server, real UDP A2S responder), plus CI on native
  `linux/amd64` runners, ShellCheck, Compose validation, advisory vulnerability
  scanning, and a gated publish workflow with provenance/SBOM.
- Compose examples: local build, Portainer stack (image pending), bind mounts,
  modded, two independent servers; upstream multi-instance and Podman files moved
  to `examples/unsupported/`.
- Documentation set: configuration reference with INI mapping table, mods,
  backups/restore, migration, troubleshooting, security, architecture, release
  checklist.

### Changed

- Shutdown is driven by SIGINT to the game's process group (the Ctrl+C path),
  followed by SIGTERM and SIGKILL, with save evidence checked against the world
  database.
- `TZ` is applied to the container clock and the game environment; locale is
  UTF-8.
- First install seeds a minimal `ServerSettings.ini` instead of a full snapshot of
  somebody else's defaults; the game fills in the rest.
- Logging is timestamped ISO-8601 with levels; secret-looking values are redacted.
- MySQL-era leftovers, crudini and python3-rcon were dropped in favour of
  in-process implementations.

### Removed

- Redis, the master/slave controller and `CONANEXILES_MASTERSERVER`.
- supervisor and its program definitions.
- x11vnc and the passwordless VNC endpoint.
- `CONANEXILES_PORT` / `CONANEXILES_QUERYPORT` / `CONANEXILES_CMDSWITCHES`
  (replaced by validated settings).

### Changed

- Repository, branch, image and OCI labels moved to `porkmagus/conanexileslegacy`
  on `main`. Historical evidence keeps the old names and says so.
- Release automation split into `Release candidate` (build once, record digest)
  and `Promote release` (retag that digest, optionally `latest`). The old workflow
  rebuilt before promoting, so `latest` could point at an untested image.
- Workflow inputs are passed through `env:` rather than interpolated into shell.

### Fixed

- **RCON works against the real plugin.** Conan replies to `SERVERDATA_AUTH` with
  id 0 and the body `Authenticated.`, and answers commands as type 2 using the
  auth id; the client expected an echoed id and type 0, so a working session
  looked like a timeout.
- **`MAX_PLAYERS` is actually applied.** `[/Script/Engine.GameSession] MaxPlayers`
  in `Engine.ini` is parsed but not honoured by this build; `-MaxPlayers=` on the
  launch command is authoritative and is now passed when the variable is set.
- **Operator CLI commands run as the service user.** `docker compose exec` starts
  as root, so a backup was root-owned and the restore path (running as PUID)
  could not read its own sidecar; the CLI now drops to PUID/PGID first, and an
  unreadable archive raises a `BackupError` with a hint instead of a traceback.
- `app_info_print` parsing no longer greps for the first `buildid` in the output;
  it parses the KeyValues tree and fails on a missing branch or malformed value.
- Backup filenames no longer collide: each archive is unique and never replaces a
  previous one.
- Manual mod configuration is no longer overwritten when `MOD_IDS` is unset.
- UTF-8 locale and timezone handling in the game environment.
