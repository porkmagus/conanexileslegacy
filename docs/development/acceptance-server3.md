# Acceptance run on server3 — 2026-12-11

> **Historical record.** This transcript is preserved exactly as it happened,
> including repository and branch names as they were on that date
> (`docker-conanexileslegacy`, `feat/production-readiness`). The project has
> since moved to `porkmagus/conanexileslegacy` on `main`; the old names redirect
> and the evidence itself is unchanged.

First run of this image against a real Legacy server. Everything below was
executed on the homelab host **server3** (`192.168.4.12`), a native AMD64 box,
with the production Enhanced server untouched and stopped.

## Environment

| | |
| --- | --- |
| Host | server3, Ubuntu 26.04, i5-12400 (6C/12T), 14 GiB, 915 GB NVMe |
| Docker | 29.10.1, Compose v5.8.1 |
| Stack | project `conan-legacy`, compose file from this repo at commit `2f38633` |
| Ports | game 7800/udp, pinger 7801/udp, query 27016/udp published; RCON 25576/tcp bound but **not** published |
| Runtime user | `PUID=1000`, `PGID=1000` |
| TZ | `America/Chicago` |
| Mods | none for the final state; Pippi `880454836` for the mod test |

Nothing on the host's existing `~/conan-server` stack, its systemd units, its
panel or its ports (7777/7778/27015) was read, stopped or changed.

## Result

| Gate | Result | Evidence |
| --- | --- | --- |
| G1 fresh anonymous Legacy download | **pass** | build `24269196`, branch `conan-exiles-legacy`, `BetaKey` in the manifest, depot 4 528 535 818 bytes, `ConanSandboxServer-Win64-Shipping.exe` 92 MB, marker matches. `state: installing` 01:51:55 → `steam update verified` 01:52:59 (44 s) |
| G2 Legacy client connect | **pass (connection)** | owner connected from a Legacy client: `PreLogin` → `User [6409b68c…] logged in` → `BaseGameMode.StartLogin` → `Telling client to start Character Creation.`; A2S reported `players=1/20` while connected. Character creation and a reconnect were not exercised |
| G3 configuration mapping (live) | **pass** | `SERVER_NAME` echoed by A2S as `Legacy Acceptance`; `QUERY_PORT` bound by `SourceServerQueries on port 27016`; `GAME_PORT` in `[URL] Port=7800` and on the command line; `MAX_PLAYERS` verified at 20/20 only after the launch-switch fix; `ADMIN_PASSWORD`/`SERVER_PASSWORD` written and redacted in logs |
| G4 server-browser listing | **not testable on this host** | WAN ports for this stack are not forwarded, so a public listing cannot appear. The port surface was verified instead: `docker port` publishes 7800/udp, 7801/udp and 27016/udp on `0.0.0.0` and `[::]`; 25576/tcp is deliberately not published; `/proc/net/udp` inside the container shows 7800, 7801 and 27016 bound; the engine logs `Started SourceServerQueries on port 27016` and `Rcon ... on 25576` |
| G5 real Workshop stack | **mechanics pass**, client join pending | Pippi `880454836`: 26 MB `.pak` downloaded by SteamCMD, hashed into generation `35792eef620d`, referenced from `modlist.txt` as `Z:/conanexiles/.conand/mods/gens/…/Pippi.pak`, server booted to `ready` with `/Game/Mods/Pippi/…` assets loaded |
| G6 update + restart | **pass** | `conand update --check` → `{"installed":"24269196","available":"24269196","state":"current"}`; a container recreate reused the verified install with no download (`using verified install build=24269196`) and reached `ready` in 63 s |
| G7 crash / crash loop | **pass** | SIGKILL of the tracked game pid → `game process exited code=-9` → `restarting after backoff seconds=15 attempt=1` → `ready`, `crashes=1`; the loop cap itself is unit-tested |
| G8 save survives restart | **pass** | `docker compose stop` → `sending SIGINT` → `world saved on shutdown evidence=database write` → `runtime stopped clean_save=True`; after restart `WorldPersistence: Finished loading 11 actors in 1.3 seconds` |
| G9 volume migration + restore | **pass** | `conand backup` (22 files, checksummed), dry-run plan, `restore --yes` wrote a `pre-restore` safety copy first, applied, restarted, `Finished loading 12 actors`, mod generation intact |

