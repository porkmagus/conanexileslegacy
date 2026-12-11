# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions follow SemVer.

## Unreleased — 1.0.0

Release candidate on `main` (the branch was renamed from `master` and the project
left its upstream fork on 2026-12-11). Acceptance gates G1–G3 and G5–G9 were
verified against the real Legacy depot (build `24269196`) on a native AMD64 host.
G2's character-creation/reconnect step, G5's modded client join and G4's public
listing are still open; G4 was waived for the merge only. The image is **not**
published and carries no tag. See `docs/release-checklist.md`.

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
