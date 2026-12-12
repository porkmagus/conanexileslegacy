# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions follow SemVer.

## Unreleased

### Startup progress, one-command crash recovery, one-file deployment

A follow-up pass on top of the speed/stability work above: live startup
progress, a crash brake that is configuration and recoverable with one command,
and a deployment file that is the whole contract. The evidence record, gate
statuses (`U1`–`U16`) and what could not be run on the dev host are in
[docs/development/startup-hardening-evidence.md](docs/development/startup-hardening-evidence.md);
the observable behaviour changes are listed in
[docs/compatibility.md](docs/compatibility.md).

**Added**

- **Live steam/log progress.** `[STARTUP 1/6] … [6/6] Ready`, per-item
  `[WORKSHOP 12/49]`, `[STEAM]` transfer counters and a `[HEARTBEAT]` every ~12 s
  of silence. SteamCMD output is streamed instead of captured at exit; byte
  counts and percentages appear only when SteamCMD printed the counters behind
  them, and `batch running` is reported when the transfer cannot be attributed.
- **`CRASH_BRAKE_ENABLED` / `CRASH_BRAKE_MAX_CRASHES` / `CRASH_BRAKE_WINDOW_SECONDS`**
  in the canonical Compose file and the configuration reference. Defaults
  reproduce the previous 5-crashes/30-minutes policy exactly.
- **`conand crash-brake reset` now recovers a live supervisor.** One request
  through the existing `0600` request file; the supervisor acknowledges it,
  clears the in-memory *and* persisted lock and resumes the verified game once.
  `--offline` keeps the old file-only behaviour; `--timeout` bounds the wait.
  The command reports the supervisor's outcome and exits non-zero when the
  request was only queued — it never claims a restart it did not cause.
- **Bounded crash reports** under `/conanexiles/.conand/crash-reports/` (exit
  code and signal, startup phase, uptime, build, generation, A2S freshness,
  cgroup memory counters when readable, last 40 game-log lines). Ten kept;
  preserved across resets and across disabling the brake.
- **A bounded game-log classifier** that groups `Couldn't find file for package`
  events per `/Game/Mods/<name>/` namespace with counts and small samples, and
  reports real fatal markers separately. The originals are still printed.
- **One canonical `docker-compose.yml`** listing every supported setting,
  requiring no `.env`, with a required `ADMIN_PASSWORD` interpolation. New
  `tools/check_compose_settings.py` (run in CI and from `check_compose.sh`) fails
  the build if a setting disappears, a presence-sensitive setting becomes
  active, the password stops being required, or a private port gets published.
- Additive status fields: `startup`, `brake`, `game_log`, `last_game_pid`,
  `last_exit_code`, `last_exit_signal`, `last_exit_at`.

**Fixed**

- **A braked runtime exited instead of waiting.** The container died, an
  auto-healer restarted it, and the new process read the same persisted lock and
  died again — with no supervisor left to answer a reset. It now stays up in
  `degraded` with no game process.
- **`conand crash-brake reset` could not reach a running supervisor.** It only
  rewrote the state file, so the in-memory lockout survived until the container
  was recreated. It now delivers a request and waits for the acknowledgment.
- **A dead game process looked live.** `game_pid` was never cleared, so a crashed
  server still reported a PID (the incident showed `game_pid 2266` with no child).
  The live field is now cleared on exit and the identity moves to `last_game_pid`.
- **A stop request during a first install waited for SteamCMD to finish.**
  `SteamCMD` runs now poll a stop callback, SIGTERM the process group and
  escalate, so a `docker stop` is honoured during a 40-minute download instead of
  after it. The interruption is reported as a clean stop, not a crash.
- **Long SteamCMD output could be truncated silently.** Capture is bounded and
  truncation is explicit; `app_info` now fails closed on a truncated reply
  instead of parsing partial metadata as "no build id".

**Changed**

- Crash-brake policy is read from `Settings` and shared by the daemon and the
  CLI; the daemon no longer owns a second copy of the constants.
- Crash-state file schema 1 → 2 (additive: `history`, `resets`,
  `last_reset_at`, policy echo). Schema 1 files load unchanged.
- Every recovery message, error hint and doc now points at
  `conand crash-brake reset` instead of deleting `crash-state.json`.
