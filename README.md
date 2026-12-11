# Conan Exiles Legacy — Docker dedicated server (UE4)

Run the **Legacy (UE4) Conan Exiles dedicated server** on Linux AMD64. The
server files are Steam app `443030` on the `conan-exiles-legacy` beta branch —
Windows binaries executed through Wine, exactly as the game ships them.

Enhanced (UE5) clients cannot join a Legacy server, and this image will never
fall back to the Enhanced/public branch: if the Legacy branch is missing from
Steam, the container refuses to start and says so.

> **Status: release candidate, acceptance-tested.** The runtime, tests and CI are
> complete, and the image has been run against the real Steam depot on a native
> AMD64 host (build `24269196`): install, configuration, Workshop download,
> restart, crash recovery, save-on-stop and backup/restore all verified. The two
> remaining gates need a Legacy client: joining the server (G2) and seeing it in
> the server browser (G4). See
> [docs/development/acceptance-server3.md](docs/development/acceptance-server3.md).

## What you need

| | |
| --- | --- |
| Host | Linux **AMD64** (x86-64). ARM is not supported. |
| Engine | Docker Engine 24+ with Compose v2, or Portainer with a Docker Standalone endpoint |
| CPU | 4 fast x86-64 cores (single-core speed matters most) |
| RAM | 12 GB practical minimum, 16 GB recommended |
| Disk | 20 GB minimum, 25–35 GB recommended for one server plus backups |
| Network | UDP `7777` (game), UDP `7778` (server-list pinger), UDP `27015` (query) |

The container runs as a **non-root** user (`conan`, PUID/PGID configurable) and
needs no privileged mode.

## Quick start (build locally)

```bash
git clone https://github.com/porkmagus/docker-conanexileslegacy.git
cd docker-conanexileslegacy
cp .env.example .env
$EDITOR .env                 # set a unique ADMIN_PASSWORD
docker compose up -d --build
docker compose logs -f conan
```

The first start downloads ~15–20 GB from Steam anonymously. That takes a while;
watch the state with:

```bash
docker compose exec conan conand status
```

When the log says `state: ready` and `server is ready`, connect with a **Legacy
UE4 client** to `<host-ip>:7777`.

## What this fork adds over the upstream image

- **One lifecycle owner.** A single Python process (`conand`) owns install,
  update, mod activation, launch, health and shutdown. Supervisor and Redis are
  gone, so nothing can start a second game process or update a live install.
- **Real readiness.** `HEALTHCHECK` asks the game's A2S query port whether the
  world is loaded; a running Wine process alone is not "healthy".
- **Bounded shutdown.** `docker stop` → SIGINT to the game's process group (the
  Ctrl+C path the engine treats as a normal stop) → wait → SIGTERM → SIGKILL.
  The runtime then verifies the world database was written and says plainly
  when a clean save could not be confirmed.
- **Crash backoff.** Crashes restart with capped exponential backoff; a crash
  loop stops automatic restarts instead of thrashing your disk.
- **Safe updates.** SteamCMD work is serialised by a file lock, never runs while
  the server is up, and is journalled: an interrupted update either verifies and
  continues, or fails closed with instructions.
- **Backups that are actually consistent.** SQLite's backup API instead of a
  blind `cp` of a live `game.db`; checksums, manifests, retention and an offline
  restore command with a mandatory pre-restore safety copy.
- **Atomic mod generations.** Workshop items are downloaded and verified into an
  immutable generation; `modlist.txt` is swapped in one atomic rename, so a
  failed download never leaves a half-modded server.
- **No VNC, no Redis, no supervisor, no passwordless anything.** Non-root
  execution, UTF-8 locale, working `TZ`.

## Ports

| Port | Protocol | Purpose | Notes |
| --- | --- | --- | --- |
| 7777 | UDP | Game | `GAME_PORT` |
| 7778 | UDP | Server-list pinger | Hardcoded to game port + 1; publish it |
| 27015 | UDP | Steam/A2S query | `QUERY_PORT` |
| 25575 | TCP | RCON | Optional, **private only** |

## Volumes

| Path | Contents | Keep? |
| --- | --- | --- |
| `/conanexiles` | Game install, `ConanSandbox/Saved` (world DB, INIs, logs), `ConanSandbox/Mods` | **Yes — this is your world** |
| `/wine` | Wine prefix | Yes (recreating it is harmless but slow) |
| `/backups` | World archives written by the runtime | Yes |

The default compose file uses named volumes `legacy_data`, `legacy_wine` and
`legacy_backups`. See [examples/bind-mount](examples/bind-mount) if you want the
files visible on the host.

## Configuration

