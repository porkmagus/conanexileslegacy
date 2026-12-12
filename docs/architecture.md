# Architecture

## One process owns the lifecycle

The container runs exactly one supervisor: `conand`, a Python process started by
`entrypoint.sh` as PID 1 (or as PID 2 when compose's `init: true` puts tini in
front). Everything that can change the game state happens in that process:

```
entrypoint.sh (root, a few seconds)
  ├─ apply TZ, map conan → PUID/PGID
  ├─ adopt ownership of the four mount points (once)
  ├─ verify the target user can write
  └─ setpriv → conand serve (unprivileged)

conand serve
  ├─ lifecycle lock (one owner per volume)
  ├─ install/verify   → SteamCMD under a steam lock, journaled
  ├─ configuration    → INI files, atomic writes
  ├─ mods             → staging → generation → atomic modlist swap
  ├─ Xvfb             → managed child, own session
  ├─ game process     → managed child, own process group
  ├─ health           → A2S query every HEALTH_INTERVAL
  ├─ updates          → only while the game is stopped
  ├─ backups          → SQLite snapshot API, archive + manifest
  ├─ remote uploader  → one worker thread: journal → age → S3 (optional)
  ├─ metrics          → one sampler thread + read-only HTTP endpoint (optional)
  └─ signals          → SIGTERM/SIGINT → bounded escalation
```

The upstream image used supervisor for process supervision and Redis for
master/slave leadership. Both were removed:

- supervisor can start and stop a process but cannot reason about "do not update
  while running", "one SteamCMD at a time", or "verify the build after an update";
- Redis existed only so multiple containers could agree who updates, a mode this
  project does not support. Keeping it would mean shipping a second service and a
  passwordless network dependency for no benefit.

Everything supervisor did for the game — start, stop, restart, forward signals —
is now twenty lines in `Child`, with better diagnostics.

## State machine

```
bootstrapping ──▶ installing ──▶ preparing-mods ──▶ starting ──▶ ready
      │                │                │               │          │
      │                │                │               ▼          ▼
      │                │                │            degraded ◀─────┘
      │                │                │               │
      └────────────────┴────────────────┴──▶ failed     └──▶ updating ──▶ stopping ──▶ stopped
```

