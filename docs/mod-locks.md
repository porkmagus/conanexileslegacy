# Reproducible modpacks and lockfiles

A modlist says *which ids* to load. A lockfile says *which bytes* were loaded.
Conan's Workshop items can change upstream, and Steam does not promise that an
old revision stays downloadable, so the two questions are kept separate:

| Artifact | Command | Answers |
| --- | --- | --- |
| Intent (ids) | `conand mods export --ids-only` | "load these items, in this order" |
| Hash lock | `conand mods lock` | "these exact paks, this exact order" |
| Bytes | `conand server export --include-mod-paks` | "here is a copy of the paks" |

A lockfile is data. It never contains shell syntax, host paths or credentials,
and it is never executed.

## Taking a lock

```sh
conand mods status --json          # what is active now
conand mods lock                   # writes .conand/mod-locks/<generation>.json
conand mods lock --output /backups/pack.json
```

The default destination is inside the data volume, which is what makes the lock
useful: cleanup reads that directory and will not delete a generation it pins.

## Format

```json
{
  "schema": 1,
  "kind": "conand-mod-lock",
  "created_at": "2026-12-12T02:00:00Z",
  "runtime_version": "1.3.0",
  "game_build": "1234567",
  "generation": "9f1c2ab34d56",
  "source": { "kind": "collection", "collection_id": 3051482503 },
  "ids": [111111111, 222222222],
  "paks": [
    {"id": 111111111, "path": "mod_a.pak", "sha256": "…64 hex…", "size": 1234567}
  ]
}
```

* `ids` is the load order. A reorder is a change even when every hash matches.
* `paks` is the observed content, not a download request.
* `generation` is the same content hash the runtime uses for its immutable
  generation directory.
* `source.collection_id` records where the ids came from, when they did.

`conand mods compare LOCK` is read-only: it reports missing, changed, extra and
order differences and exits `0` only on an exact match.

## Pinned mode

Set `MOD_LOCK_FILE` to a lock's path. The runtime then:

1. uses the lock's `ids` as the selection (it is mutually exclusive with
   `MOD_IDS` and `MOD_COLLECTION_ID`),
2. verifies every staged pak's name, size and SHA-256 **before** the first file
   is materialised,
3. refuses a mismatch and leaves the previous generation active.

```sh
MOD_LOCK_FILE=/conanexiles/.conand/mod-locks/9f1c2ab34d56.json
```

A pinned start never "unlocks itself" because Steam now serves different bytes.
The log says which pak differs; the active world keeps the set it had. If the
upstream change is wanted, take a new lock and point `MOD_LOCK_FILE` at it.

Precedence, in order: `MOD_LOCK_FILE` (ids + hashes) → `MOD_IDS` or
`MOD_COLLECTION_ID` (ids only) → no variable (leave `modlist.txt` alone).
Combining a lock with `MOD_IDS` or `MOD_COLLECTION_ID` is a configuration
error rather than a silent winner.

## Import and rollback

```sh
# Activate exactly the generation a lock records, if those bytes are retained.
conand mods import /backups/pack.json --dry-run
conand mods import /backups/pack.json --yes

# Or name the generation directly.
conand mods rollback --generation 9f1c2ab34d56 --dry-run
conand mods rollback --generation 9f1c2ab34d56 --yes
```

Both commands:

* refuse while the lifecycle lock is held (never hot-swap files under a running
  game),
* re-verify the generation's manifest against its own content hash, every file's
  size and SHA-256 before switching,
* write a `pre-mod-rollback` world backup first when a world exists,
* rewrite `modlist.txt` atomically.

`conand mods import` also answers the honest question: if the generation is not
retained, it reports that the exact bytes are unavailable and prints
`MOD_IDS=…` so you can either re-download the ids (accepting whatever Steam
serves now) or restore a bundle that contains the paks.

## Retention and disk

* The active generation is always protected.
* A generation referenced by any lock in `.conand/mod-locks/` is protected from
  `MOD_KEEP_GENERATIONS` pruning and from `conand storage cleanup`.
* Locks are never deleted automatically. Each retained generation costs its pak
  size on disk; remove a lock file (and then run `conand storage cleanup`) when
  you no longer need that exact set.
* `MOD_KEEP_GENERATIONS` still bounds unpinned history.

## What a lock does not promise

Hashes prove identity, not compatibility. A locked pak can still be incompatible
with a newer game build, or with another mod. The lock's job is to make "the
same bytes" reproducible; compatibility is what the game's own log and a real
client test answer.

## Tested behaviour

The unit suite covers deterministic serialisation, hash and order mismatches,
pinned refusal with the previous generation intact, rollback of a retained
generation, refusal while the server runs, tampered paks and manifests, and
cleanup protection. Native behaviour (the game actually loading a rolled-back
set) remains a client-acceptance gate.
