<p align="center">
  <img src="assets/hero.svg" alt="Conan Exiles Legacy — a bronze wordmark in front of a dark desert fortress" width="100%">
</p>

<h1 align="center">Conan Exiles Legacy</h1>

<p align="center">
  <strong>A Legacy (UE4) Conan Exiles server that behaves like infrastructure.</strong><br>
  One container. Verified installs. Safe mods. Real backups. Restarts that respect your players.
</p>

<p align="center">
  <a href="https://github.com/porkmagus/conanexileslegacy/actions/workflows/ci.yml"><img src="https://github.com/porkmagus/conanexileslegacy/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://github.com/porkmagus/conanexileslegacy/pkgs/container/conanexileslegacy"><img src="https://img.shields.io/badge/image-ghcr.io%2Fporkmagus%2Fconanexileslegacy%3Alatest-C98A3C?logo=docker&logoColor=white" alt="Container image: ghcr.io/porkmagus/conanexileslegacy:latest"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/published-1.2.0-C98A3C" alt="Published image: 1.2.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-E7DCC7" alt="License: MIT"></a>
  <a href="#requirements"><img src="https://img.shields.io/badge/platform-linux%2Famd64-2A3038" alt="Platform: linux/amd64"></a>
  <a href="https://github.com/porkmagus/conanexileslegacy/issues"><img src="https://img.shields.io/badge/support-issues-E7DCC7" alt="Support: GitHub issues"></a>
</p>

<p align="center">
  <a href="#start-here">Start here</a> ·
  <a href="#portainer">Portainer</a> ·
  <a href="#docker-compose">Docker Compose</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#mods">Mods</a> ·
  <a href="#automation">Automation</a> ·
  <a href="#backups">Backups</a> ·
  <a href="#offsite-backups">Offsite</a> ·
  <a href="#monitoring-and-operations">Monitoring</a> ·
  <a href="#help">Help</a>
</p>

> [!IMPORTANT]
> **Legacy (UE4) only.** Steam app `443030`, branch `conan-exiles-legacy`,
> running under Wine. **Enhanced (UE5) clients cannot join**, and the container
> will not quietly install Enhanced if the branch is unavailable.

> [!NOTE]
> **Release status.** `:latest` and `:1.2.0` are the same tested digest
> (`sha256:450d4e3b90db…`, promoted byte-for-byte on 2026-12-12); `:1.1.0` and
> `:1.0.0` are still pullable. **v1.3 is merged but not released** — no
> candidate, tag or GitHub Release exists yet, and nothing is claimed as verified
> beyond the [v1.3 evidence log](docs/development/v1.3-evidence.md).

## Start here

Linux **AMD64**, Docker Engine 24+ (Compose v2+), three free UDP ports, ~15 GB
free disk. **`ADMIN_PASSWORD` is the only setting you must provide.**

1. Deploy a stack below.
2. Wait for `state: ready` — the world is loaded and the query port answers.
3. In a **Legacy (UE4)** client: `Direct Connect` → `<host-ip>:7777`.

The first start downloads about 4.5 GB of depot files, then boots the world.
Allow a few minutes; this is not a five-second install.

### Portainer

Portainer → **Stacks** → **Add stack** → **Web editor**. Name it `conan`, paste
this, add `ADMIN_PASSWORD` under **Environment variables**, deploy.

