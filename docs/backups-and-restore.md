# Backups and restore

Your world lives in SQLite databases under
`/conanexiles/ConanSandbox/Saved`. A backup is a checksummed archive of those
databases, the server configuration, and the mod metadata needed to rebuild the
same server.

## Why not `cp game.db`

Conan keeps the database open, often in WAL mode, and writes while players are
online. Copying the file at the wrong moment captures a torn page set: the copy
opens, then fails integrity checks or silently loses the last minutes. This
runtime uses SQLite's own backup API, which produces a consistent snapshot of a
database another process has open, then runs `PRAGMA quick_check` on the copy.

If the database cannot be opened (for example because the volume is read-only)
the runtime refuses to write a backup rather than produce a plausible-looking
corrupt file.

## What is in an archive

```
manifest.json                  schema, timestamp, build id, mod ids, per-file sha256
Saved/game.db                  consistent SQLite snapshot (plus any other world DBs)
Saved/game.db (…-wal removed)  a snapshot never carries -wal/-shm sidecars
Saved/Config/WindowsServer/*.ini
Mods/modlist.txt
.conand/mods/gens/*/manifest.json
```

Not included, on purpose: logs, `game_backup_*.db` autosaves (large, and the
game already rotates them), the game install, and the Wine prefix. Passwords are
never copied into an archive; a backup is not a secrets store.

`game_backup_*.db` files inside `Saved` are excluded because the game writes its
own autosaves next to the world database. If you want them preserved too, copy
them out before they rotate.

## Schedule and retention

| Variable | Default | Meaning |
| --- | --- | --- |
| `BACKUP_ENABLED` | `true` | Enable scheduled backups |
| `BACKUP_INTERVAL` | `21600` | Seconds between backups (6 h) |
| `BACKUP_RETENTION` | `7` | Archives kept; older ones are pruned |

Backups also run:

- before an update (`pre-update`),
- on container stop (`shutdown`) when a world exists,
- before a restore (`pre-restore`, mandatory).

A backup is skipped when there is no world database yet, so a first start does
not fill the volume with empty archives. Every archive is written to a temporary
file, fsynced, renamed into place, and given a `.sha256` sidecar; a crash during
a backup leaves no half-archive with a valid-looking name.

Disk space is checked before writing. If `/backups` is full the runtime logs an
error and keeps the newest known-good archive instead of deleting it.

## Commands

```bash
# take one now
docker compose exec conan conand backup --reason manual

# list, newest first
docker compose exec conan conand backups list

# verify the checksum and the manifest
docker compose exec conan conand backups verify /backups/conanexiles-20260101T120000Z-manual.tar.gz
```

Archives are mode `0600` inside `/backups`. Copy them off the host regularly;
a backup on the same disk as the world is not a disaster plan.

The runtime can do that copy for you: see
[remote-backup.md](remote-backup.md) for optional S3-compatible offsite uploads,
client-side `age` encryption, remote retention and restore onto a clean volume.
Every archive carries a content-derived `backup_id` so the same file has the same
identity locally and offsite; archives written by v1.0/v1.1 derive one when
read.

## Restore

Restore is deliberately manual and requires a stopped server:

```bash
# 1. stop the server (this also writes a shutdown backup)
docker compose stop

# 2. inspect what the archive contains, without changing anything
docker compose run --rm conan restore /backups/<archive>.tar.gz

# 3. apply it
docker compose run --rm conan restore /backups/<archive>.tar.gz --yes

# 4. start
docker compose start
```

What `--yes` does, in order:

1. verifies the archive's SHA-256 sidecar and every manifest entry,
2. refuses if a lifecycle lock is held (server still running),
3. validates every archive member: no absolute paths, no `..`, no links or
   devices, only regular files and directories,
4. extracts to a scratch directory and runs `PRAGMA quick_check` on each database
   inside — a corrupt world never reaches your volume,
5. writes a `pre-restore` archive of the current state and aborts if that fails,
6. replaces files atomically, removing stale `-wal`/`-shm` sidecars for each
   database,
7. re-runs `quick_check` on the restored databases.

An interrupted restore cannot leave a half-applied world silently: the scratch
directory is separate, each file replacement is atomic, and the pre-restore
archive is the recovery point. If the container dies mid-restore, run the restore
again (it is idempotent) or restore the `pre-restore` archive.

`--allow-unverified` exists for archives whose sidecar was lost. It is not a
convenience flag: without a checksum the restore cannot prove the archive is
intact, and it says so in the log.

## Disaster recovery

You have a container, a volume, and no world database:

```bash
docker compose up -d          # creates an empty volume, starts installing
docker compose stop
docker compose run --rm conan restore /backups/<newest>.tar.gz --yes
docker compose start
```

If the only copy is offsite, do not start the server at all: restore the remote
backup into the empty volume first (it installs the Legacy depot only when you
pass `--install`), then start it. [remote-backup.md](remote-backup.md) has the
exact sequence.

You have only the archives, no container:

```bash
docker run --rm -v conanexileslegacy_legacy_backups:/backups \
  -v conanexileslegacy_legacy_data:/conanexiles \
  --entrypoint /usr/local/bin/conand ghcr.io/porkmagus/conanexileslegacy:1.0.0 \
  backups list
```

(Run restore the same way with `restore … --yes`. The restore command needs the
lifecycle lock to be free, which is why the container must be stopped.)

## Rolling back an update

Updates already write a `pre-update` archive. If a new build breaks something:

```bash
docker compose stop
docker compose run --rm conan restore /backups/<pre-update archive> --yes
docker compose start
```

Verify the build id that the restored world expects before starting:

```bash
docker compose run --rm conan status --no-query
```

The install on disk stays at the new build; the world is what gets rolled back.
If you also need the old binaries, that is a Steam depot question, not a
backup question — and Steam only serves the current Legacy build.

## Testing your backups

A backup you have never restored is a hope. Once, on a disposable copy:

```bash
docker compose -p conan-test -f examples/bind-mount/docker-compose.yml up -d
# restore an archive from the real server into the test stack
# connect with a Legacy client and look at the world
docker compose -p conan-test down -v
```
