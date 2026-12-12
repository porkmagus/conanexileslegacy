# Compatibility matrix

Observed means "exercised and observed"; unverified means "not tested here and
therefore not claimed". Nothing in this table is inferred from a similar-looking
platform.

## Runtime

| Component | v1.2 (published 1.2.0) | v1.3 candidate | Status |
| --- | --- | --- | --- |
| Base userspace | Ubuntu 24.04 LTS | Ubuntu 26.04 LTS (Resolute Raccoon) | candidate built in native CI |
| Wine | distro 9.x | distro 10.0 (`10.0~repack-12ubuntu1`) | candidate built in native CI; WineHQ 11 evaluated, not selected |
| Python | 3.12 (system, `--break-system-packages`) | 3.14.4 in a root-owned venv | candidate built in native CI |
| SteamCMD | Valve bootstrap tarball, `443030` beta `conan-exiles-legacy` | unchanged | download path exercised at build time in CI |
| 32-bit loader | `lib32gcc-s1`, `lib32stdc++6`, `wine32:i386` | kept deliberately | see [v1.3-dependencies](development/v1.3-dependencies.md) |
| Headless X | Xvfb + xauth | unchanged | container smoke test in CI |
| age | distro 1.1.x | distro 1.2.1 | container smoke test in CI |

## Hosts

| Host | Status |
| --- | --- |
| `linux/amd64` with Docker Engine, cgroup v2 | supported; CI builds and runs the container suite natively |
| macOS/ARM64 development host | Python tests only; **not** a game-server performance reference |
| ARM64 server | not supported for the game (Wine + x86_64 depot); no claim made |
| Windows host | not supported as a container host |

## Clients

| Client | Status |
| --- | --- |
| Legacy (UE4) client, vanilla world | **native gate — not run in this milestone** unless recorded in the evidence file |
| Legacy client, modded world | **native gate — not run** |
| Enhanced client | never compatible; the runtime refuses the public branch |

## Sources and artifacts

| Input | Status |
| --- | --- |
| `ConanSandbox/Saved` (this image / original Docker image) | fixture-tested |
| `ConanExilesDedicatedServer/ConanSandbox/Saved` (Windows DSL) | fixture-tested |
| `serverfiles/ConanSandbox/Saved` (LinuxGSM) | fixture-tested |
| `ConanSandbox/Saved` in a Pterodactyl-style volume | same layout as the first row; not product-tested |
| Arbitrary nested `Saved` within the walk bound | implemented, ambiguous trees refused |
| Named hosting-provider export formats | **not claimed** — only if the files match a shape above |
| Enhanced / public-branch world | rejected by branch/app evidence |
| A conand backup archive | unchanged restore path; v1.0/v1.1/v1.2/v1.3 archives all restore unchanged |
| A conand server bundle | schema 1 |

## Mods

| Situation | Status |
| --- | --- |
| Manual `modlist.txt` | preserved; entries with foreign absolute paths are reported |
| `MOD_IDS` / `MOD_COLLECTION_ID` | unchanged from v1.2 |
| Hash lock (`MOD_LOCK_FILE`) | unit-tested; mismatch refuses activation |
| Rollback to a retained generation | unit-tested; native load is a client gate |
| Exact bytes for an unretained historic item | not promised by Steam; reported as unavailable |
| Large pack (20/40/60 items) | synthetic fixture only; native scale is a gate |

## Compatibility notes — speed/stability/efficiency pass (unreleased)

Additive by default; one observable behaviour change is flagged below.

* **Backup archives: v1.0–v1.3 archives restore unchanged.** Format, manifest
  schema 1, sidecar content and permissions (0o600/0o640) are unchanged, and
  archives with the older manifest-first member order still restore — pinned by
  tests.
* **RemoteOp journal: additive fields only.** The upload journal now records
  `build` and `mod_ids` at enqueue time; journals written by earlier versions
  still load, and the facts fall back to reading the archive.
