# Portable server bundles and importing another installation

Two workflows share one safety model:

* **`conand migrate …`** reads a directory or archive produced by another Legacy
  installation and copies the *portable* parts — world databases, the
  `WindowsServer` config and the mod selection — into this container's volumes.
* **`conand server export|inspect|import …`** produces and consumes one
  versioned bundle with a manifest and per-file SHA-256.

Neither workflow ever copies the Steam game depot, the Wine prefix, runtime
credentials or generated caches. A bundle is not a backup archive: backups are a
point-in-time snapshot for *this* server, a bundle is a portable description of
the parts that make a world yours.

## Command summary

```sh
# Read-only. Nothing is created, changed or extracted next to the source.
conand migrate inspect /import --json
conand migrate plan /import --json

# Import. Without --yes this is exactly `plan`.
conand migrate import /import --yes
conand migrate import /import --yes --install   # also fetch the Legacy depot

# Bundles
conand server export --output /backups/server-export.tar.gz
conand server inspect /backups/server-export.tar.gz
conand server import /backups/server-export.tar.gz --dry-run
conand server import /backups/server-export.tar.gz --yes
```

All three import paths (migrate, server import, and a plain `--dry-run`) print
the target path. `inspect` and `plan` are read-only by construction: they open
the source, hash and size it, and compute the required disk space. They never
create the target world, touch permissions or change configuration.

## What is recognised

The runtime looks for a `Saved` directory containing a `game.db`. It checks the
common shapes first, then does a bounded search (depth 4, symlinks not
followed) for a directory named `Saved` that holds a database:

| Shape | Where the portable parts are |
| --- | --- |
| This image / the original Docker image | `ConanSandbox/Saved` |
| Windows Dedicated Server Launcher | `ConanExilesDedicatedServer/ConanSandbox/Saved` |
| LinuxGSM | `serverfiles/ConanSandbox/Saved` |
| Pterodactyl/Pelican-style volume | `ConanSandbox/Saved` |
| An arbitrary export | any nested `…/ConanSandbox/Saved` within the bound |
| A conand bundle | `conand-bundle.json` plus `Saved/` and `Mods/` |

**These are layout shapes, not product certifications.** A hosting provider's
export is only importable when its files match one of these shapes, and it is
only *validated* to the extent that the plan reports it. No provider-specific
export format is claimed to be tested.

If more than one plausible `Saved` tree is found, the import refuses and asks
for the exact path. Guessing between two worlds is how data is lost.

### Legacy evidence

A source is accepted when:

* its `steamapps/appmanifest_443030.acf` declares app `443030` and the
  `conan-exiles-legacy` branch, or
* it contains the Legacy shipping executable, or
* the operator passes `--attest-legacy` after confirming the world came from
  Conan Exiles Legacy (UE4).

A manifest that declares a different branch (for example `public`) or a
different app id is **rejected**: an Enhanced or public-branch world is not
compatible with this image, and silently converting it would be worse than
refusing.

`.db` sidecars are ignored. Each database is copied through SQLite's backup API,
so a consistent page-level snapshot is taken and the destination has no stale
`-wal`/`-shm` files.

## Preparing a source

The source must be a **stopped, consistent snapshot**. The runtime cannot know
whether the copy you mounted was taken while the game was writing.

* Docker volume: stop the old container first (`docker compose stop`), then copy
  or bind-mount the volume.
* Windows DSL: stop the server, then copy
  `ConanExilesDedicatedServer/ConanSandbox/Saved` (and `…/Mods/modlist.txt` if
  you want the selection).
* Hosting provider: use its export/download feature; if the provider only
  offers live copies, stop the server first.

If raw SQLite files with a non-empty `-wal` are present, that is evidence of a
live copy: take a real snapshot instead. The import runs `PRAGMA quick_check` on
every staged database before it replaces anything.

## What an import does, step by step

1. Refuses if the lifecycle lock is held (the server is running).
2. Checks free space (source bytes × 1.2 + 64 MiB).
3. Writes a **pre-import safety archive** when a world already exists
   (`conanexiles-<stamp>-pre-import.tar.gz`, verified like any backup).
4. Writes `portable-import.json`, then copies `Saved/*.db`,
   `Saved/Config/WindowsServer/*.ini` and the modlist into the target.
5. Rewrites modlist entries it recognises (`…/.conand/mods/gens/<id>/…`) to the
   local generation directory. Absolute paths from another host are reported,
   never silently invented.