<!-- portainer-stack:start -->
```yaml
# Conan Exiles Legacy — paste-ready Portainer stack (Docker Standalone only).
# Setup steps are in the README, under "Portainer".
#
# `latest` is the moving release tag. Pin a version tag such as :1.3.0 for a
# reproducible deployment, or keep :latest to follow releases automatically.
#
# Everything here is optional except ADMIN_PASSWORD. Edit values directly in
# this file; Portainer's "Environment variables" panel also works for any name.
#
# Do not publish port 25575 unless you have enabled RCON with a strong password
# and restricted it to a private network.
services:
  conan:
    image: ghcr.io/porkmagus/conanexileslegacy:latest
    platform: linux/amd64
    init: true
    restart: unless-stopped
    stop_grace_period: 180s
    security_opt:
      - no-new-privileges:true
    environment:
      ADMIN_PASSWORD: "${ADMIN_PASSWORD:?Set ADMIN_PASSWORD in this stack's environment variables}"
      SERVER_NAME: "Conan Exiles Legacy"
      TZ: "UTC"
      GAME_PORT: "7777"
      PINGER_PORT: "7778"
      QUERY_PORT: "27015"
      # Crash recovery. Keep the brake on unless nothing else watches the
      # container: it persists across restarts, and one command clears it —
      #   docker exec -it <container> conand crash-brake reset
      CRASH_BRAKE_ENABLED: "true"
      CRASH_BRAKE_MAX_CRASHES: "5"
      CRASH_BRAKE_WINDOW_SECONDS: "1800"
      # Unattended hosting instead: keep retrying with a bounded backoff.
      # CRASH_BRAKE_ENABLED: "false"
      # Commented on purpose: an absent MOD_IDS preserves the volume's modlist,
      # while an empty one removes it.
      # MOD_IDS: "901911361"
    ports:
      - "7777:7777/udp"
      - "7778:7778/udp"
      - "27015:27015/udp"
    volumes:
      - legacy_data:/conanexiles
      - legacy_wine:/wine
      - legacy_backups:/backups

volumes:
  legacy_data:
  legacy_wine:
  legacy_backups:
```
<!-- portainer-stack:end -->

Set `TZ` to your IANA timezone; scheduled restarts and log timestamps use it.
`PINGER_PORT` must stay `GAME_PORT + 1` — the game binds that neighbour itself.
If Portainer does not pass stack variables through, set `ADMIN_PASSWORD` in the
stack's environment or put it on that line before deploying, and never commit it.

### Docker Compose

```bash
git clone https://github.com/porkmagus/conanexileslegacy.git
cd conanexileslegacy
# edit ADMIN_PASSWORD in docker-compose.yml — nothing else is required
docker compose up -d
docker compose logs -f conan
```