Everything is environment variables; `ADMIN_PASSWORD` is the only required one.
The full reference — defaults, accepted values, and the exact INI section/key
each convenience variable writes — is in
[docs/configuration.md](docs/configuration.md).

```dotenv
ADMIN_PASSWORD=a-long-unique-password
SERVER_NAME=My Legacy Server
MAX_PLAYERS=20
PVP_ENABLED=true
MOD_IDS=111111111,222222222
```

Existing INI edits survive: a variable that is not set never touches the file.
Advanced keys from the upstream image still work:
`CONANEXILES_<File>_<Section>_<Key>=value`.

## Mods

`MOD_IDS=111111111,222222222` installs Workshop app `440900` items in that exact
load order. Leave `MOD_IDS` out to keep a hand-managed modlist; set it empty
(`MOD_IDS=`) to remove all managed mods. Details, failure behaviour and
limitations: [docs/mods.md](docs/mods.md).

Steam cannot tell you whether a mod is Legacy-compatible. The runtime verifies
that files downloaded and that `modlist.txt` points at them; it cannot promise
the mod will not crash the world. Test new mod stacks on a copy.

## Backups and restore

Automatic backups run every `BACKUP_INTERVAL` seconds and on shutdown, keeping
`BACKUP_RETENTION` archives in `/backups`:

```bash
docker compose exec conan conand backup --reason manual
docker compose exec conan conand backups list
docker compose exec conan conand backups verify /backups/<archive>.tar.gz
docker compose stop                # restore requires a stopped server
docker compose run --rm conan restore /backups/<archive>.tar.gz --yes
```

Restore always writes a `pre-restore` archive first. Full procedure and disaster
recovery: [docs/backups-and-restore.md](docs/backups-and-restore.md).

## Updates

`AUTO_UPDATE=true` checks Steam every `UPDATE_INTERVAL` seconds (default 30
minutes). When a new Legacy build appears the runtime announces it, stops the
server, backs up, updates with `validate`, verifies the build ID, re-prepares
mods, and starts again. Manual control:

```bash
docker compose exec conan conand update --check
docker compose exec conan conand update
docker compose exec conan conand install        # repair / first install
```

## Health and states

`conand status` (and `/run/conand/state.json`) reports one of:
`bootstrapping`, `installing`, `preparing-mods`, `starting`, `ready`,
`degraded`, `updating`, `stopping`, `stopped`, `failed`.

Docker's health status is **ready** only when the query port answers; `updating`
and `stopping` count as healthy because they are planned maintenance.

| State | Meaning |
| --- | --- |
| installing | SteamCMD is downloading the Legacy branch |
| preparing-mods | Workshop items are being staged into a generation |
| starting | Process launched, waiting for the query port |
| ready | A2S query answered — the world is loaded |
| degraded | Running but not answering, or an update/mod step failed; read the log |
| failed | Startup refused (bad config, unverified install). The container exits. |

## Migrating an existing server

From the upstream image (root-owned volumes, Redis-based multi-instance) or from
the first version of this fork: see [docs/migration.md](docs/migration.md). Test
with disposable copies; never experiment on the world you care about.

## Not supported

- ARM hosts, Windows hosts, or Docker Desktop on macOS for real play (the image
  builds and tests there, the game does not run natively).
- Enhanced (UE5) clients or the public branch.
- The upstream Redis master/slave multi-instance mode. Run one container per
  server with separate volumes and ports instead
  ([examples/multi-instance](examples/multi-instance)).
- Podman and the historical compose files — kept for reference in
  [examples/unsupported](examples/unsupported).

## Documentation

| Document | What it covers |
| --- | --- |
| [docs/configuration.md](docs/configuration.md) | Every variable, defaults, INI mapping and precedence |
| [docs/mods.md](docs/mods.md) | Workshop handling, generations, manual modlists |
| [docs/backups-and-restore.md](docs/backups-and-restore.md) | Schedule, retention, restore, disaster recovery |
| [docs/migration.md](docs/migration.md) | Moving from upstream or an older fork, non-root conversion |
| [docs/troubleshooting.md](docs/troubleshooting.md) | States, log lines, common failures |
| [docs/security.md](docs/security.md) | Threat model, secrets, RCON, supply chain |
| [docs/architecture.md](docs/architecture.md) | How the runtime is built and why |
| [docs/release-checklist.md](docs/release-checklist.md) | Acceptance gates and publishing steps |
| [docs/development/progress.md](docs/development/progress.md) | Task log with actual test evidence |

## Licence and attribution

MIT. Original image and configuration mechanism by Paul Steinlechner
([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles));
the upstream README is preserved as [UPSTREAM.md](UPSTREAM.md). Conan Exiles is
a trademark of Funcom; this project ships no game files and downloads them from
Steam at runtime under Steam's terms.
