# Migrating an existing server

Three migrations are covered:

1. from the upstream image (`alinmear/docker-conanexiles`),
2. from the first version of this fork (before the 1.0.0 rename),
3. from a server that ran as root to this non-root runtime.

A fourth path — importing a world from another installation or a hosting export,
with a dry run and a rollback journal — is documented in
[portable-bundles.md](portable-bundles.md).

## 2026-12 rename: repository, branch, image and volumes

The project left the fork and became `porkmagus/conanexileslegacy` on `main`. If
you deployed from an earlier checkout:

| Before | Now |
| --- | --- |
| repo `porkmagus/docker-conanexileslegacy` | `porkmagus/conanexileslegacy` (the old URL redirects) |
| branch `master` | `main` |
| image `conanexileslegacy:local` (built) | `ghcr.io/porkmagus/conanexileslegacy` (published) or the build overlay |
| root compose built locally | root compose pulls the image; `docker-compose.build.yml` builds |
| Portainer example at `examples/portainer/stack.yml` | `deploy/portainer/stack.yml` (same stack, no `env_file`) |
| Portainer example volumes `conan_data` / `conan_wine` / `conan_backups` | `legacy_data` / `legacy_wine` / `legacy_backups` |

**Volumes are the only part that can bite you.** The canonical compose file pins
`name: conanexileslegacy`, so a CLI deployment has always produced
`conanexileslegacy_legacy_*` volumes — those keep working if you rename your clone
directory. The earlier Portainer example used `conan_*` names prefixed with the
stack name instead.

If your world lives in the old Portainer volumes, either:

1. **Reuse them explicitly** — add to your stack (do not run both stacks at once):

   ```yaml
   volumes:
     legacy_data:
       external: true
       name: <stack>_conan_data
     legacy_wine:
       external: true
       name: <stack>_conan_wine
     legacy_backups:
       external: true
       name: <stack>_conan_backups
   ```

2. **Copy them once**, with the old container stopped:

   ```bash
   docker volume create conanexileslegacy_legacy_data
   docker run --rm      -v <stack>_conan_data:/from -v conanexileslegacy_legacy_data:/to      alpine sh -c 'cd /from && cp -a . /to/'
   ```

   Repeat for the Wine prefix and backups. Keep the originals until the new stack
   has run for a few days.

Anything that compares volume names or paths (backup tooling, your own scripts)
needs the same update.

**Do all of this on a copy first.** The procedure below never touches the
production server; cloning a volume is cheap compared to losing a world.

## Before you start

```bash
# on the old host
docker compose down                      # clean stop, so the world is saved
docker run --rm -v <old_volume>:/data -v "$PWD":/out alpine \
  tar -czf /out/world-before-migration.tar.gz -C /data .
```

Keep that tarball somewhere else until the new server has been played on for a
few days.

## 1. From the upstream image

Upstream kept everything in one volume mounted at `/conanexiles` (game install,
`ConanSandbox/Saved`, mods) plus a Redis instance for its master/slave mode.

What this project expects:

| Path | Required | Notes |
| --- | --- | --- |
| `/conanexiles` | yes | Same layout as upstream: install + `ConanSandbox/Saved` + `ConanSandbox/Mods` |
| `/wine` | recommended | A fresh prefix works; reusing the old one avoids a slow first start |
| `/backups` | optional | Point it at a new volume |

```yaml
services:
  conan:
    image: ghcr.io/porkmagus/conanexileslegacy:1.0.0
    volumes:
      - old_conan_data:/conanexiles
      - old_wine:/wine
      - conan_backups:/backups
```

Steps:

1. Stop the old container cleanly.
2. Point the new compose file at the existing volumes.
3. Set `ADMIN_PASSWORD`, `SERVER_NAME`, `PUID`, `PGID`, `TZ`.
4. Start once and watch the log. The install on disk is reused if its manifest
   and executable verify; otherwise the Legacy branch is downloaded again.
5. `conand status` must reach `ready`; connect with a Legacy client.

Notes:

- **Redis is gone.** The `redis` service and `CONANEXILES_MASTERSERVER` belong to
  the old architecture. Remove them. One container per server replaces
  multi-instance.
- **Supervisor is gone.** Do not override the entrypoint or command.
- **`CONANEXILES_PORT` / `CONANEXILES_QUERYPORT` / `CONANEXILES_CMDSWITCHES`** are
  no longer read. Use `GAME_PORT`, `QUERY_PORT`; command-line switches are
  derived from validated settings.
- `CONANEXILES_<File>_<Section>_<Key>` overrides still work exactly as before.
- The old image ran the game as root. See section 3.

### Upstream `-userdir` instances

If the old server used `CONANEXILES_INSTANCENAME=exiles0`, keep the variable and
the volume layout (`/conanexiles/ConanSandbox/<name>/Saved/...`). This mode is
supported for compatibility but is **not** covered by the test suite; preferred
design is one container and one volume per server, as in
[examples/multi-instance](../examples/multi-instance).

## 2. From the first version of this fork

Volumes `legacy_data` and `legacy_wine` are unchanged. What changes:

