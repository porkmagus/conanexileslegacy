<p align="center">
  <img src="assets/hero.svg" alt="Conan Exiles Legacy — a bronze wordmark in front of a dark desert fortress" width="100%">
</p>

<h1 align="center">Conan Exiles Legacy</h1>

<p align="center">
  <strong>The UE4 Conan Exiles dedicated server that runs like infrastructure.</strong><br>
  One container. Verified Legacy installs. Atomic Workshop mods. Real backups. Player-aware restarts.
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
> **This is the Legacy (UE4) server.** It installs Steam app `443030` from the
> `conan-exiles-legacy` branch and runs the Windows binaries through Wine.
> **Enhanced (UE5) clients cannot join it.** The container refuses to start if the
> Legacy branch is unavailable rather than quietly installing Enhanced.

> [!NOTE]
> **Release status.** `ghcr.io/porkmagus/conanexileslegacy:latest` and `:1.2.0`
> point at the same tested digest, `sha256:450d4e3b90db…` (`1.2.0-rc.1` was
> promoted byte-for-byte on 2026-12-12). `:1.1.0` and `:1.0.0` remain available.
> **v1.3 is in development on `feat/v1.3-portability-maturity`** and is not
> published: nothing in this README claims v1.3 is released, and what was and was
> not verified is listed in the [v1.3 evidence log](docs/development/v1.3-evidence.md).
> There is no GitHub Release or git tag yet — the registry is the source of truth.
> Details: [release checklist](docs/release-checklist.md).

## Start here

You need a Linux **AMD64** host with Docker Engine 24+ (Compose v2 for the CLI
path), three free UDP ports, and about 10 GB of disk. Everything else has a
working default. **`ADMIN_PASSWORD` is the only setting you must provide.**

1. Pick a stack below and deploy it.
2. Wait for `state: ready` in the log — the world is loaded and the query port is
   answering.
3. Connect a **Legacy (UE4)** client to `Direct Connect` → `<host-ip>:7777`.

The first start downloads roughly 4.5 GB of Legacy depot files. That is the
honest timeline: a cold server is a few minutes of downloading plus a minute of
world boot, not a five-second install.

### Portainer

Portainer → **Stacks** → **Add stack** → **Web editor**. Name it `conan`, paste
the stack below, add `ADMIN_PASSWORD` under **Environment variables**, then
**Deploy the stack**. No `.env` file and no Git clone are required.