### Orchestrator auto-heal interferes with the crash-loop brake

The first attempt at the five-crash test was cut short: after two backoffs the
container was restarted by the host's manager, and the crash counter reset.

```
Dec 11 09:20:00 arcane-edge-agent INF auto-heal restarted unhealthy container container=conan-legacy-conan-1
```

That is not a bug in the image: `degraded` is genuinely unhealthy, and Arcane
treats three failed healthchecks as a reason to restart. The restarted container
starts with a fresh crash history, so on a host with auto-heal the brake is reset
roughly every third crash.

The test above was run with `arcane-edge-agent` paused and the agent restored
afterwards. Both outcomes are now documented in `docs/troubleshooting.md`:
exclude the container from auto-heal, or accept outer restarts and rely on the
backups.

## Bugs this run found (all fixed and unit-tested)

1. **RCON could not talk to the real plugin** — Conan replies to auth with id 0
   and body `Authenticated.`, and answers commands with type 2 using the *auth*
   id. The client waited for its own id and timed out on a working session.
   After the fix, `help`, `listplayers` and `broadcast` answer correctly.
   `help` also confirmed the command set on Legacy: `shutdown`, `restart`,
   `listplayers`, `broadcast`, `kickplayer`, `banplayer`, `sql`,
   `SetServerSetting`, `validateallbuildings`, `whitelistplayer`.
2. **`MAX_PLAYERS` was not applied** — `[/Script/Engine.GameSession] MaxPlayers`
   in `Engine.ini` is parsed but not honoured by this build (A2S reported 0/40
   with the INI at 20). The `-MaxPlayers=` launch switch is authoritative and is
   now passed when the operator sets the variable.
3. **CLI backups written as root** — `docker compose exec` runs as root, so an
   operator backup was root-owned and the restore path (running as PUID) failed
   to read its own `.sha256` with a raw `PermissionError`. The CLI now drops to
   `PUID:PGID` when started as root, and unreadable archives produce a
   `BackupError` with an actionable hint instead of a traceback.

## Port surface (G4 substitute)

```
$ docker port conan-legacy-conan-1
7800/udp -> 0.0.0.0:7800      7801/udp -> 0.0.0.0:7801      27016/udp -> 0.0.0.0:27016
7800/udp -> [::]:7800          7801/udp -> [::]:7801          27016/udp -> [::]:27016

$ ss -ltnp | grep 25576          # nothing: RCON is not published
$ docker exec … python3 /proc/net/udp → [7800, 7801, 27016]
SourceServerQueries:Warning: Started SourceServerQueries on port 27016
LogRcon:Display: Rcon listen socket starting up using listen port 25576
```

A public server-browser entry additionally requires those UDP ports to be
forwarded at the WAN edge; server3 does not have them forwarded, so G4 stays
open by decision rather than by defect. A client on the LAN can use direct
connect today.

## Reproduce

```bash
git clone -b feat/production-readiness https://github.com/porkmagus/docker-conanexileslegacy.git
cd docker-conanexileslegacy
cp .env.example .env        # set ADMIN_PASSWORD; GAME_PORT=7800 QUERY_PORT=27016
docker compose -p conan-legacy up -d --build
docker compose -p conan-legacy exec conan conand status
```

## Teardown

```bash
docker compose -p conan-legacy down -v     # removes the three volumes
```

The stack is intentionally left running after this run so the owner can perform
G2/G4. It uses ~8–9 GiB of RAM on a 14 GiB host; stop it before starting another
game server.
