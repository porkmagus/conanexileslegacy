# Disposable acceptance stack

A throwaway stack for the gates that need a real host and a real client: fresh
install, v1.2 world upgrade, modded join, RCON, and a soak. It uses its own
project name, its own volumes and non-default ports, so it can run beside a real
server without touching it.

**Never** point this at production volumes, and never run it on a host you have
not been authorised to disrupt.

## Prerequisites

- Linux `linux/amd64` with Docker Engine 24+ and Compose v2+.
- ~25 GB free disk, three free UDP ports: `7877/udp`, `7878/udp`, `27115/udp`.
- A Legacy (UE4) client. Enhanced clients cannot join.
- For the upgrade test: a **copy** of a real v1.2 world, config and Wine prefix.

## Start

```sh
cd docs/development/acceptance
export ADMIN_PASSWORD='acceptance-password-1'
export CONAND_ACCEPTANCE_IMAGE=ghcr.io/porkmagus/conanexileslegacy:1.3.0-rc.1

docker compose -f compose.yml up -d
docker compose -f compose.yml logs -f conan
```

Wait for `state: ready`. Then:

```sh
docker compose -f compose.yml exec conan conand status --json | python3 -m json.tool
docker compose -f compose.yml exec conan conand doctor --json | python3 -m json.tool
```

`doctor` now reports **Image provenance** from `/etc/conand-image.json`, so the
running container states the base digest it was built from.

Connect a Legacy client to `Direct Connect` → `<host-ip>:7877`. Create a
character, disconnect, reconnect as the same character.

## Compare against the published v1.2

Run the same stack twice, one image at a time, and keep the numbers:

```sh
# baseline
CONAND_ACCEPTANCE_LABEL=v1.2 CONAND_ACCEPTANCE_IMAGE=ghcr.io/porkmagus/conanexileslegacy:1.2.0 \
  docker compose -f compose.yml up -d
# ... measure, then
docker compose -f compose.yml down          # NOT -v

# candidate
CONAND_ACCEPTANCE_LABEL=v1.3 CONAND_ACCEPTANCE_IMAGE=ghcr.io/porkmagus/conanexileslegacy:1.3.0-rc.1 \
  docker compose -f compose.yml up -d
```

Clean volumes between runs (`down -v`) unless you are testing an upgrade; see
below. Record for each: cold install minutes, `state: ready` time, idle RSS and
CPU after ten minutes, and image digest.

## Upgrade a real v1.2 world

Stop the source stack first. Copy the volume into the acceptance project:

```sh
docker run --rm -v <source_data>:/from:ro -v conanexiles-acceptance_acceptance_data:/to \
  busybox sh -c 'cd /from && cp -a . /to/'
docker run --rm -v <source_wine>:/from:ro -v conanexiles-acceptance_acceptance_wine:/to \
  busybox sh -c 'cd /from && cp -a . /to/'
```

Start the candidate and join with the same character. Stop cleanly, restart, join
again. Then test rollback with **untouched copies** of the original world and
prefix — not the ones the candidate has already migrated.

## Modded join, RCON and recovery

```sh
docker compose -f compose.yml exec conan conand mods apply
docker compose -f compose.yml exec conan conand mods lock
docker compose -f compose.yml exec conan conand mods status --json
docker compose -f compose.yml exec conan conand admin players
docker compose -f compose.yml exec conan conand server export --output /backups/acc.tar.gz
```

Add `RCON_ENABLED=true` and a strong `RCON_PASSWORD` to the stack environment to
exercise `admin` and countdowns. RCON is never published; use `exec`.

## Soak

```sh
tools/soak.py --duration-hours 24 --interval 60 --out acceptance-soak.jsonl \
  --status-cmd "docker compose -f docs/development/acceptance/compose.yml exec -T conan conand status --json"
tools/soak.py --summarise acceptance-soak.jsonl --require-ready 0.99
```

24 h minimum, 72 h preferred, with one scheduled restart and the normal backup
interval. Record the ready fraction, every non-`ready` state, crashes, and RSS
trend.

## Teardown

```sh
docker compose -f compose.yml down        # keeps the volumes and backups
docker compose -f compose.yml down -v     # destroys them, on purpose
```

Copy anything you need out of `acceptance_backups` first. The `-v` here is safe
because these volumes are disposable; it is never safe on a real server.

## What this stack does not prove

It does not test performance on your production hardware, a public server-browser
listing, or anything about Enhanced. A successful run is acceptance evidence for
the exact image digest and host you used — record both.