<!-- portainer-stack:start -->
```yaml
# Conan Exiles Legacy — paste-ready Portainer stack (Docker Standalone only).
# Setup steps are in the README, under "Portainer".
#
# `latest` is the moving release tag. Pin a version tag such as :1.1.0 for a
# reproducible deployment, or keep :latest to follow releases automatically.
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

Set `TZ` to your IANA timezone (for example `America/Chicago`) before deploying;
scheduled restarts and log timestamps use it. `PINGER_PORT` must always be
`GAME_PORT + 1` — the game binds that neighbour itself.

If your Portainer version does not pass stack variables through to Compose, the
deploy will say `required variable ADMIN_PASSWORD is missing a value`. Set the
variable in the stack's environment (preferred), or replace the
`${ADMIN_PASSWORD:?...}` line with the password itself before deploying. Do not
commit that file anywhere.

### Docker Compose

```bash
git clone https://github.com/porkmagus/conanexileslegacy.git
cd conanexileslegacy
cp .env.example .env
# edit .env: set ADMIN_PASSWORD, TZ, SERVER_NAME, and any gameplay values
docker compose up -d
```

That pulls `ghcr.io/porkmagus/conanexileslegacy:latest`. To pin a version, set
`image: ghcr.io/porkmagus/conanexileslegacy:1.2.0` in `docker-compose.yml`
or override it in a local compose file. To build this branch instead:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

Watch it come up:

```bash
docker compose logs -f conan
docker compose exec conan conand status
```

Wait for `steam update verified`, then `state: starting`, then `state: ready`.
`ready` means the game answered its Steam query port (A2S) — not merely that a
Wine process exists.

### Requirements

| Resource | Minimum | Recommended | Measured |
| --- | --- | --- | --- |
| CPU | 2 modern x86-64 cores | 4+ cores, fast single-thread | boots in ~50 s on an i5-12400 |
| RAM | 8 GB | 16 GB, more with mods | **5.0 GiB** resident, 0 players, 20 slots |
| Disk | 15 GB | 25 GB | **4.5 GB** depot + Wine prefix + world + backups |
| Architecture | `linux/amd64` only | — | ARM is not supported |
| Docker | Engine 24+, Compose v2+ | current stable | Compose v5 tested |

Measured on the v1.0 acceptance run (build `24269196`, one vanilla server, no
players). Mods raise RAM and disk; back up before adding a large stack. The
15–20 GB figures quoted elsewhere belong to Enhanced servers and do not apply.

## What you get

|  |  |
| --- | --- |
| <img src="assets/icon-legacy.svg" width="38" alt="Legacy icon"> **Verified Legacy installs**<br>Build id, Steam manifest, beta branch and shipping executable must all agree before launch. No silent Enhanced fallback. | <img src="assets/icon-workshop.svg" width="38" alt="Workshop icon"> **Workshop collections + atomic mods**<br>Resolve a public collection in author order, hash every pak, stage a new generation, swap `modlist.txt` in one rename. A failed download keeps the old set. |
| <img src="assets/icon-backup.svg" width="38" alt="Backup icon"> **Backups that are consistent**<br>SQLite's backup API, per-file checksums, a manifest, retention, and an offline restore that writes a safety archive first. | <img src="assets/icon-automation.svg" width="38" alt="Automation icon"> **Player-aware maintenance**<br>Scheduled restarts that wait for an empty server, countdown announcements over RCON, deferral deadlines, and one coalesced plan per stop. |
| <img src="assets/icon-health.svg" width="38" alt="Health icon"> **A health check that means something**<br>`healthy` requires the query port to answer. `docker stop` saves the world and tells you whether it could confirm the save. | <img src="assets/icon-security.svg" width="38" alt="Security icon"> **Non-root, secret-aware, boring logs**<br>The game runs as `PUID:PGID`, capabilities are dropped, secrets are redacted, and every line is timestamped. |
| <img src="assets/icon-offsite.svg" width="38" alt="Offsite backup icon"> **Optional encrypted offsite copies**<br>The same verified archive to any S3-compatible bucket, with a completion manifest last, an idempotent retry, a durable queue and `age` encryption that fails closed. | <img src="assets/icon-metrics.svg" width="38" alt="Metrics icon"> **Read-only observability**<br>An optional loopback Prometheus endpoint, `conand doctor`, a redacted diagnostics export and advisory disk/memory/throttling warnings. Off by default. |
| <img src="assets/icon-backup.svg" width="38" alt="Backup icon"> **Worlds move without drama**<br>Import a Windows, LinuxGSM or older-Docker world with a dry run, a safety archive and a journal; export a portable bundle with per-file hashes and a rollback path. | <img src="assets/icon-workshop.svg" width="38" alt="Workshop icon"> **Modpacks you can reproduce**<br>A versioned hash lock pins exact bytes, refuses a changed upstream item and keeps the previous generation; rollback targets survive cleanup. |
| <img src="assets/icon-legacy.svg" width="38" alt="Legacy icon"> **Profiles, previews and a wizard**<br>Optional bootstrap profiles, `config validate` and a masked `config diff` that exits non-zero when something would change, plus a `.env` wizard that never prints a secret. | <img src="assets/icon-security.svg" width="38" alt="Security icon"> **Admin and repair that fail closed**<br>Validated RCON kick/ban/whitelist/broadcast, bounded install repair behind a backup, and a recovery drill that verifies a remote backup without touching the live world. |

Also included: optional Discord webhook events, crash backoff
with a hard brake, an update journal that refuses to launch a half-written
depot, and no Redis, supervisor, web panel, database or external service.

## Configuration

Everything is environment variables. `ADMIN_PASSWORD` is the only required one.

| Variable | Default | What it does |
| --- | --- | --- |
| `ADMIN_PASSWORD` | — (**required**) | In-game admin password, 8+ chars, not a placeholder |
| `SERVER_NAME` | `Conan Exiles Legacy` | Name in the server browser |
| `SERVER_PASSWORD` | empty | Join password; empty means open |
| `MAX_PLAYERS` | `20` | Player cap, passed on the launch command |
| `GAME_PORT` / `PINGER_PORT` / `QUERY_PORT` | `7777` / `7778` / `27015` | UDP ports; `PINGER_PORT` must be `GAME_PORT + 1` |
| `TZ` | `UTC` | IANA timezone for logs, schedules and countdowns |
| `MOD_IDS` | unset | Ordered Workshop ids; see [Mods](#mods) |
| `MOD_COLLECTION_ID` | unset | One public Workshop collection; mutually exclusive with `MOD_IDS` |
| `RESTART_SCHEDULE` | unset | Local `HH:MM` restart times |
| `MAINTENANCE_PLAYER_POLICY` | `immediate` | `immediate`, `empty` or `defer` |
| `DISCORD_WEBHOOK_URL` | unset | Optional event webhook; use `DISCORD_WEBHOOK_URL_FILE` for a mounted secret |
| `BACKUP_ENABLED` / `BACKUP_INTERVAL` / `BACKUP_RETENTION` | `true` / `21600` / `7` | Scheduled backups: every 6 h, keep 7 |

Two rules explain the rest:

- **Unset is not empty.** A variable you do not set never touches the INI files,
  so hand-edited settings survive. `MOD_IDS=` (empty) is an explicit request to
  remove managed mods; leaving it out preserves the list.
- **Only the mapped keys are written.** Everything else in `ServerSettings.ini`
  and `Engine.ini` is yours. The upstream
  `CONANEXILES_<File>_<Section>_<Key>` override still works for any other key.

A minimal `.env`:

```dotenv
ADMIN_PASSWORD=<a long random value>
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

