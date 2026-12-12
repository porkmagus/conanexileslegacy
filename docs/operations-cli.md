# Operator CLI: doctor, diagnostics, storage and the crash brake

The `conand` commands that exist for operators all share three rules:

* preview by default, mutate only with `--yes`;
* `--json` for scripting, human output otherwise;
* no command starts, stops or restarts the game, and no read-only command writes
  to a volume.

Run them through the container so the environment and volumes are the same:

```bash
docker compose exec conan conand <command>
# or, while the server is stopped:
docker compose run --rm conan <command>
```

Exit codes are stable: `0` success (warnings do not fail), `1` operational
failure or at least one failed doctor check, `2` usage, `78` configuration.

## `conand doctor`

Read-only checks for architecture, process identity, volumes, disk, the Legacy
marker/manifest/executable agreement, active mod files, backup integrity,
maintenance state, port configuration, A2S freshness, resource limits, remote
and encryption configuration, metrics, the crash brake and volume ownership.

```bash
docker compose exec conan conand doctor
docker compose exec conan conand doctor --json
docker compose exec conan conand doctor --online   # bounded A2S and loopback probes
```

Offline is the default. `--online` adds one A2S query and, if metrics are bound
to loopback, one local HTTP request. Both are bounded by short timeouts.

Statuses: `pass`, `warn`, `fail`, `unknown`, `n/a` (feature disabled or not
installed — not a problem). The JSON schema:

```json
{
  "schema": 1,
  "version": "1.2.0",
  "generated_at": 1797034492.69,
  "exit_code": 0,
  "summary": {"pass": 12, "warn": 1, "fail": 0, "unknown": 1, "n/a": 6},
  "checks": [
    {"id": "install", "title": "Legacy install", "status": "pass", "detail": "verified build 24269196", "hint": ""}
  ]
}
```

`--json` writes only JSON to stdout; entrypoint and runtime logs go to stderr.

## `conand diagnostics export`

Writes a small, redacted support bundle for review before sharing.

```bash
docker compose exec conan conand diagnostics export \
  --output /backups/diagnostics-$(date +%Y%m%d).tar.gz
docker compose exec conan conand diagnostics export --output /backups/diag.tar.gz --include-logs
```

Contents: `README.txt`, `manifest.json` (sizes and SHA-256 of every file),
`version.json`, `settings.json` (sanitized allowlist), `status.json` (bounded
state), `metrics.txt`, `doctor.json`, `backups.json`, `remote.json`, and —
only with `--include-logs` — `logs/runtime.log`.

Never included: `.env`, raw INI files, the world database, raw environment
variables, webhook URLs, passwords, access keys, age identities, player names,
player IDs or chat.

The export refuses to overwrite an existing file, refuses a symlink target and
refuses a missing parent directory. It is written with mode `0600`.

`--include-logs` needs a runtime log to read. Set `LOG_FILE` in the container
(for example `/var/lib/conand/conand.log`); the runtime keeps it bounded at 5 MB
with one rotated file. Redaction removes known secret shapes (webhook URLs, AWS
key ids, age identities, `password=`/`token=` values), but no redaction can know
every detail of your deployment — read the bundle before sending it.

## `conand metrics`

Prints the exact Prometheus exposition text, or the snapshot as JSON:

```bash
docker compose exec conan conand metrics
docker compose exec conan conand metrics --json
```

The command reads the state file and `/proc`/`/sys`; it does not query the game
and does not start the HTTP endpoint. Metric semantics are in
[monitoring.md](monitoring.md).

## `conand storage status` and `conand storage cleanup`

`status` reports bytes per volume, local archives, staging, generations, active
generation names and abandoned work directories. It walks managed directories,
so run it on demand rather than every minute.

```bash
docker compose exec conan conand storage status
docker compose exec conan conand storage status --json
```

`cleanup` removes only artifacts the runtime manages:

* staging directories older than six hours,
* inactive mod generations beyond `MOD_KEEP_GENERATIONS` (never one referenced
  by `modlist.txt`),
* abandoned `.work-*`, `.tmp-*`, `.restore-*` directories older than 24 hours.

It never deletes world databases, archives kept by retention, manual mods,
active generations or unknown files. It refuses to run while the server owns the
volume or a backup/restore holds the backup lock. The default is a dry run:

```bash
docker compose exec conan conand storage cleanup            # report only
docker compose exec conan conand storage cleanup --json     # report as JSON
docker compose exec conan conand storage cleanup --yes      # delete the listed artifacts
```

