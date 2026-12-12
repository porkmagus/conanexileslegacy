# Troubleshooting

Start with the state, not with the last log line:

```bash
docker compose ps                    # health: starting / healthy / unhealthy
docker compose exec conan conand status
docker compose logs --tail 100 conan
```

`conand status` answers three questions at once: what the runtime thinks it is
doing, which build is installed versus available, and whether the query port
answered.

## State reference

| State | What it means | Normal? |
| --- | --- | --- |
| `bootstrapping` | reading configuration, checking the install | a second or two |
| `installing` | SteamCMD is downloading the Legacy branch | first start only, minutes to an hour |
| `preparing-mods` | workshop items are being staged | first start with mods, or after an update |
| `starting` | game process launched, waiting for the query port | 1–5 minutes typical |
| `ready` | A2S answered — the world is loaded | steady state |
| `degraded` | running but not answering, or the last automation step failed | needs attention |
| `updating` | planned maintenance: stop → backup → SteamCMD → verify | minutes |
| `stopping` | planned maintenance: save and exit | under a minute |
| `stopped` | clean exit | after `docker stop` |
| `failed` | startup refused | the container exits |

## Common failures

### `ADMIN_PASSWORD is required` / exit code 78

The configuration is invalid. `conand` prints every problem it found in one go.
Fix `.env` and start again. This is deliberate: a server with a placeholder admin
password is worse than a server that does not start.

### `SteamCMD returned no app info block` or `cannot read Legacy branch metadata`

SteamCMD could not reach Steam, or the app info output was truncated. The
container retries (`STEAM_RETRIES`) and then:

- if a **verified** install exists, it keeps running that install and logs
  `cannot reach Steam; keeping the current install`;
- if there is no verified install, it fails — there is nothing to run.

Check outbound HTTPS/UDP from the host; corporate proxies and DNS filtering are
the usual culprits. SteamCMD has no offline mode.

### `branch 'conan-exiles-legacy' is not present`

Steam no longer lists the legacy branch for app 443030, or the app id changed.
This project will never fall back to the public (Enhanced) branch: the build would
be incompatible with Legacy clients and clients would fail to connect with a
version mismatch. Investigate before changing anything.

### `the game install was left half-updated and cannot be verified`

The container died (or was killed) in the middle of an update. The journal file
`/conanexiles/.conand/update.json` says what was being installed.

- The runtime retries verification on every start and recovers automatically when
  the manifest and executable match the expected build.
- Otherwise it refuses to launch. Restore the `pre-update` archive, or complete
  the download with `docker compose run --rm conan update`, then start.

Never delete `update.json` to "make it start". That removes the only record of
what the install was supposed to be.

### Health says `unhealthy` during the first install

Expected. The image's `HEALTHCHECK` reports healthy only when the query port
answers (or during planned maintenance). `start_period` is one hour; a very slow
first download can exceed it. It does not affect the server; `conand status`
shows the truth.

### Server is `starting` forever, process alive

The game is running but never opened its query port. Usual causes:

- world still loading a very large save (check memory; 16 GB recommended),
- a mod that fails during load (look for the last mod file in the game log),
- a port conflict: another process owns UDP 7777 or 27015,
- the install is corrupt — `conand install` re-validates it.

`conand status` shows the query error. `ss -lunp | grep -E '7777|27015'` on the
host distinguishes a conflict from a stuck load.

### `cannot start Xvfb` / display errors

Wine needs an X display even for a headless server. The image ships Xvfb and
starts it on `:99`. If you set `XVFB_ENABLED=false`, Wine may fail to initialise
in ways that look like game bugs. Re-enable it unless you know your Wine build
does not need a display.

### `… is not writable by 1000:1000`

The volume ownership does not match `PUID`/`PGID` and the entrypoint could not fix
it (read-only mount, NFS root-squash, SMB without uid mapping). Options:

- set `PUID`/`PGID` to the owner of the files,
- fix the mount's ownership on the host,
- for network volumes you manage yourself: `SKIP_OWNERSHIP_FIX=true` and make the
  export present the right ids.

Do not `chmod 777` the volume.

### An orchestrator keeps restarting the container during a crash loop

Some managers act on Docker health: Arcane's edge agent (auto-heal),
Watchtower-style supervisors, or a Swarm/Kubernetes probe. `conand` reports
**unhealthy** in `degraded`, which is correct — the server is not serving — but a
manager that "heals" unhealthy containers will restart it, and that restart
resets the crash-loop brake.

Observed on the acceptance host:

```
INF auto-heal restarted unhealthy container container=conan-legacy-conan-1
```

With the agent paused, five consecutive kills produce the intended result:
`crash loop detected; automatic restarts stopped`, state `degraded`, container
alive. With auto-heal enabled, the brake is reset roughly every third crash.

Choose one deliberately:

- exclude this container from auto-heal where the manager allows it, so the
  brake and its log line survive for you to read; or
- keep auto-heal and accept that a genuine crash loop becomes an outer restart
  loop at the manager's cadence — the world is still protected by the scheduled
  and shutdown backups.

Either way the healthcheck is not the thing to "fix": during a backoff the
server really is unavailable.

### Container exits instead of restarting after a crash loop

By design. After five crashes within 30 minutes the runtime stops automatic
restarts and stays in `degraded`, so you can read the log instead of watching a
restart loop fill the disk. `docker compose restart conan` clears it — after you
have found the cause.

### `clean world save could not be confirmed`