Full reference, accepted ranges, presence semantics and the INI mapping:
[docs/configuration.md](docs/configuration.md).

## Mods

Pick **one** source of truth. Setting both is a configuration error.

```dotenv
# A public Workshop collection (no Steam account or API key needed)
MOD_COLLECTION_ID=3051482503
```

```dotenv
# Or an explicit ordered list
MOD_IDS=880454836,1369802940
```

The author's collection order is preserved (`sortorder`, gaps included), never
sorted by id or popularity. Nested collections, wrong-app items and private or
removed items are reported explicitly; they never silently shrink your stack.
Clearing an existing set requires `MOD_ALLOW_EMPTY=true`, and skipping an
unusable item requires `MOD_SKIP_UNAVAILABLE=true`.

Preview a collection without touching the running world:

```bash
docker compose exec conan conand mods collection 3051482503
docker compose exec conan conand mods status --json
docker compose exec conan conand mods plan
```

A failed activation keeps the previous generation and the server keeps running on
it. A mod that downloads is not proof it is compatible with Legacy or with your
other mods — test a new stack on a copy of the world with a modded client before
switching the live server.

More: [docs/mods.md](docs/mods.md).

## Automation

```dotenv
TZ=America/Chicago
RESTART_SCHEDULE=06:30,18:30
RESTART_DAYS=mon,wed,fri
MAINTENANCE_WARN_MINUTES=15,5,1
MAINTENANCE_PLAYER_POLICY=empty
MAINTENANCE_MAX_DEFER_SECONDS=3600
```

- Times are wall time in `TZ`. Spring-forward times are skipped; fall-back times
  run once. A slot missed while the container was down is not replayed.
- `immediate` restarts at the due time, exactly like the old update behaviour.
- `empty` waits for an empty server up to the deadline, then requeues once and
  skips unless `MAINTENANCE_FORCE_AFTER_DEFER=true`.
- `defer` waits for the next scheduled slot if players are online; it never
  forces a restart with players on.
- An unknown or stale player count is **not** treated as zero.
- Countdowns are broadcast over RCON only when RCON is enabled privately. The
  port is never published by a shipped compose file.

```bash
docker compose exec conan conand maintenance status --json
docker compose exec conan conand maintenance request --reason "emergency patch"
docker compose exec conan conand maintenance cancel
```

Optional Discord notifications, off unless a webhook is set:

```dotenv
DISCORD_WEBHOOK_URL_FILE=/run/secrets/discord_webhook
DISCORD_EVENTS=ready,maintenance,countdown,update,mods,backup,crash,stopped
```