## `conand crash-brake status | reset`

The crash brake stops automatic restarts after repeated crashes and is persisted
in `/conanexiles/.conand/crash-state.json`, so an external auto-healer restart
cannot reset it by accident.

```bash
docker compose exec conan conand crash-brake status
docker compose exec conan conand crash-brake status --json
docker compose exec conan conand crash-brake reset            # clears it, resumes once
docker compose exec conan conand crash-brake reset --offline  # only edit the state file
```

`status` prints the policy in force (enabled/disabled, threshold, window), the
crash count inside the window, when it locked, whether a supervisor is currently
running, and the exact recovery command. All of it is in `--json` too, together
with the retained crash history.

`reset` is the recovery workflow, not a state-file edit:

1. if a supervisor holds the volume's lifecycle lock, the CLI writes one request
   (mode `0600`) and waits for the acknowledgment;
2. the supervisor clears the **in-memory** lockout, clears the persisted one,
   and launches the verified game exactly once — or explains why it did not
   (`not resumed: the install is not verified`, …);
3. the CLI prints the supervisor's outcome and exits non-zero if the request was
   queued but never acknowledged;
4. if no supervisor is running, `reset` clears the persisted state for the next
   start instead. `--offline` always takes that path.

A healthy server is never bounced: if the game is already running, `reset` clears
the brake and reports `the game was already running and was not restarted`.

When the brake is engaged the container stays up in `degraded` (inspectable, no
restart loop) and the log, `status` and `doctor` all name the reset command. Fix
the cause first — a broken mod, a bad INI value, a full disk — then reset. The
brake also expires on its own once every recorded crash is older than the
configured window (30 minutes by default).

Crash evidence is separate from the decision: every crash writes a bounded report
under `/conanexiles/.conand/crash-reports/` (ten kept), and neither a reset nor
`CRASH_BRAKE_ENABLED=false` deletes them.

If an auto-healer (Arcane, Portainer, `docker restart`) is configured to restart
the container, it will keep recreating it in `degraded` until the brake is reset —
the restart cannot clear it. That is deliberate: a crash loop is more expensive
than a quiet, inspectable container. For a host with nobody on call, set
`CRASH_BRAKE_ENABLED=false` instead: retries then continue with a bounded
backoff (15 s doubling to 5 minutes) and crash evidence is still recorded.

## v1.3 commands

These extend the same surface; none of them is required for a normal start.

| Command | Purpose | Guide |
| --- | --- | --- |
| `conand migrate inspect\|plan\|import` | read another installation's `Saved` tree and import it | [portable-bundles.md](portable-bundles.md) |
| `conand server export\|inspect\|import` | portable bundle with manifest and per-file hashes | [portable-bundles.md](portable-bundles.md) |
| `conand mods lock\|export\|compare\|import\|rollback` | attach exact bytes to a mod selection | [mod-locks.md](mod-locks.md) |
| `conand profile list\|show\|plan\|apply` | bootstrap defaults and explicit changes | [profiles.md](profiles.md) |
| `conand config validate\|diff\|wizard` | structural check, masked preview, `.env` generator | [profiles.md](profiles.md) |
| `conand admin players\|broadcast\|kick\|ban\|whitelist` | private RCON administration | [security.md](security.md) |
| `conand repair inspect\|plan\|apply` | bounded, fail-closed install repair | this page |
| `conand recovery drill` | verify a remote backup in isolation | [remote-backup.md](remote-backup.md) |

`conand repair inspect` classifies: missing install, marker mismatch, interrupted
journal, Wine prefix state, missing or mismatched mod paks, free space and world
presence. `repair apply` requires `--yes`, refuses while the server runs, writes a
`pre-repair` world backup, runs each step at most once (or `--max-attempts`, hard
cap 3) and stops on the first failure. It never deletes a world, never changes
the selected mods and never initialises Wine unless you pass `--reinit-prefix`,
which **renames** the prefix to `wine.broken-<stamp>` so it can be restored.

```bash
docker compose exec conan conand repair inspect --json
docker compose exec conan conand repair plan
docker compose stop conan
docker compose run --rm conan repair apply --yes
```

## JSON schemas

All machine-readable commands include `"schema": 1` at the top level. New keys
are additive; existing keys are not renamed within a major version. Record the
`version` field when you script against them, and treat unknown keys as
informational.