6. Re-runs `PRAGMA quick_check` on the imported databases.
7. Clears the journal.

If anything fails, the journal records the phase and the import restores the
safety archive (or, on a fresh volume, removes exactly the files it created).
The original source is never modified: archives are extracted into a temporary
directory, and a directory source is only read.

## Exports

The default export is **secret-free**: `AdminPassword`, `RconPassword` and
`ServerPassword` are blanked and listed under `secrets.omitted_keys` in the
manifest, so you know what to re-supply through the environment. Secrets are
only included when you ask for it *and* encrypt the bundle:

```sh
conand server export --include-secrets \
  --encrypt-recipient age1… \
  --output /backups/server.tar.gz
```

That writes `server.tar.gz.age` and a `.sha256` sidecar. A plaintext bundle with
passwords is refused.

Optional mod payloads (`--include-mod-paks`) copy the active generation's
`.pak` files and manifests so the exact bytes can be restored without Steam.
**This is a private backup only**: Workshop content remains the property of its
authors, and a bundle containing mod paks must never be published or committed.

### Bundle layout

```
conand-bundle.json          manifest (schema, kind, build, branch, mod ids,
                            per-file sha256+size, secrets policy, notes)
Saved/game.db               SQLite snapshot
Saved/Config/WindowsServer/*.ini
Mods/modlist.txt
.conand/mods/gens/<id>/manifest.json
Mods/paks/<id>/<mod>/<pak>  only with --include-mod-paks
```

`conand server inspect` validates the manifest and every member without
extracting, and reports whether secrets or mod paks are inside.

## Examples

### Windows Dedicated Server Launcher export

```powershell
# Stop the server in the launcher first.
Compress-Archive -Path "C:\ConanExilesDedicatedServer\ConanExilesDedicatedServer\ConanSandbox\Saved" `
                 -DestinationPath "C:\exports\legacy-world.zip"
```

```sh
docker compose cp C:/exports/legacy-world.zip conan:/import/legacy-world.zip
docker compose exec conan conand migrate inspect /import/legacy-world.zip
docker compose exec conan conand migrate import /import/legacy-world.zip --yes
```

### Read-only mount in Portainer or Docker

```sh
docker run --rm -it \
  -v /srv/old-conan:/import:ro \
  -v conanexileslegacy_legacy_data:/conanexiles \
  -v conanexileslegacy_legacy_backups:/backups \
  ghcr.io/porkmagus/conanexileslegacy:latest \
  migrate inspect /import --json
```

In Portainer, add a bind mount `/srv/old-conan → /import` with the **read-only**
flag, then run `migrate inspect /import` from the container console. Remove the
mount afterwards; the import never needs it again.

### Export on one host, restore on another

```sh
# old host
docker compose exec conan conand server export --output /backups/to-go.tar.gz
docker compose cp conan:/backups/to-go.tar.gz ./to-go.tar.gz
docker compose cp conan:/backups/to-go.tar.gz.sha256 ./to-go.tar.gz.sha256

# new host (fresh volumes, no world yet)
docker compose cp ./to-go.tar.gz conan:/backups/to-go.tar.gz
docker compose exec conan conand server inspect /backups/to-go.tar.gz
docker compose exec conan conand server import /backups/to-go.tar.gz --yes --install
```

`--install` is deliberately separate: importing a world never downloads the
depot as a side effect.

## Limits and refusals

| Guard | Bound |
| --- | --- |
| Archive entries | 20 000 |
| Uncompressed size | 8 GiB |
| Compression ratio | 250:1 (plus 1 MiB slack) |
| Walk depth for a `Saved` tree | 4 |
| Ambiguous `Saved` trees | refused |
| Absolute/`..` paths, links, devices | refused |
| Duplicate or case-colliding names | refused |
| Malformed or wrong-schema manifest | refused |
| Non-Legacy branch/app id | refused |
| Import while the server runs | refused |

## Rollback

* The pre-import safety archive is a normal backup: restore it with
  `conand restore /backups/conanexiles-<stamp>-pre-import.tar.gz --yes`, or with
  `conand backups remote restore` if it was uploaded.
* Config-only rollback: `conand profile apply` writes a `config-<stamp>/`
  directory under `/backups` before it changes INI values; copy those files back
  to restore the previous configuration.
* A bundle import on an empty volume has no previous world to restore. The
  journal records exactly which files it created, and a failure removes them.