`conand notify test` is a dry run; `conand notify test --yes` sends exactly one
message. The URL never appears in logs or status output. More:
[docs/automation.md](docs/automation.md) · [docs/notifications.md](docs/notifications.md).

## Backups

| Path | Contents | Keep |
| --- | --- | --- |
| `/conanexiles` | Game install, world database, INIs, mods | **yes** |
| `/wine` | Wine prefix | yes (recreating is slow, not harmful) |
| `/backups` | World archives | yes |

The default compose file uses named volumes `legacy_data`, `legacy_wine` and
`legacy_backups`.

```bash
docker compose exec conan conand backup --reason manual
docker compose exec conan conand backups list
docker compose exec conan conand backups verify /backups/<archive>.tar.gz
docker compose stop
docker compose run --rm conan restore /backups/<archive>.tar.gz --yes
```

Restore only works with the server stopped and always writes a `pre-restore`
safety archive first.

**Container image vs game files.** Pulling a new image does not update the game;
pulling the game does not update the image. The runtime updates the game itself:
`AUTO_UPDATE=true` checks Steam every 30 minutes, stops the server, backs up,
downloads, verifies and starts again. To do it by hand:

```bash
docker compose exec conan conand update --check
docker compose exec conan conand update
docker pull ghcr.io/porkmagus/conanexileslegacy:latest
docker compose up -d
```

> [!WARNING]
> **Never run `docker compose down -v` on a server you care about.** It deletes
> the volumes, including the world. `down` without `-v` is safe.

Full procedure: [docs/backups-and-restore.md](docs/backups-and-restore.md).
Moving from the upstream image or from v1.0: [docs/migration.md](docs/migration.md).

## Offsite backups

Optional, off by default, and an extension of the same verified archive — not a
second backup system. Point it at any S3-compatible bucket and, if you want,
encrypt the copy with `age` before it leaves the host:

```dotenv
BACKUP_REMOTE_ENABLED=true
BACKUP_REMOTE_ENDPOINT=https://s3.us-east-1.amazonaws.com
BACKUP_REMOTE_BUCKET=my-conan-backups
BACKUP_REMOTE_PREFIX=conan-legacy/prod
# optional
BACKUP_ENCRYPTION_ENABLED=true
BACKUP_ENCRYPTION_RECIPIENT_FILE=/run/secrets/age_recipient
BACKUP_ENCRYPTION_IDENTITY_FILE=/run/secrets/age_identity
```

The completion manifest is written last, a retry of the same bytes is
idempotent, a different object under the same key is refused, and the local
queue survives restarts. Remote retention is a separate, opt-in, dry-run-first
operation.

```bash
docker compose exec conan conand backups remote status
docker compose exec conan conand backups remote list
docker compose exec conan conand recovery plan <backup-id>
docker compose stop
docker compose run --rm conan backups remote restore <backup-id> --yes
docker compose start
```