- CI lints `tools/` as well as `src/` and `tests/`, and runs the Compose settings
  contract check.

The speed/stability/efficiency pass: five workstreams integrated on
`feat/speed-stability-pass` — supervisor/worker robustness, workshop integrity
and startup efficiency, backup/remote/retention integrity, observability, and a
benchmark schema plus soak instrument — plus a build/dependency audit (Agent F,
§9 of the evidence log). Everything below is backed by new unit tests (512 →
614 green on Python 3.12 and 3.14, 617 with Agent F's three). The evidence
record, gate statuses and measured numbers are in
[docs/development/speed-stability-evidence.md](docs/development/speed-stability-evidence.md);
the one observable behaviour change is flagged in
[docs/compatibility.md](docs/compatibility.md).

### Fixed

- **Planned stops no longer count as crashes.** A runtime-requested maintenance
  stop was charged to the persisted crash brake (five failed runs could lock it
  against the operator's own restarts) and the intended recovery relaunch was
  dead code. Planned exits are consumed exactly once; only genuine unexpected
  exits feed the brake.
- **Crash recovery refuses to relaunch an unverified install** ("install is not
  verified; not restarting") instead of crash-backoff relaunching a
  half-updated depot.
- **A background job escaping as `SystemExit`** (or any other non-`Exception`)
  no longer wedges the worker forever: completion bookkeeping runs in a
  `finally` and the escape is reported as a failed job.
- **No silent staging leaks.** Evicted or dropped background results are logged
  and release their prepared-mod staging copy; results pending at shutdown are
  drained and released exactly once.
- **`wait_idle` now means "result published"**, and a repeated
  `stop()`/`start()` cycle no longer swallows the next submitted job.
- **Shutdown reports unconfirmed saves honestly**: when the last stop did not
  confirm a world save the notification carries the warning variant instead of
  "The world was saved and confirmed." (exit code unchanged).
- **Mod generations never reuse bytes without content proof.** A same-size
  modified pak, a symlink target or torn bytes from an interrupted run is
  replaced or refused (SHA-256 proof on every reuse, TOCTOU-safe hashing), no
  mutable staging inode is ever hardlinked into an active or locked generation,
  and symlinked `.pak` entries are never enumerated. Disk pressure mid-copy
  keeps the previous generation with a clean error.
- **Backup finalisation is atomic.** An ENOSPC or fsync failure can no longer
  publish an archive without its sidecar or leave half-finalized backups, and
  every I/O error surfaces as a proper backup error instead of a raw traceback.
- **An interrupted restore cannot mix old and new world files**: every file is
  staged before the first swap, and extraction is now a single streaming pass
  (measured 0.37 s → 0.15 s on a 537 MB archive, dev-host comparative numbers).
- **Remote retention keeps the last restorable backups**: the keep budget counts
  only complete backups, orphan manifests are cleaned at any age, and incomplete
  entries can no longer displace restorable ones.
- **Remote queue failure paths no longer strand or mis-file operations:**
  journal timeouts are retryable, failure recording is best-effort, killed
  transfers complete after restart, read-only views never quarantine a corrupt
  journal, and a dropped remote download leaves no partial file behind.
- **`/metrics` survives a maintenance plan** (the whole endpoint returned 500
  while a plan was pending or active) and reads the state file once per scrape
  instead of twice.

### Changed

- **`players`/`max_players` are `null` while the A2S query fails** instead of
  showing the last known count as current — the one observable behaviour change
  with no opt-out. Chart gaps, not frozen lines.
- **A warm (no-op) mod sync costs 2N hashes and one write** (was N hashes and
  three writes): reuse is proven against freshly staged digests, and
  `manifest.json`/`modlist.txt` are rewritten only when content changed.
- **Retention keep-budget semantics**: only complete backups (archive +
  manifest) fill the keep budget; mismatched archives are left untouched.
- **Backup I/O errors are `BackupIOError(BackupError, OSError)`** — a
  `ConanError` for the CLI and an `OSError` for callers matching errno
  semantics.
- **Streamed extraction** normalises scratch-tree members to 0o640 (installed
  files were always 0o640); archives with the older manifest-first member order
  still restore.
- **A near-full disk refuses a backup earlier**: a post-staging reserve check
  rejects the certain-ENOSPC case instead of failing mid-gzip.
- **Soak tooling**: unparseable tail lines are skipped and counted
  (`unreadable_lines`) instead of aborting a summary, and a broken teardown
  fails the run (exit 2; invalid plan/input exits 3).

### Added

- **`BACKUP_LOW_PRIORITY`** (opt-in, default `false`): runs the external `age`
  encrypt/decrypt helper under `nice`/`ionice` where available. The runtime is
  never reniced (priority would be inherited by the game child); whole-service
  deprioritisation is documented as cgroup `CPUWeight`/`IOWeight`.
- **Machine-readable benchmark reports** (`tools/bench-schema.json`): pinned
  provenance/host/workload blocks, per-series summaries with a justified
  percentile policy (p95 only at ≥ 20 samples, p99 only at ≥ 100, keys absent
  otherwise) and baseline-comparison verdicts via `tools/bench.py --baseline`,
  `--cache-state` and `--validate-report`.
- **Soak reports and an owner runbook** (`tools/soak.py`): ready fractions
  excluding and including declared planned downtime, crash/memory/cycle/teardown
  fields, `--teardown-cmd`, `--record-event`, `--report-out` and
  `--emit-runbook`.
- **Reproducible backup-pipeline benchmark** (`tools/bench_backup.py`).
- **Engine/Wine research record** with tick-rate and variant-qualification
  measurement protocols (`docs/development/engine-wine-research.md`).
- **On-demand comparative image scans** (`.github/workflows/scan-compare.yml`,
  dispatch-only and non-blocking): Trivy scans of any two published image refs
  with a new/fixed-CVE diff in the run summary plus one pip-audit; nothing is
  built, pushed or gated. `wine-variants.yml` lost its stale branch trigger and
  now reaches shell only through `env:` values.

### Security

- **All 31 code-scanning alerts are dispositioned** (29 fixed on 2026-12-12 —
  22 by the Dockerfile's `apt-get upgrade` build, 7 by the pebble removal — and
  2 dismissed `won't fix` with evidence; see
  [the evidence log](docs/development/speed-stability-evidence.md) §9). All
  eight `src/requirements.txt` pins are current and every `--hash` matches the
  published wheel.

## 1.3.0 — Unreleased

Modern runtime, portability and operational maturity. Nothing in the default
Compose stack changes: no new required variable, port, service or external
dependency, and every feature below is opt-in. The image moves to Ubuntu 26.04
LTS with a hash-locked venv and a newer stable Wine; the game install, world
volumes and CLI contracts are unchanged.

### Added

- **Portable server bundles and migration.** `conand migrate inspect|plan|import`
  reads a `Saved` tree from this image, the Windows Dedicated Server Launcher,
  LinuxGSM, a Pterodactyl-style volume or an arbitrary nested export; `conand server
  export|inspect|import` produces a versioned bundle with a per-file SHA-256
  manifest. Imports are transactional: a pre-import safety archive, a journal, a
  staged `PRAGMA quick_check`, and a rollback that restores the previous world.
  Secret-free by default; secrets only in an age-encrypted bundle. Archive guards
  reject traversal, links, devices, case collisions, duplicate members, member
  floods, bombs and oversized trees.
- **Reproducible modpacks.** `conand mods lock|export|compare|import|rollback`
  and a versioned lockfile (ordered ids, pak names, sizes, SHA-256, generation,
  build, provenance). `MOD_LOCK_FILE` pins exact bytes: every staged pak is
  verified before activation, and a mismatch keeps the previous generation
  instead of silently unlocking. Locked generations survive pruning and storage
  cleanup.
- **Configuration profiles and UX.** `SERVER_PROFILE` (vanilla, pve-casual,
  pve-hardcore, pvp, roleplay, custom) seeds only verified keys and only where
  the administrator has not set one; `conand profile list|show|plan|apply`,
  `conand config validate`, `conand config diff` (masked, exit codes) and
  `conand config wizard` (interactive or `--answers`, validates before writing,
  refuses to overwrite).
- **Player administration and repair.** `conand admin players|broadcast|kick|ban|
  whitelist` over the private RCON endpoint with validated identifiers and
  single-line messages; `conand repair inspect|plan|apply` classifies install,
  marker, journal, mod, prefix and storage problems and applies only bounded,
  fail-closed steps, always behind a pre-repair backup.
- **Recovery drill.** `conand recovery drill` downloads a remote backup into a
  private directory, decrypts it, verifies the manifest and runs `PRAGMA
  quick_check`, then deletes the copy. It never touches the active world and does
  not claim a game boot.
- **Measurement harnesses.** `tools/bench.py` (synthetic backup/restore/mod-lock
  phases with median/range and machine metadata) and `tools/soak.py`
  (JSONL sampling, readiness fraction, player statistics).

### Changed

- **Ubuntu 26.04 LTS** base, pinned by digest, with a reproducible 24.04 control
  build through `--build-arg UBUNTU_IMAGE=ubuntu:24.04`.
- **Wine 10** (Ubuntu 26.04 stable) replaces Wine 9; `wine32:i386`,
  `lib32gcc-s1` and `lib32stdc++6` are kept because SteamCMD still needs them.
  WineHQ 11 is documented as an evaluated, not-yet-qualified alternative.
- **Python 3.14** in a root-owned `/opt/conand/venv`; `--break-system-packages`
  and runtime pip are gone. Dependencies install with `--require-hashes
  --only-binary=:all:` and no build toolchain reaches the final image.
- **Dependabot** watches base image, pip and actions weekly.
- CI records a runtime inventory for the candidate and the 24.04 control.

### Performance

- Steam build checks, Workshop change checks and scheduled backups now run on a
  single-flight background worker. The supervision loop keeps answering health,
  crash, countdown and shutdown work while they run; the worker never changes
  lifecycle state.
- A changed manual mod set is downloaded and hashed **once**: the check retains
  the prepared candidate and maintenance activates those bytes, instead of
  staging the same pack twice.
- New optional `BACKUP_COMPRESSION_LEVEL` (1–9, default 9). On a 32 MiB
  mixed-entropy fixture, level 1 used 18.6% less CPU for 0.4% more bytes; the
  default is unchanged because the tradeoff is data-dependent.
- `conand status --json` reports `loop_lag` and `worker` (additive fields), and
  optional Compose profiles for dedicated, shared and constrained hosts live in
  `examples/resource-profiles/`.

### Verification

- 491 unit tests (78 feature tests + 3 tool tests), `ruff`, `compileall`,
  docs/compose/workflow checks and shellcheck pass locally; CI runs the suite on
  Python 3.12 and 3.14.
- Native image build, container suite, real-S3 drill and a native client remain
  gates; see `docs/development/v1.3-evidence.md` for exactly what was and was not
  observed.

## 1.2.0 — 2026-12-12

Disaster recovery, observability and advanced administration. The v1.1 runtime is
unchanged when none of the new variables are set: every feature below is opt-in,
and the default Compose stack has the same service, ports and variables as
before. Promoted by the owner from `1.2.0-rc.1`:
`ghcr.io/porkmagus/conanexileslegacy:1.2.0` and `:latest` both resolve to
`sha256:450d4e3b90dbb8241aaf197c4ee0b549ecf4ab55e0d67a197c352e2e1d54945f`
(promotion run 48914575108). Native client acceptance is not recorded here.

### Added

- **Encrypted offsite backups.** Optional S3-compatible storage
  (`BACKUP_REMOTE_*`) extends the existing `BackupManager`: only a finalized,
  locally verified archive is uploaded; the completion manifest is written last;
  conditional writes make identical retries idempotent and different bytes under
  the same key a hard failure; own SHA-256 metadata is used instead of ETags;
  multipart uploads are aborted on failure. Tested against a real local
  S3-compatible service in CI (`adobe/s3mock`, pinned).
- **Durable upload queue.** A flock'd JSON journal on the data volume, with
  backlog bounds, exponential backoff with jitter, restart reconciliation,
  cross-process transfer locking, disk-pressure pausing, and local retention
  protecting archives that are still pending.
- **Client-side encryption.** Optional `age` encryption before upload
  (`BACKUP_ENCRYPTION_*`), recipient/public-key and restore-identity separation,
  plaintext checksum verification after decryption, and fail-closed behaviour:
  plaintext is never uploaded when encryption is configured but unusable.
- **Remote retention.** Opt-in, manifest-driven, prefix-scoped, dry-run by
  default. Protects the newest N verified backups and in-flight uploads, refuses
  to delete unknown objects, and deletes the archive before its manifest.
- **Remote restore and recovery planning.** `conand recovery plan`,
  `conand backups remote list|verify|sync|prune|restore`. Restore downloads to a
  bounded private directory, verifies ciphertext and plaintext checksums,
  reuses the existing member validation/SQLite check/pre-restore safety archive,
  rehydrates managed Workshop mods, and can install the Legacy depot with an
  explicit `--install` for a clean-volume recovery.
- **Read-only metrics.** An optional sampler plus `GET /metrics`
  (`METRICS_*`), disabled and loopback-bound by default. Covers runtime state,
  A2S freshness, players (omitted when unknown, never fabricated), crashes,
  maintenance, mods, local and remote backups, disk, process, cgroup v1/v2, PSI
  and sample freshness. No player names, IDs, IPs, paths or secrets.
- **Resource warnings.** Opt-in disk/memory/throttling thresholds with
  hysteresis and cooldown. They log, notify and expose a metric; they never kill
  or restart anything.
- **`conand doctor`.** Structured pass/warn/fail/unknown/n/a checks with stable
  exit codes and a JSON schema. Offline by default; `--online` adds bounded A2S
  and loopback metric probes.
- **`conand diagnostics export`.** A redacted, allowlisted, size-bounded support
  bundle with per-file checksums; refuses to overwrite; never includes `.env`,
  raw INI, the world database, webhook URLs, passwords, keys or player data.
  `--include-logs` optionally adds a redacted runtime log (`LOG_FILE`).
- **Storage reporting and cleanup.** `conand storage status` and
  `conand storage cleanup [--dry-run|--yes]`, limited to stale staging, inactive
  generations beyond the keep count and abandoned work directories.
- **Persisted crash brake.** The 30-minute crash window and brake decision now
  survive an external auto-healer restart; `conand crash-brake status|reset`
  inspects and clears it, and the next start refuses to launch while it is
  engaged.
- **Additive status keys.** `query_port`, `health_latency`, `last_backup_*` and
  `remote` are added to the state file; existing keys are unchanged.
- **New notification categories.** `remote` and `resource`.

### Changed

- `backup_id` (`YYYYMMDDTHHMMSSZ-<payload-hash prefix>`) is added to the local
  archive manifest. It is derived on read for v1.0/v1.1 archives.
- The Docker image now installs `age`, `python3-pip` and hash-locked Python
  dependencies from `src/requirements.txt` (`boto3`, `prometheus-client`).
  Expected growth is about 35–40 MB; measured in the image build gate.
- CI gains a pinned local S3-compatible integration job, an `age` install for
  the unit job, and an image check that the runtime dependencies are importable.

### Fixed

- `conand status` now reports the effective query port from the state file
  instead of assuming `27015` for the live A2S query.
- Remote upload backlog and local retention can no longer delete an archive
  before it was uploaded.

### Security

- No new inbound administrative command surface, no unauthenticated write
  endpoint, and no extra published port in the default stack.
- Remote credentials never appear in argv, logs, diagnostics, status output or
  object keys; `_FILE` inputs are read into the client session, not exported.
- Restore still refuses to run while the lifecycle lock is held and always
  writes a pre-restore safety archive when a world exists.

## 1.1.0 — 2026-12-11

Released as `1.1.0`, promoted byte-for-byte from `1.1.0-rc.1`. `latest`, `1.1.0`
and `1.1.0-rc.1` resolve to
`sha256:ab88408c762d3f108c1985966ee690847c41ab094e68214541ac3ffab25d5412`;
`1.0.0` remains the previous stable image. This entry covers the whole milestone:
Workshop collections, mod diagnostics, one maintenance scheduler, optional Discord
notifications, and a redesigned landing page. The v1.0 runtime is unchanged in
behaviour when none of the new options are set.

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
- The published image is `1.1.0`; the README no longer marks v1.1 features as
  unreleased.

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
