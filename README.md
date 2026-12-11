# Conan Exiles Legacy — Dedicated Server for Docker

The **Legacy (UE4)** Conan Exiles dedicated server, in one container on any Linux AMD64 host.
No Steam account, no Windows VM, no external database, no web panel to babysit.

[![CI](https://github.com/porkmagus/conanexileslegacy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/porkmagus/conanexileslegacy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Platform: linux/amd64](https://img.shields.io/badge/platform-linux%2Famd64-lightgrey)](#requirements)

[Quick start](#quick-start) · [Configuration](#configuration) · [Mods](#mods) · [Backups](#backups-and-restore) · [Upgrading](#upgrading) · [Troubleshooting](#troubleshooting) · [Documentation](#documentation)

> **This is the Legacy server.** It downloads Steam app `443030` from the
> `conan-exiles-legacy` beta branch and runs the Windows binaries through Wine.
> **Enhanced (UE5) clients cannot join it**, and the container refuses to start
> if the Legacy branch is unavailable rather than quietly installing Enhanced.
>
> **Image status: not published yet.** `ghcr.io/porkmagus/conanexileslegacy` does
> not exist at the time of writing. Both quick-start paths below work today by
> building the image locally, which is one extra flag or one different stack.

## Quick start

You need a Linux **AMD64** host with Docker Engine 24+ and Compose v2, and the
three UDP ports free. Everything else has a default.

### Option 1 — Portainer

There are two variants. Which one you use depends on whether the image exists yet.

**Today (image unpublished): build from this repository.** Portainer runs the
build on your Docker host; nothing is pulled from GHCR.

1. Portainer → **Stacks** → **Add stack** → **Repository**.
2. Repository URL `https://github.com/porkmagus/conanexileslegacy`, reference
   `refs/heads/main`, compose path `deploy/portainer/stack.build.yml`.
3. Open **Environment variables** and add `ADMIN_PASSWORD` (8 characters is the
   enforced minimum; 16+ is what you want).
4. **Deploy.** The build takes a few minutes, then the server downloads ~4.5 GB.
5. Open the container log and wait for `state: ready`
   (see [when it is ready](#when-is-it-ready)).

**Once the image is published: paste this stack.** Stacks → Add stack →
**Web editor**, name it, paste the file below, add `ADMIN_PASSWORD` under
Environment variables, deploy.

<!-- portainer-stack:start -->
```yaml
# Conan Exiles Legacy — paste-ready Portainer stack (Docker Standalone only).
# Setup steps are in the repository README, under "Quick start".
#
# The image is not published yet. Until it is, use the build-from-repository
# stack in this folder instead (Stacks -> Repository -> deploy/portainer/stack.build.yml).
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

If your Portainer version does not pass stack variables through to Compose, the
deploy will say `required variable ADMIN_PASSWORD is missing a value`. Set the
variable in the stack's environment (preferred), or replace the
`${ADMIN_PASSWORD:?...}` line with the password itself before deploying.

### Option 2 — Docker Compose on the host

```bash
git clone https://github.com/porkmagus/conanexileslegacy.git
cd conanexileslegacy
cp .env.example .env          # set ADMIN_PASSWORD (required), optionally SERVER_NAME, TZ, PUID/PGID
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d
```

The second `-f` builds the image locally. **Once the image is published, drop it**:

```bash
docker compose up -d          # pulls ghcr.io/porkmagus/conanexileslegacy:latest
```

While the image is unpublished, add the same `-f docker-compose.build.yml` to any
`docker compose run …` command in this README: `run` creates a new container, so
it needs the locally built image too. `exec`, `logs`, `stop` and `up` do not.

The first build takes a few minutes; the Steam download is ~4.5 GB; the first
world boot takes another minute or two. That is the honest timeline — it is not
a five-minute server on a cold cache.

### When is it ready?

```bash
docker compose logs -f conan          # (Portainer: container log)
docker compose exec conan conand status
```

Wait for these, in order:

```
steam update verified build=24269196
state: starting
state: ready
```

`ready` means the server answered its Steam query port — the world is loaded.
`conand status` shows the same state, the build, the player count and whether the
query check is fresh. While it is still installing you will see `installing`.

### Connect

In a **Legacy (UE4)** Conan Exiles client: **Direct Connect** to
`<server-ip>:7777` (or your `GAME_PORT`). The server name defaults to
*Conan Exiles Legacy*. Enhanced clients will not see or join it.

## Requirements

| Resource | Minimum | Recommended | Measured |
| --- | --- | --- | --- |
| CPU | 2 modern x86-64 cores | 4+ cores, fast single-thread | boots in ~50 s on an i5-12400 |
| RAM | 8 GB | 16 GB, more with mods | **5.0 GiB** resident, 0 players, 20 slots |
| Disk | 15 GB | 25 GB | **4.5 GB** server depot + Wine prefix + world + backups |
| Architecture | linux/amd64 only | — | ARM is not supported |
| Docker | Engine 24+, Compose v2 | current stable | Compose v5 tested |

Measured on the acceptance run ([build `24269196`](docs/development/acceptance-server3.md)),
one vanilla server, no players. Mods raise both RAM and disk; back up before
adding a large stack. The ~4.5 GB figure is this Legacy depot; the 15–20 GB
numbers quoted elsewhere belong to Enhanced servers and do not apply here.

## What you get

- **Legacy-only, verified installs.** Build ID, Steam manifest, beta branch and
  the shipping executable must all agree before the server starts.
  [Details](docs/architecture.md)
- **Updates that cannot run over a live server.** SteamCMD is serialised, journaled
  and verified; an interrupted update either recovers or refuses to launch.
- **Workshop mods in a fixed order, activated atomically.** One generation is
  staged, then `modlist.txt` is swapped in a single rename — a failed download
  keeps the previous mod set. [Mods](docs/mods.md)
- **Backups that are actually consistent.** SQLite's backup API, checksums, a
  manifest, retention, and an offline restore that writes a safety archive first.
  [Backups](docs/backups-and-restore.md)
- **A real health check.** `healthy` means the query port answered, not that a
  Wine process exists. `docker stop` saves the world and says whether it could
  confirm it.
- **Crash recovery with a brake.** Exponential backoff, then it stops restarting
  and stays inspectable instead of thrashing.
- **Non-root.** The game runs as `PUID:PGID`; the entrypoint drops capabilities
  and adopts volume ownership once. [Security](docs/security.md)
- **Boring, readable logs.** One timestamped line per event, secrets redacted.

## Configuration

Everything is environment variables. `ADMIN_PASSWORD` is the only required one.

| Variable | Default | What it does |
| --- | --- | --- |
| `ADMIN_PASSWORD` | — (**required**) | In-game admin password, 8+ chars, not a placeholder |
| `SERVER_NAME` | `Conan Exiles Legacy` | Name in the server browser |
| `SERVER_PASSWORD` | empty | Join password; empty means open |
| `MAX_PLAYERS` | `20` | Player cap, applied on the launch command |
| `GAME_PORT` / `PINGER_PORT` / `QUERY_PORT` | `7777` / `7778` / `27015` | UDP ports; `PINGER_PORT` must be `GAME_PORT+1` |
| `MOD_IDS` | unset | Ordered Workshop ids; see [Mods](#mods) |
| `TZ` | `UTC` | Container and log timezone |
| `PUID` / `PGID` | `1000` / `1000` | Unix ids the game runs as |
| `PVP_ENABLED`, `XP_MULTIPLIER`, `HARVEST_MULTIPLIER` | unset | Basic gameplay, applied only when set |
| `BACKUP_ENABLED` / `BACKUP_INTERVAL` / `BACKUP_RETENTION` | `true` / `21600` / `7` | Scheduled backups |

Two rules explain the rest:

- **Unset is not empty.** A variable you do not set never touches the INI files,
  so hand-edited settings survive. `MOD_IDS=` (empty) is an explicit request to
  remove managed mods; leaving it out preserves the list.
- **Only the keys these variables map to are written.** Everything else in
  `ServerSettings.ini`/`Engine.ini` is yours. The upstream
  `CONANEXILES_<File>_<Section>_<Key>` override still works for any other key.

A minimal `.env`:

```dotenv
ADMIN_PASSWORD=*** long random value>
SERVER_NAME=Friday Night Exiles
TZ=America/Chicago
MAX_PLAYERS=20
```

Worth knowing:

- `DROP_ON_DEATH` toggles equipped **equipment** only (`DropEquipmentOnDeath`);
  the shortcut bar and backpack have separate engine keys.
- `CRAFTING_MULTIPLIER` is a **cost** multiplier (below 1 is cheaper), not speed.
- `MAX_PLAYERS` is passed as `-MaxPlayers=`; the matching `Engine.ini` key is
  written too but this build ignores it on its own (verified live).

Full reference, accepted values and the exact INI mapping:
[docs/configuration.md](docs/configuration.md).

## Networking

| Port | Protocol | Purpose |
| --- | --- | --- |
| `7777` | UDP | Game traffic |
| `7778` | UDP | Server-list pinger (**always game port + 1**) |
| `27015` | UDP | Steam query / A2S (also used by the health check) |
| `25575` | TCP | RCON — **private, not published** |

Open the three UDP ports on the host firewall and forward them if the server is
behind NAT. Direct connect works with just those; **a public server-browser entry
additionally needs the ports forwarded at the WAN edge** — the container cannot
make that happen, and this project does not promise listing.

Changing the game port means changing its neighbour too:

```dotenv
GAME_PORT=7800
PINGER_PORT=7801
QUERY_PORT=27016
```

…and updating the published mappings to match. The runtime refuses to start if
`PINGER_PORT` is not `GAME_PORT+1`, because that mismatch would silently
black-hole pings. Ports must also be free — a second Conan server on the same host
needs a block at least two ports away.

RCON is off by default and never published by the shipped compose files. If you
enable it, give it a strong password and reach it through `docker compose exec`,
an SSH tunnel, or a private network — never the public internet.

## Mods

```dotenv
MOD_IDS=880454836             # comma separated, in load order
```

The ids are downloaded with SteamCMD, verified, and materialised into an
immutable generation; `modlist.txt` points at it and is swapped atomically. A
failed item leaves the previous generation running.

- Leave `MOD_IDS` **out** to keep a hand-managed `modlist.txt`.
- Set `MOD_IDS=` (empty) to remove managed mods.
- `880454836` (Pippi) is a long-standing Legacy-compatible server-side mod and
  the one used in acceptance. SteamCMD can prove a mod downloaded and is listed
  in order — it cannot prove compatibility with Legacy or with your other mods.
  Test new stacks on a copy of the world.
- `MOD_UPDATE_CHECK=true` re-downloads items each update tick to detect mod
  updates; it costs bandwidth.

More: [docs/mods.md](docs/mods.md).

## Data, upgrades and recovery

| Path | Contents | Keep |
| --- | --- | --- |
| `/conanexiles` | Game install, world database, INIs, mods | **yes** |
| `/wine` | Wine prefix | yes (recreating is slow, not harmful) |
| `/backups` | World archives | yes |

The default compose file uses named volumes `legacy_data`, `legacy_wine`,
`legacy_backups`.

**Updating the container** (image) and **updating the game** (Steam) are different
things. The image updates itself: `AUTO_UPDATE=true` checks Steam every 30 minutes,
stops the server, backs up, downloads, verifies, re-applies mods and starts again.
To do it by hand:

```bash
docker compose exec conan conand update --check   # is a new Legacy build out?
docker compose exec conan conand update           # stop → backup → update → start
docker pull ghcr.io/porkmagus/conanexileslegacy:latest && docker compose up -d
```

**Backups** run every 6 hours and on shutdown, keeping 7 archives:

```bash
docker compose exec conan conand backup --reason manual
docker compose exec conan conand backups list
docker compose stop
docker compose run --rm conan restore /backups/<archive>.tar.gz --yes
```

Restore only works with the server stopped, and always writes a `pre-restore`
archive first. Full procedure: [docs/backups-and-restore.md](docs/backups-and-restore.md).

> **Never run `docker compose down -v` on a server you care about.** It deletes
> the volumes, including the world. `down` without `-v` is safe.

Coming from the upstream Alinmear image or an earlier release of this project?
[docs/migration.md](docs/migration.md) covers volume reuse, root-owned volumes and
the old `conan_*` volume names.

## Troubleshooting

| Symptom | First thing to check |
| --- | --- |
| Container exits with code 78 | Configuration. The log lists every bad value; `ADMIN_PASSWORD` is the usual one. |
| `installing` for a long time | Steam connectivity and disk space. `docker compose exec conan conand status` shows the build being fetched. |
| `starting` but never `ready` | A mod failing to load, a port conflict, or a very large world. Check the game log tail and `conand status`. |
| `unhealthy` during a crash | Expected: `degraded` is unhealthy by design. Read the log first; orchestrator auto-heal is covered in [troubleshooting](docs/troubleshooting.md). |
| Mods missing after a restart | `MOD_IDS` is set and the list changed, or it was cleared. `conand status` shows the active generation. |
| Save not confirmed on stop | The server exited before writing. The newest scheduled backup is the fallback; raise `SHUTDOWN_TIMEOUT` if it recurs. |

```bash
docker compose logs --tail 100 conan
docker compose exec conan conand status --json
docker compose exec conan conand backups list
```

Deeper: [docs/troubleshooting.md](docs/troubleshooting.md).

## Documentation

| Guide | For |
| --- | --- |
| [docs/index.md](docs/index.md) | Documentation map — start from the task you have |
| [docs/configuration.md](docs/configuration.md) | Every variable, INI mapping, precedence |
| [docs/mods.md](docs/mods.md) | Workshop behaviour, generations, manual lists |
| [docs/backups-and-restore.md](docs/backups-and-restore.md) | Schedule, retention, restore, disaster recovery |
| [docs/migration.md](docs/migration.md) | From upstream, from the previous release, root-owned volumes |
| [docs/troubleshooting.md](docs/troubleshooting.md) | States, log lines, common failures |
| [docs/security.md](docs/security.md) | Threat model, secrets, RCON, hardening |
| [docs/architecture.md](docs/architecture.md) | How the runtime works and why |
| [docs/release-checklist.md](docs/release-checklist.md) | Acceptance gates and publishing |
| [docs/release-runbook.md](docs/release-runbook.md) | Publishing a candidate, promotion, anonymous-pull test |
| [docs/development/](docs/development/) | Progress log and the native acceptance transcript |

## Project

**Status: release candidate.** The runtime, tests and CI are complete and the
image has been run against the real Steam depot on a native AMD64 host: install,
configuration, Workshop, restart, crash recovery, save-on-stop and backup/restore
verified. Three things are still open, and none of them is a code claim:
completing character creation and a reconnect after restart (G2), a modded client
joining (G5), and a public server-browser listing, which needs forwarded ports
(G4). Details: [acceptance transcript](docs/development/acceptance-server3.md).
The image is not published yet.

- **Support:** bug reports and questions belong in the repository's issue tracker.
  It is currently disabled — enabling it is a repository setting covered in the
  [release runbook](docs/release-runbook.md); the templates are already in place.
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) — tests first, one subsystem per commit.
- **Security:** [SECURITY.md](SECURITY.md) — private advisory, not a public issue.
- **License:** MIT. Original image and configuration mechanism by Paul Steinlechner
  ([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles));
  see [LICENSE](LICENSE) and the preserved [UPSTREAM.md](UPSTREAM.md).

Conan Exiles is a trademark of Funcom. This is an unofficial community project,
not affiliated with or endorsed by Funcom. No game files are distributed: the
server is downloaded from Steam at runtime under Steam's terms.