On a brand-new, empty volume, add `--install` and start the container only after
the restore. What comes back from the archive and what is re-downloaded from
Steam is spelled out in
[docs/remote-backup.md](docs/remote-backup.md#restore).

## Monitoring and operations

Read-only metrics, resource warnings and the operator commands are all optional
and add no published port:

```dotenv
METRICS_ENABLED=true
METRICS_BIND=127.0.0.1
RESOURCE_DISK_WARN_PERCENT=15
```

```bash
docker compose exec conan conand metrics
docker compose exec conan conand doctor --json
docker compose exec conan conand diagnostics export --output /backups/diag.tar.gz
docker compose exec conan conand storage status
docker compose exec conan conand crash-brake status
```

Metric names, semantics and a working Prometheus scrape/alert example:
[docs/monitoring.md](docs/monitoring.md). Command contracts, JSON schemas and
exit codes: [docs/operations-cli.md](docs/operations-cli.md).

An optional [`examples/metrics/`](examples/metrics/) stack scrapes over a
dedicated Docker network; [`examples/s3-offsite/`](examples/s3-offsite/) is a
complete encrypted-offsite deployment; [`examples/resource-limits/`](examples/resource-limits/)
shows CPU, memory and file-descriptor caps.

## Help

| Symptom | First thing to check |
| --- | --- |
| Container exits with code 78 | Configuration. The log lists every bad value; `ADMIN_PASSWORD` is the usual one. |
| `installing` for a long time | Steam connectivity and disk space. `conand status` shows the build being fetched. |
| `starting` but never `ready` | A mod failing to load, a port conflict, or a very large world. Check the game log tail and `conand status`. |
| Scheduled restart did not run | `conand maintenance status --json`; a slot missed while the container was down is deliberately skipped. |
| Collection fails to resolve | Make it public, or use `MOD_IDS`. Existing mods keep running unless this is a fresh install. |
| Mods missing after a restart | `MOD_IDS` is set and the list changed, or it was cleared. `conand mods status` shows the active generation. |
| Save not confirmed on stop | The server exited before writing. The newest backup is the fallback; raise `SHUTDOWN_TIMEOUT` if it recurs. |

```bash
docker compose logs --tail 100 conan
docker compose exec conan conand status --json
docker compose exec conan conand backups list
```

A healthy server is not a server-browser listing. **Direct connect works with the
three UDP ports forwarded; a public listing additionally needs WAN forwards at
your edge.** This project cannot create those and does not promise them.

## Documentation

| Start | Configure | Manage | Recover |
| --- | --- | --- | --- |
| [Documentation map](docs/index.md) | [Configuration reference](docs/configuration.md) | [Mods and collections](docs/mods.md) | [Backups and restore](docs/backups-and-restore.md) |
| [Architecture](docs/architecture.md) | [Security and secrets](docs/security.md) | [Automation and schedules](docs/automation.md) | [Troubleshooting](docs/troubleshooting.md) |
| [Offsite backups](docs/remote-backup.md) | [Monitoring](docs/monitoring.md) | [Operator CLI](docs/operations-cli.md) | [Notifications](docs/notifications.md) |
| [Release checklist](docs/release-checklist.md) | [Migration](docs/migration.md) | [Release runbook](docs/release-runbook.md) | [v1.3 handoff](docs/development/v1.3-release-handoff.md) |
| [Portable bundles](docs/portable-bundles.md) | [Profiles and config UX](docs/profiles.md) | [Mod locks](docs/mod-locks.md) | [Compatibility](docs/compatibility.md) |
| [Benchmarks and soak](docs/benchmarks.md) | | | |

Development evidence and the v1.1 design contract live under
[docs/development/](docs/development/).

## Project

**Status: v1.2 released, v1.3 in development.** `1.2.0` (promoted byte-for-byte
from `1.2.0-rc.1` on 2026-12-12) is the current image and `latest` points at the
same digest, `sha256:450d4e3b90db…`. `1.1.0` and `1.0.0` remain published and
pullable. The v1.1 runtime was exercised against the real Legacy depot on a
native AMD64 host for install, configuration, Workshop, restart, crash recovery,
save-on-stop and backup/restore; the v1.2 runtime adds encrypted offsite backups,
remote restore, metrics, doctor/diagnostics and storage management. **v1.3 is not
published**: it adds portability/bundles, mod locks, profiles, admin/repair, a
recovery drill and the Ubuntu 26.04 / Wine 10 / Python 3.14 runtime on
`feat/v1.3-portability-maturity`. Its gates — including the native AMD64 client,
real-provider migration and a 24 h soak — are listed in the
[v1.3 evidence log](docs/development/v1.3-evidence.md) and the
[v1.3 handoff](docs/development/v1.3-release-handoff.md). Open v1.1 acceptance
items are not code claims: a collection-backed live server joined by a modded
Legacy client (V2), a real Discord delivery (V5), and a public server-browser
listing. No gate is silently promoted to passed.

- **Support:** [GitHub issues](https://github.com/porkmagus/conanexileslegacy/issues).
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) — tests first, one
  subsystem per commit.
- **Security:** [SECURITY.md](SECURITY.md) — private advisory, not a public issue.
- **License:** MIT. Original image and configuration mechanism by Paul Steinlechner
  ([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles));
  see [LICENSE](LICENSE) and [UPSTREAM.md](UPSTREAM.md).
- **Artwork:** original vectors in [assets/](assets/README.md), MIT, no game art.

Conan Exiles is a trademark of Funcom. This is an unofficial community project,
not affiliated with or endorsed by Funcom. No game files are distributed: the
server is downloaded from Steam at runtime under Steam's terms.