* **New env var `BACKUP_LOW_PRIORITY`** (opt-in, default `false`): runs the
  external `age` encrypt/decrypt helper under `nice`/`ionice` when those tools
  exist. No other runtime variable, default, CLI behaviour, exit code, JSON
  shape or volume-layout contract changed.
* **Status keys: additive only.** Nothing was removed or renamed; the existing
  `loop_lag` and `worker` fields are unchanged.
* **Behaviour change (the one observable change):** `players`/`max_players` in
  status output are `null` (unknown) while the A2S query is failing, instead of
  showing the last known count as current. The keys were always nullable;
  consumers charting player counts will now see gaps rather than a frozen
  number.

## Compatibility notes — startup UX, crash recovery and one-file deployment (unreleased)

Additive unless flagged. Two behaviour changes are deliberate and listed here.

* **Compose: `env_file` is gone from the canonical file.** `docker-compose.yml`
  is now self-contained and needs no `.env`. An existing `.env` keeps working
  (Compose still auto-loads it for interpolation), and every variable it sets is
  still honoured — the file simply no longer *requires* one. Project name,
  service name, the three named volumes, ports, `stop_grace_period`,
  `security_opt` and logging rotation are unchanged, so an existing stack keeps
  its volumes and its world.
* **New env vars** `CRASH_BRAKE_ENABLED` (default `true`),
  `CRASH_BRAKE_MAX_CRASHES` (default `5`) and `CRASH_BRAKE_WINDOW_SECONDS`
  (default `1800`). The defaults reproduce the previous hardcoded policy exactly:
  an installation that sets none of them behaves as before.
* **Behaviour change — a braked runtime no longer exits.** It used to return from
  `serve()`, which meant the container exited and an auto-healer restarted it
  into the same persisted lock. It now stays up in `degraded` with no game
  process (status, doctor, diagnostics and the log keep working) and waits for
  `conand crash-brake reset`. Health reporting is unchanged: `degraded` is still
  unhealthy, so nothing that watched health sees a false positive.
* **Behaviour change — `conand crash-brake reset` acts on the live supervisor.**
  Previously it only edited the persisted file, so a running supervisor kept its
  in-memory lockout until the container was recreated. It now queues one request
  through the existing `0600` request file, waits for an acknowledgment and
  prints the supervisor's outcome. `--offline` restores the old file-only
  behaviour; the JSON output gained fields and kept `reset: true`.
* **Status keys: additive only.** New `startup`, `brake`, `game_log`,
  `last_game_pid`, `last_exit_code`, `last_exit_signal` and `last_exit_at`
  fields. `crashes` keeps its meaning. Nothing was removed or renamed.
* **`game_pid` is now cleared when the process exits**, and the last identity
  moves to `last_game_pid`. A dead server can no longer look live; consumers
  that read `game_pid` as "the current server" see `null` instead of a stale
  number — which is what the field always meant.
* **Crash-state file schema 1 → 2** (additive: `history`, `resets`,
  `last_reset_at`, policy echo). Schema 1 files load unchanged; there is no
  migration step.
* **Log format: new lines, no removed ones.** `[STARTUP n/6]`, `[WORKSHOP i/N]`,
  `[STEAM]`, `[HEARTBEAT]` are added at INFO. Existing lines, levels and the
  `state:` / `launching` / `server is ready` messages are unchanged. Game output
  is still passed through verbatim; the new classifier only *summarises* it.
* **No volume, port, image or CLI-command changes.** No new mandatory volume, no
  new published port, no second process, no new external service.

## What must be proven on a native host

1. Fresh install + first boot + A2S `ready`.
2. Vanilla client join, character persistence, clean stop and reconnect.
3. Modded client join with a real Workshop pack.
4. Migration of a real v1.2 volume and a real Windows DSL export.
5. 24 h (minimum) soak with periodic backups and one scheduled restart.
6. Rollback: restore a pre-upgrade archive and reconnect with the same character.

The exact commands for each are in
[v1.3-release-handoff](development/v1.3-release-handoff.md).