That pulls `:latest`. To pin, use `image: ghcr.io/porkmagus/conanexileslegacy:1.3.0`.
To build from source: `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

[`docker-compose.yml`](docker-compose.yml) is the whole deployment: one
self-contained file, every supported setting in it, **no `.env` required**.
An `.env` file still works if you already have one — it just is not needed.
Whatever you do not set keeps its documented default.

`ready` means the game answered its Steam query port (A2S), not merely that a
Wine process exists.

### What startup looks like

Startup is six named stages, printed as it happens, so a slow download never
looks like a hang. Shape of the container log (illustrative — your ids, counts
and timings will differ):

```text
[STARTUP 1/6] Preflight | permissions OK | 41.2GiB free | verified Legacy build 24269196
[STARTUP 2/6] Game files | installed build 24269196 unchanged | 2.1s
[STARTUP 3/6] Workshop | 49 requested | 48 with local content | 1 require transfer | 0.3s
[WORKSHOP 12/49] Mod 111111111 | cached and verified
[STEAM] batch running | 49 item(s) requested
[WORKSHOP 33/49] Mod 901911361 | downloading
[WORKSHOP 33/49] Mod 901911361 | downloaded
[HEARTBEAT] stage=Workshop | elapsed=00:41 | stage_elapsed=00:39 | items=33/49 | last_activity='steam: batch running'
[WORKSHOP] 49/49 resolved | 48 already local (no transfer) | 1 transferred | 0 failed
[STARTUP 4/6] Mod generation | verified | activated | 49 pak(s) | generation 7d55d724317c | 0.8s
[STARTUP 5/6] Wine / UE4 | preparing display | 0.2s
[STARTUP] process started (pid 2266) | waiting for game query
[STARTUP 6/6] Ready | A2S answered | 0/20 players | total elapsed 01:32
```

Rules the log follows, so you can trust it:

* a percentage or a byte count only appears when SteamCMD printed the counters
  behind it; otherwise the line says `batch running`;
* a silent process gets a heartbeat every ~12 s — silence is reported, not
  diagnosed as death;
* a stage line never claims a verification that has not happened yet: the mod
  generation line is printed after the paks are hashed, not before.

`conand status` reports the same state, for the same reason, and stays readable
while the container is still installing:

```text
startup    stage Workshop (3/6)  items 33/49  elapsed 41s  last='steam: batch running'
```

### When the server crash-loops

Five crashes inside thirty minutes stop the automatic relaunches and keep the
container up, inspectable, with the reason in `conand status`. One command
brings it back without recreating the container:

```bash
docker exec -it <container> conand crash-brake reset
```

It clears the in-memory and persisted lock and starts the verified game once —
or tells you why it did not. Prefer endless retries? Set
`CRASH_BRAKE_ENABLED: "false"` in the stack; the retries are still rate-limited,
and a broken install still stops instead of launching. Details:
[docs/configuration.md#crash-recovery](docs/configuration.md#crash-recovery).

### Requirements

| Resource | Minimum | Comfortable |
| --- | --- | --- |
| CPU | 2 x86-64 cores | 4+ cores, fast single-thread |
| RAM | 8 GB | 16 GB, more with mods |
| Disk | 15 GB | 25 GB |
| Host | `linux/amd64`, Docker 24+, Compose v2+ | current stable |

Measured on the v1.0 acceptance run (vanilla, no players): **5.0 GiB** resident,
**4.5 GB** depot. Mods raise both. The 15–20 GB figures quoted for Enhanced do not
apply here.

## What you get

|  |  |
| --- | --- |
| <img src="assets/icon-legacy.svg" width="38" alt="Legacy icon"> **Verified installs**<br>Build id, manifest, branch and executable must agree before launch. | <img src="assets/icon-workshop.svg" width="38" alt="Workshop icon"> **Atomic mods**<br>Author order, hashed paks, and a failed download keeps the old set. |
| <img src="assets/icon-backup.svg" width="38" alt="Backup icon"> **Consistent backups**<br>SQLite's backup API, checksums, retention, safety archive on restore. | <img src="assets/icon-automation.svg" width="38" alt="Automation icon"> **Player-aware restarts**<br>Wait for empty, count down over RCON, never guess a player count. |
| <img src="assets/icon-health.svg" width="38" alt="Health icon"> **Honest health**<br>`healthy` requires the query port to answer. Stops confirm the save. | <img src="assets/icon-security.svg" width="38" alt="Security icon"> **Non-root**<br>Runs as `PUID:PGID`, redacts secrets, timestamps every line. |

Also available, all opt-in: encrypted offsite backups, a loopback Prometheus
endpoint, Discord events, crash backoff with a brake, portable server bundles,
reproducible mod locks, configuration profiles, bounded repair, a recovery drill.
No Redis, no supervisor, no web panel, no external database.

## Configuration

`ADMIN_PASSWORD` is required; everything else has a working default.

| Variable | Default | What it does |
| --- | --- | --- |
| `ADMIN_PASSWORD` | — (**required**) | In-game admin password, 8+ chars, not a placeholder |
| `SERVER_NAME` | `Conan Exiles Legacy` | Server-browser name |
| `SERVER_PASSWORD` | empty | Join password; empty means open |
| `MAX_PLAYERS` | `20` | Player cap, passed as `-MaxPlayers=` |
| `GAME_PORT` / `PINGER_PORT` / `QUERY_PORT` | `7777` / `7778` / `27015` | UDP; `PINGER_PORT` must be `GAME_PORT + 1` |
| `TZ` | `UTC` | IANA timezone for logs, schedules, countdowns |
| `MOD_IDS` / `MOD_COLLECTION_ID` | unset | Ordered list or public collection; see [Mods](#mods) |
| `RESTART_SCHEDULE` / `MAINTENANCE_PLAYER_POLICY` | unset / `immediate` | Restart times and player policy |
| `BACKUP_ENABLED` / `BACKUP_INTERVAL` / `BACKUP_RETENTION` | `true` / `21600` / `7` | Every 6 h, keep 7 |
| `CRASH_BRAKE_ENABLED` / `CRASH_BRAKE_MAX_CRASHES` / `CRASH_BRAKE_WINDOW_SECONDS` | `true` / `5` / `1800` | Crash-loop brake and its threshold |

Two rules explain the rest. **Unset is not empty**: a variable you leave out
never touches the INI files, so hand edits survive (`MOD_IDS=` explicitly clears
managed mods). **Only mapped keys are written**: the rest of `ServerSettings.ini`
and `Engine.ini` is yours, and `CONANEXILES_<File>_<Section>_<Key>` still
overrides any key.

```dotenv
ADMIN_PASSWORD=<a long random value>
SERVER_NAME=Friday Night Exiles
TZ=America/Chicago
MAX_PLAYERS=20
```

`DROP_ON_DEATH` covers equipped **equipment** only; `CRAFTING_MULTIPLIER` is a
**cost** multiplier (below 1 is cheaper); `MAX_PLAYERS` reaches the server as
`-MaxPlayers=` because this build ignores the matching INI key alone.
Full reference: [docs/configuration.md](docs/configuration.md).

## Mods

Pick **one** source of truth — an ordered list or a public collection.

```dotenv
MOD_IDS=880454836,1369802940
# or
MOD_COLLECTION_ID=3051482503
```

Collection order is preserved exactly, gaps included. Nested collections,
wrong-app and unavailable items are reported, never silently dropped. Clearing a
set needs `MOD_ALLOW_EMPTY=true`; skipping an unusable item needs
`MOD_SKIP_UNAVAILABLE=true`.

```bash
docker compose exec conan conand mods collection 3051482503
docker compose exec conan conand mods status --json
docker compose exec conan conand mods plan
```

A failed activation keeps the previous generation running. A mod that downloads
is not proof it works with Legacy or with your other mods — test on a copy of the
world with a modded client first.

More: [docs/mods.md](docs/mods.md) · [lockfiles and rollback](docs/mod-locks.md).

## Automation

```dotenv
TZ=America/Chicago
RESTART_SCHEDULE=06:30,18:30
RESTART_DAYS=mon,wed,fri
MAINTENANCE_PLAYER_POLICY=empty
```

Times are wall time in `TZ`: spring-forward is skipped, fall-back runs once, and
a slot missed while the container was down is not replayed. `immediate` restarts
on time, `empty` waits for an empty server to a deadline, `defer` waits for the
next slot. Countdowns use RCON, which stays private and unpublished.

```bash
docker compose exec conan conand maintenance status --json
docker compose exec conan conand maintenance request --reason "emergency patch"
```

Discord events are opt-in (`DISCORD_WEBHOOK_URL_FILE` for a mounted secret);
`conand notify test` is a dry run, `--yes` sends one message.
More: [docs/automation.md](docs/automation.md) · [docs/notifications.md](docs/notifications.md).

## Backups

| Volume | Contents | Keep |
| --- | --- | --- |
| `/conanexiles` | Game install, world, INIs, mods | **yes** |
| `/wine` | Wine prefix | yes — slow to rebuild, not harmful |
| `/backups` | World archives | yes |

```bash
docker compose exec conan conand backup --reason manual
docker compose exec conan conand backups list
docker compose stop
docker compose run --rm conan restore /backups/<archive>.tar.gz --yes
```

Restore refuses to run while the server is up and writes a `pre-restore` safety
archive first. Named volumes in the default stack: `legacy_data`, `legacy_wine`,
`legacy_backups`.

**Image and game are separate.** Pulling an image does not update the game; the
runtime does that itself (`AUTO_UPDATE=true`, every 30 minutes: stop, back up,
download, verify, start). By hand: `conand update --check`, then `conand update`.

> [!WARNING]
> **Never run `docker compose down -v` on a server you care about.** It deletes
> the volumes, including the world. `down` without `-v` is safe.

More: [docs/backups-and-restore.md](docs/backups-and-restore.md) ·
[import a world](docs/portable-bundles.md) · [migrate an older install](docs/migration.md).

## Offsite backups

Optional, off by default, and the same verified archive — not a second backup
system. Any S3-compatible bucket works; `age` can encrypt the copy before it
leaves the host.

```dotenv
BACKUP_REMOTE_ENABLED=true
BACKUP_REMOTE_ENDPOINT=https://s3.us-east-1.amazonaws.com
BACKUP_REMOTE_BUCKET=my-conan-backups
BACKUP_REMOTE_PREFIX=conan-legacy/prod
```

```bash
docker compose exec conan conand backups remote status
docker compose exec conan conand recovery drill          # verify, never touch the world
```

The completion manifest is written last, identical retries are idempotent, and
the queue survives restarts. Encryption and restore:
[docs/remote-backup.md](docs/remote-backup.md#restore).

## Monitoring and operations

All optional; none publishes a port.

```bash
docker compose exec conan conand status --json
docker compose exec conan conand doctor --json
docker compose exec conan conand diagnostics export --output /backups/diag.tar.gz
docker compose exec conan conand crash-brake status
```

`METRICS_ENABLED=true` adds a loopback Prometheus endpoint
(`METRICS_BIND=127.0.0.1`). Semantics and examples:
[docs/monitoring.md](docs/monitoring.md). Contracts, JSON schemas and exit codes:
[docs/operations-cli.md](docs/operations-cli.md). Ready-made stacks:
[`examples/`](examples/).

## Help

| Symptom | First thing to check |
| --- | --- |
| Exits with code 78 | Configuration. The log lists every bad value; usually `ADMIN_PASSWORD`. |
| `installing` for a long time | Steam connectivity and disk space; `conand status` shows the build. |
| `starting`, never `ready` | A mod failing to load, a port conflict, or a very large world. |
| Scheduled restart skipped | `conand maintenance status --json`; a missed slot is not replayed. |
| Mods missing after restart | `conand mods status` shows the active generation and the last change. |

```bash
docker compose logs --tail 100 conan
docker compose exec conan conand status --json
```

**Direct connect works with the three UDP ports forwarded; a public listing also
needs WAN forwards at your edge.** This project cannot create those.
More: [docs/troubleshooting.md](docs/troubleshooting.md).

## Documentation

| Start | Configure | Manage | Recover |
| --- | --- | --- | --- |
| [Documentation map](docs/index.md) | [Configuration](docs/configuration.md) | [Mods](docs/mods.md) | [Backups](docs/backups-and-restore.md) |
| [Architecture](docs/architecture.md) | [Security](docs/security.md) | [Mod locks](docs/mod-locks.md) | [Offsite](docs/remote-backup.md) |
| [Portable bundles](docs/portable-bundles.md) | [Profiles](docs/profiles.md) | [Operator CLI](docs/operations-cli.md) | [Migration](docs/migration.md) |
| [Compatibility](docs/compatibility.md) | [Benchmarks](docs/benchmarks.md) · [Performance](docs/performance.md) | [Release checklist](docs/release-checklist.md) | [Troubleshooting](docs/troubleshooting.md) |

Development evidence, the v1.3 handoff and design history:
[docs/development/](docs/development/).

## Project

**v1.2.0 is the current release; v1.3.0 is merged and unreleased.** v1.1 was
exercised against the real Legacy depot on a native AMD64 host (install, config,
Workshop, restart, crash recovery, save-on-stop, backup/restore); v1.2 added
encrypted offsite backups, remote restore, metrics and storage management. v1.3
adds portability, mod locks, profiles, admin/repair and the Ubuntu 26.04 / Wine 10
/ Python 3.14 runtime — its native client, real-provider migration and soak gates
are open, and listed in the [evidence log](docs/development/v1.3-evidence.md) and
[handoff](docs/development/v1.3-release-handoff.md). Nothing is marked passed
without evidence.

- **Support:** [GitHub issues](https://github.com/porkmagus/conanexileslegacy/issues).
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) — tests first.
- **Security:** [SECURITY.md](SECURITY.md) — private advisory.
- **License:** MIT. Original image and configuration mechanism by Paul Steinlechner
  ([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles));
  see [LICENSE](LICENSE) and [UPSTREAM.md](UPSTREAM.md). Artwork is original
  ([assets/](assets/README.md)), MIT, no game art.

Conan Exiles is a trademark of Funcom. Unofficial community project, not
affiliated with or endorsed by Funcom. No game files are distributed: the server
is downloaded from Steam at runtime under Steam's terms.