- `CONANEXILES_MODS` becomes `MOD_IDS` (same comma-separated semantics).
- `CONANEXILES_PORT`/`QUERYPORT` become `GAME_PORT`/`QUERY_PORT`.
- `CONANEXILES_SERVER_TYPE` is no longer read; a fresh install always gets a
  minimal `ServerSettings.ini` and the game applies its own defaults.
- VNC is gone. Use the game's own in-game admin panel.
- The healthcheck is now real (A2S), so a container that is still downloading
  reports `starting`.

The world, INIs and modlist are untouched by the upgrade. Mods installed by the
old controller keep working because the old `modlist.txt` is preserved when
`MOD_IDS` is unset; set `MOD_IDS` when you want the new generation system to take
over.

## 3. Root-owned volumes → non-root

The image runs the game as `conan` (PUID/PGID, default 1000/1000). The entrypoint
runs as root for exactly three jobs: map the user, adopt ownership of the four
mount points, and prove the target user can write. It never runs `chmod -R`, and
it never changes permissions of files it does not own the directory for.

What it does on first start:

1. `usermod`/`groupmod` `conan` to `PUID:PGID`.
2. For `/conanexiles`, `/wine`, `/backups`, `/opt/steamcmd`: scan for files whose
   owner or group differs; only if some exist run `chown -R` **on that mount
   point**.
3. Record the adopted ids in `/conanexiles/.conand/ownership.txt`. Later starts
   skip the scan entirely.
4. `setpriv --reuid/--regid --init-groups` and drop every capability before
   `conand` starts.

Practical notes:

- 20 GB of game files makes the one-time `chown -R` take a while. It is
  idempotent and skipped afterwards.
- On NFS/SMB volumes the chown may be refused. Set `SKIP_OWNERSHIP_FIX=true` and
  make the export own the files as `PUID:PGID` — the entrypoint still verifies
  write access and fails with a readable message if it is missing.
- Do not run with `PUID=0`. The entrypoint refuses: the game must not run as
  root.
- If you run the container with `user:` in compose (already unprivileged), the
  entrypoint skips all of the above and execs the runtime directly.

Verify after migration:

```bash
docker compose exec conan id
docker compose exec conan stat -c '%U:%G %n' /conanexiles/ConanSandbox/Saved
```

Both should show your `PUID:PGID`.

## 4. v1.0 → v1.1

v1.1 is additive. An existing v1.0 `.env` behaves identically: no scheduled
restart, no Discord call, no collection resolution, the same immediate update
behaviour and the same named volumes. You do not need to change anything.

To adopt the new features:

1. Pull the new image (or build the candidate) and start it with the same
   volumes. The runtime writes new files under `.conand/` only; it does not
   migrate or delete world data.
2. Pick one mod source: `MOD_IDS` (existing) or `MOD_COLLECTION_ID` (new). Never
   both. A collection is resolved on start; the first resolve writes
   `collection-cache.json`.
3. Add `RESTART_SCHEDULE` and, if you want players protected,
   `MAINTENANCE_PLAYER_POLICY=empty` or `defer`. `immediate` is the default and
   preserves the old behaviour.
4. Optionally set a Discord webhook. Use the file input
   (`DISCORD_WEBHOOK_URL_FILE`) if your deployment inspects environments.

Verify the migration on a disposable copy first:

```bash
docker compose exec conan conand status --json        # new keys, old values intact
docker compose exec conan conand mods status --json   # source=preserved or manual
docker compose exec conan conand maintenance status --json
docker compose exec conan conand notify status --json
```

Rollback is the v1.0 image against the same volumes. The new state files are
ignored by v1.0; the world database is the game's and is untouched by the
migration.

## Rolling back

Keep the old image tag and compose file until the new server has been validated.
Rollback is "stop the new stack, start the old one against the same volumes" —
the runtime never migrates data in place, it only writes the specific INI keys it
manages. Worlds are forward compatible with the old image because the database is
the game's, not ours.

## v1.1 → v1.2

No data migration is required. Existing volumes, archives, INI files, mod
generations and environment variables keep working; every v1.2 feature is
disabled by default.

```bash
docker compose pull          # or change the image tag
docker compose up -d
```

Then, only if you want the new capabilities:

1. **Offsite backups** — add `BACKUP_REMOTE_*` (and optionally
   `BACKUP_ENCRYPTION_*`) and recreate the container. Uploads begin with the next
   scheduled/manual/pre-update backup. Existing local archives are not
   re-uploaded automatically; use `conand backups list` and a manual restore/drill
   if you need old ones offsite.
2. **Metrics** — add `METRICS_*` and scrape `conan:9109` on a private network.
3. **Diagnostics** — add `LOG_FILE` if you want `--include-logs` to have content.

Rollback is symmetric: remove the new variables (or the `age` identity mount) and
the v1.1 behaviour returns. `age` can stay installed; it is inert unless
encryption is enabled. Old archives remain readable because the `backup_id` added
to the manifest is additive and derived when absent.

Do not point v1.2 at a v1.1 bucket prefix and enable retention on day one:
list and verify first, then set `BACKUP_REMOTE_RETENTION`.