Transitions are written to `/run/conand/state.json` (and mirrored into the
volume's `.conand` directory at start). `conand status` reads that file; the
Docker healthcheck reads the same file and answers the only question a load
balancer or an operator actually has: **did the query port answer recently?**

- `updating` and `stopping` are planned maintenance and count as healthy.
- `starting` is not healthy. A Wine process that has not loaded the world is
  exactly the failure a healthcheck must catch.
- `degraded` is not healthy, but the process keeps running so you can inspect it.
  A manager which auto-heals unhealthy containers (Arcane, Watchtower, a Swarm
  probe) can restart the container during a crash backoff, but the crash-loop
  brake is persisted, so the restart does not reset it. The supervisor stays up
  with no game process and keeps listening for the one recovery command,
  `conand crash-brake reset`, which clears the in-memory *and* persisted lock and
  resumes the verified install once; see `docs/operations-cli.md`.

## Failure design

Every operation that can be interrupted has a defined aftermath:

| Operation | If it dies halfway | Aftermath |
| --- | --- | --- |
| First install | manifest absent / mismatch | next start re-runs the install |
| Update | journal `phase: installing` | next start verifies: match → continue, mismatch → refuse to launch |
| Update, before any file written | journal `phase: prepared` | previous build still verified, server starts on it |
| Mod sync | staging dir only | previous modlist and generation untouched, staging pruned |
| Backup | temp file only | no archive with a valid name, previous archives intact |
| Restore | scratch dir only | volume untouched, pre-restore archive remains |
| Shutdown | SIGINT, then SIGTERM, then SIGKILL | log states whether a world write was observed |

The rule behind all of these: **never claim a recovery you did not verify**. The
journal, the marker file (`.legacy-build`) and the manifest build id are the only
sources of truth, and all three must agree before the server is launched.

## Locks

| Lock | Held by | Protects |
| --- | --- | --- |
| `/conanexiles/.conand/locks/lifecycle.lock` | the running runtime | one owner per volume; restore refuses while held |
| `/conanexiles/.conand/locks/steam.lock` | each SteamCMD invocation | no two SteamCMD runs, ever |
| `/conanexiles/.conand/locks/backup.lock` | backup/restore | one snapshot or restore at a time |
| `/conanexiles/.conand/locks/remote.lock` | the upload worker or a manual `remote sync` | one offsite transfer at a time across processes |
| threads in one process | the main loop | update/backup/restart coordination |

Locks are `flock` on a file: the kernel releases them when the holder dies, so a
`docker kill` cannot leave a stale lock that blocks the next start.

## Optional subsystems (v1.2)

These are part of the same process, not sidecars, and every one of them is inert
when disabled.

| Module | Responsibility | Thread |
| --- | --- | --- |
| `remote.py` | S3 object contract, manifest, conditional writes, multipart, bounded I/O | caller |
| `remotequeue.py` | durable upload journal, backoff, reconciliation, worker | one `remote-uploader` thread |
| `encryption.py` | `age` invocation, ciphertext checks, fail-closed | worker or CLI |
| `retention.py` | manifest-driven remote pruning | CLI |
| `recovery.py` | recovery plan, download/decrypt/verify, mod rehydration | CLI |
| `metrics.py` | sampler, immutable snapshot, exposition, endpoint, warnings | one `metrics-sampler` thread + HTTP threads |
| `crashbrake.py` | persisted crash window and reset | lifecycle thread |
| `doctor.py`, `diagnostics.py`, `storage.py` | read-only checks and reports | CLI |

Design rules that keep this safe:

* The upload worker never runs on the lifecycle/health tick thread and never
  holds a lock across a transfer. It takes `remote.lock` for one operation, so a
  manual `conand backups remote sync` cannot race it.
* The queue journal is written under `flock` and an atomic rename. A `running`
  entry left by a dead process becomes `pending` on the next start.
* The metrics sampler is the only reader of `/proc`/`/sys`; a scrape renders the
  last snapshot and cannot touch the game.
* Local retention protects archives that are still pending upload, so a burst of
  backups cannot prune an archive before it reaches remote storage.
* A remote, metrics or notification failure never changes the game health state
  and never stops the lifecycle loop.

## Why the game runs under Wine

The Legacy branch of app 443030 is Windows-only; Funcom never published a Legacy
Linux depot. Wine 9 (Ubuntu 24.04's packages) runs the shipping executable. The
image keeps Xvfb because Wine initialises better with a display, and the proven
command line is unchanged:

```
wine64 ConanSandboxServer-Win64-Shipping.exe -nosteamclient -game -server -log -Port=7777 -QueryPort=27015
```

`-nosteamclient` is deliberate: the dedicated server must not try to start a
Steam client session inside the container.

## Data layout

```
/conanexiles                    the world volume
├── steamapps/appmanifest_443030.acf    build id, platform, branch marker
├── ConanSandbox/Binaries/Win64/…exe    the shipping executable
├── ConanSandbox/Saved/                 world DBs, INIs, logs
├── ConanSandbox/Mods/modlist.txt       active mod list (the activation switch)
├── .legacy-build                       build id that was verified as launchable
└── .conand/
    ├── update.json                     update journal
    ├── ownership.txt                   one-time UID/GID adoption record
    ├── install.txt                     rendered SteamCMD script
    ├── collection-cache.json           last validated Workshop collection (preview only)
    ├── mods-state.json                 last managed mod operation (diagnostics)
    ├── maintenance.json                last handled restart slot + result
    ├── maintenance-request.json        operator request, consumed by the daemon
    ├── locks/                          flock files
    └── mods/{staging,gens}/            staging and immutable mod generations
/wine                           WINEPREFIX
/backups                        archives + .sha256 sidecars
/run/conand                     state.json for status/healthcheck (tmpfs)
```

## Module map

| Module | Responsibility |
| --- | --- |
| `cond/envcfg.py` | environment contract, validation, presence semantics |
| `cond/config.py` | variable → INI mapping, precedence, atomic application |
| `cond/ini.py` | comment-preserving INI editing |
| `cond/kv.py` | Valve KeyValues (app info, app manifest) |
| `cond/steam.py` | SteamCMD invocation, branch resolution, verification |
| `cond/workshop.py` | Steam Web API collection resolution, metadata, cache |
| `cond/mods.py` | staging, generations, change plans, atomic modlist activation, diagnostics |
| `cond/modlock.py` | versioned lockfiles, pinned verification, rollback, cleanup protection |
| `cond/portable.py` | foreign-layout discovery, safe archive reader, server bundles, transactional import |
| `cond/profiles.py` | versioned bootstrap profile data |
| `cond/admin.py` | RCON player administration with validated identifiers |
| `cond/repair.py` | read-only install classification and bounded repair steps |
| `cond/drill.py` | isolated remote-backup drill (download, decrypt, verify) |
| `cond/schedule.py` | timezone-aware restart slots, DST rules, persisted slot state |
| `cond/maintenance.py` | plan object, reason coalescing, player policy decisions |
| `cond/events.py` | event model, filtering/dedupe, bounded Discord transport |
| `cond/backup.py` | SQLite snapshots, archives, retention, restore |
| `cond/a2s.py` | A2S query (readiness and player counts) |
| `cond/rcon.py` | Source RCON client (broadcast only) |
| `cond/daemon.py` | state machine, process supervision, signals, the single maintenance owner |
| `cond/jobs.py` | one background worker (single-flight, bounded results) for non-lifecycle work |
| `cond/cli.py` | operator commands and the healthcheck entry point |

## Background work

Steam metadata checks, Workshop change checks and scheduled backups run on one
background worker (`cond/jobs.py`): a single thread, one job at a time, a bounded
result queue. The worker never changes the game process, the active generation,
the plan or the state machine — it returns a value and the supervisor validates
and applies it. SteamCMD calls are serialised with the update path by one lock;
backups keep their own file lock. Shutdown waits briefly for a running backup and
then proceeds. See [performance.md](performance.md) for the measurements.

## Maintenance and events

```
timer / poll / manual request
        │
        ▼
  one MaintenancePlan  ── reasons: scheduled-restart | game-update | mods | manual
        │                 due_at, deadline, policy, thresholds_sent, state
        ▼
  stop → backup → (SteamCMD) → (mod generation) → launch
        │
        └── events ──► bounded queue ──► Discord webhook (opt-in)
```

Every timer and every operator request goes through `Daemon._request_maintenance`.
A pending plan absorbs new reasons instead of producing a second restart. The
plan state machine is `planned → counting → (deferred) → executing → done |
skipped | failed | cancelled`.

* Calendar slots come from `cond/schedule.py` in the configured IANA timezone.
  Only the last handled slot is persisted, so a reboot cannot replay an overdue
  restart.
* Player counts come from A2S, refreshed on demand at the due time and during a
  deferral. `None` is unknown and never counts as empty.
* RCON is used for the countdown and the shutdown announcement only. It is never
  published by a shipped compose file.
* Notifications are emitted after the decision, never before it. A webhook
  failure cannot change a plan's outcome.

## Test strategy

- **Unit** (`tests/unit`, pytest): every module against fixtures — fake SteamCMD
  binaries, a protocol-faithful RCON server, a real UDP A2S responder, real SQLite
  databases in WAL mode, a fake game that can save, ignore signals or crash, an
  injectable Steam Web API opener, fake clocks for DST and deferral, and a fake
  Discord transport for 429/5xx/4xx, redaction and queue saturation.
- **Container integration** (`tests/integration/run.sh`): the real image —
  installed packages, entrypoint privilege drop, ownership adoption, config,
  backup/restore round trip, and a full install→launch→SIGTERM→clean-save cycle
  using a mock SteamCMD.
- **CI**: static checks, unit tests, image build on a native amd64 runner, the
  integration suite, a vulnerability scan, and a compose smoke test.

What none of that proves is that the game actually runs. That is what the native
acceptance gates in [release-checklist.md](release-checklist.md) are for.