The server exited before the world database was written. This is honest
reporting, not necessarily data loss: the game autosaves periodically
independently of the container. The newest scheduled backup is the safe fallback.

If it happens on every stop, the shutdown is being cut short: raise
`SHUTDOWN_TIMEOUT` and the compose `stop_grace_period`, and check that the game is
not stuck in a save (large worlds take longer).

### Mods are gone after a restart

`MOD_IDS` is set (managed mode) and the list changed, or it was set to empty.
Check `conand status` for the active generation. In preserve mode the runtime
never edits `modlist.txt`.

### `Workshop item N produced no .pak file`

Private, removed, or not a Conan mod. Anonymous SteamCMD cannot download it.
Remove the id or install the pak manually in preserve mode.

### A scheduled restart did not run

Check `conand maintenance status --json`. A slot that passed while the container
was not running is recorded as `missed-while-stopped` and is intentionally not
replayed. A slot more than two minutes overdue while running is also skipped.
Times are local to `TZ`; `04:30` is not 04:30 UTC unless `TZ=UTC`.

### A scheduled restart is stuck in `deferred`

The player policy is waiting for an empty server. The `player_count` in the plan
shows what A2S reported; `null` means unknown, not zero. `defer` waits until the
next slot, `empty` waits up to `MAINTENANCE_MAX_DEFER_SECONDS` and then requeues
once. Set `MAINTENANCE_FORCE_AFTER_DEFER=true` with `empty` if a deadline must
restart with players online.

### `MOD_IDS and MOD_COLLECTION_ID are mutually exclusive`

Two sources of truth are configured. Remove one. An empty `MOD_IDS=` still counts
as set.

### `collection ... has N unusable entries`

One or more items are private, removed, nested or for another app. The previous
generation is still running. Remove them from the collection, or opt in to
partial activation with `MOD_SKIP_UNAVAILABLE=true`.

### `collection ... resolves to no usable mods`

The collection is empty (or every item is unusable). Nothing was cleared. Fix the
collection, or set `MOD_ALLOW_EMPTY=true` deliberately.

### `cannot reach the Steam Web API`

The container needs outbound HTTPS to `api.steampowered.com` for collection
resolution. With an existing generation the server keeps running on it; on a
fresh install it fails closed. Retry later or switch to `MOD_IDS`.

### Discord messages do not arrive

`conand notify status` shows the destination (never the URL) and
`conand status --json` includes `notify` counters and `last_error`. A `401`/`404`
means the webhook was deleted or rotated; `429` is a rate limit the runtime
backs off from. Check outbound HTTPS to `discord.com`.

### `notifications are not configured`

No webhook is set. That is the default and is not an error unless you asked for a
test.

## Where things are

| Path | Contents |
| --- | --- |
| `/conanexiles/.conand/state.json` → `/run/conand/state.json` | runtime state (JSON) |
| `/conanexiles/.conand/update.json` | update journal (only during/after an update) |
| `/conanexiles/.conand/locks/` | `lifecycle.lock`, `steam.lock` |
| `/conanexiles/.conand/mods/gens/` | mod generations, newest last |
| `/conanexiles/ConanSandbox/Saved/` | world databases, INIs, logs |
| `/conanexiles/ConanSandbox/Saved/Logs/` | engine logs, including `ConanSandbox.log` |
| `/backups/` | world archives + `.sha256` sidecars |

## Useful commands

```bash
docker compose exec conan conand status --json
docker compose exec conan conand config            # show what the environment produced
docker compose exec conan conand update --check
docker compose exec conan conand backups list
docker compose exec conan bash -lc 'tail -n 200 /conanexiles/ConanSandbox/Saved/Logs/ConanSandbox.log'
docker stats --no-stream conan
```

## Collecting a bug report

Include: `conand status --json`, the last 200 log lines, `docker compose ps`,
host CPU/RAM/disk, and whether the install/update/mod steps succeeded. Do not
paste your `.env` — it contains passwords. The runtime redacts secrets in its own
log, but your compose file and environment do not.

## Offsite backups (v1.2)

| Symptom | First thing to check |
| --- | --- |
| `remote storage denied access` | The bucket policy and which credential source is in use. The runtime prints the denied key, never the credential. |
| `redirected the request to another region` | `BACKUP_REMOTE_REGION` must match the bucket, and the endpoint must be that provider's origin. |
| `already exists with different content` | A different object owns the same backup key. Nothing was overwritten; verify which backup is correct. |
| Backlog does not drain | `conand backups remote status` shows depth and the last error; then `conand backups remote sync`. |
| `age binary is not available` | Encryption is enabled but `age` is missing. No plaintext fallback exists; fix the tool or disable encryption. |
| `IDENTITY_FILE is not set` | An encrypted backup can only be restored with the identity that matches its recipient. |
| `checksum mismatch` during restore | The object is corrupt or was replaced. Try another backup; do not bypass the check. |
| `remote uploads paused` | `/backups` is below `BACKUP_REMOTE_MIN_FREE_GB`. Pending archives are kept; free space and retry. |

`conand doctor` covers all of these without touching the network unless you pass
`--online`. See [remote-backup.md](remote-backup.md) and
[operations-cli.md](operations-cli.md).

## Crash loop keeps coming back after a restart (v1.2)

That is the persisted crash brake doing its job. Fix the cause (mod, INI, disk),
then `conand crash-brake reset`. Auto-healers cannot reset it by restarting the
container. `conand doctor` prints the current window and the exact command.
