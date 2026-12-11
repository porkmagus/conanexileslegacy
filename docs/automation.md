# Scheduled and player-aware maintenance

`conand` is the only lifecycle owner. Scheduled restarts, game updates, mod
activation, manual requests and backups all pass through **one** maintenance
plan; nothing starts a second daemon, a cron job or an RCON-triggered restart
behind its back.

## Configure a schedule

```dotenv
TZ=America/Chicago
RESTART_SCHEDULE=06:30,18:30
RESTART_DAYS=mon,wed,fri
MAINTENANCE_WARN_MINUTES=15,5,1
MAINTENANCE_PLAYER_POLICY=empty
MAINTENANCE_MAX_DEFER_SECONDS=3600
MAINTENANCE_FORCE_AFTER_DEFER=false
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `RESTART_SCHEDULE` | unset | one `HH:MM` or a comma-separated list, in `TZ` |
| `RESTART_DAYS` | all | `mon`…`sun` or `1`–`7` (1 = Monday) |
| `MAINTENANCE_WARN_MINUTES` | `15,5,1` | descending countdown thresholds; empty disables announcements |
| `MAINTENANCE_PLAYER_POLICY` | `immediate` | `immediate`, `empty` or `defer` |
| `MAINTENANCE_MAX_DEFER_SECONDS` | `3600` | how long an `empty` policy may wait |
| `MAINTENANCE_FORCE_AFTER_DEFER` | `false` | allow `empty` to force the restart at the deadline |

`RESTART_SCHEDULE=` (empty) disables scheduling. `RESTART_DAYS` without a
schedule is valid but inert and warns. Times are validated centrally: a bad
value is a configuration error, not a silent fallback.

## What happens around a slot

1. **Plan.** When the next slot is within the largest warning threshold (15
   minutes by default), the daemon creates the single active plan and publishes
   it to `conand status`.
2. **Countdown.** At each unsent threshold it broadcasts a chat message through
   RCON, once per threshold. A late wakeup announces only the most urgent
   threshold, never a burst of stale messages. RCON is optional: without it the
   restart still happens, only the announcements are skipped.
3. **Due time.** The policy decides whether to stop now or wait.
4. **Stop and restart.** The world is stopped through the game's normal Ctrl+C
   path, a consistent backup is written (unless the plan also carries a game
   update, which takes its own pre-update backup), and the server is launched
   again from the installed build and existing mod generations.
5. **Result.** The plan, its reasons and the result are visible in
   `conand maintenance status` and recorded in
   `/conanexiles/.conand/maintenance.json`.

A scheduled restart does **not** re-download the game or the mods. SteamCMD runs
only when the plan also carries a game update (or a mod reason triggered a
staging pass).

## Policies

| Policy | Players online at due time | Deadline behaviour |
| --- | --- | --- |
| `immediate` | restart anyway | — (this is the v1.0 update behaviour) |
| `empty` | wait, announcing that maintenance is deferred | requeue once after 10 minutes; then skip, unless `MAINTENANCE_FORCE_AFTER_DEFER=true`, which restarts |
| `defer` | postpone to the next scheduled slot | skip; never forces a restart |

An **unknown or stale** A2S player count is treated as unknown, not as an empty
server. The daemon asks the query port directly when it needs a fresh number and
keeps the last known value only for display.

`MAINTENANCE_FORCE_AFTER_DEFER` applies only to `empty`. With `defer` it warns
and has no effect.

## Timezones and DST

`RESTART_SCHEDULE` is wall time in the configured IANA `TZ`. Calendar maths uses
timezone-aware local datetimes; delays and backoff use monotonic time.

* **Spring forward:** a local time that does not exist is skipped that day.
  `02:30` with a 02:00→03:00 jump simply does not run.
* **Fall back:** a local time that exists twice runs at the first occurrence,
  once. The persisted slot key includes the UTC offset, so the repeated hour
  cannot fire the same restart again.
* **Missed slots:** if the container was not running when a slot passed, the slot
  is recorded as missed and **skipped**. A restart never triggers an immediate
  catch-up restart. On a first start with no state there is nothing to miss.
* **Suspended host:** a slot more than two minutes overdue is treated as missed
  and skipped rather than executed late.

Only the last handled slot is persisted; there is no unbounded slot history.

## Coalescing

One plan at a time. If an update is detected while a scheduled plan is pending,
the update becomes a **reason** on that plan and the single restart handles both.
Likewise, a mod change and a manual request merge into the pending plan. A
container stop signal always wins: the plan is cancelled, the game is stopped
safely, and the state stays recoverable.

## Manual requests

The CLI writes a small request file owned by the service user; the running
daemon consumes it on its next tick. There is no network admin endpoint.

```bash
docker compose exec conan conand maintenance request --reason "emergency patch"
docker compose exec conan conand maintenance cancel
```

A request has an id, is consumed once, and a replayed id is ignored. The request
file lives at `/conanexiles/.conand/maintenance-request.json` with mode `0600`.
`conand maintenance request` requires a running daemon to act on it; it reports
`queued` immediately.

## Observability

```bash
docker compose exec conan conand maintenance status
docker compose exec conan conand maintenance status --json
docker compose exec conan conand status --json
```

`conand status` keeps its existing keys and adds:

| Key | Meaning |
| --- | --- |
| `maintenance` | the active or most recent plan: `plan_id`, `reasons`, `reason_text`, `state`, `due_at`, `deadline`, `thresholds_sent`, `result`, `player_count`, `remaining_seconds` |
| `next_restart` | next scheduled slot as a Unix timestamp |
| `next_restart_local` | the same slot as an ISO-8601 local timestamp |
| `mods_state` | last managed mod operation |

Plan states: `planned`, `counting`, `deferred`, `executing`, `done`, `skipped`,
`cancelled`, `failed`.

## Recipes

**Nightly restart, players always protected**

```dotenv
RESTART_SCHEDULE=05:00
MAINTENANCE_PLAYER_POLICY=defer
RCON_ENABLED=true
RCON_PASSWORD=<long random value>
```

`defer` waits for the next slot if anyone is online; it never forces a restart.
The RCON password is only used inside the container network.

**Maintenance window that eventually forces**

```dotenv
RESTART_SCHEDULE=04:00
MAINTENANCE_PLAYER_POLICY=empty
MAINTENANCE_MAX_DEFER_SECONDS=1800
MAINTENANCE_FORCE_AFTER_DEFER=true
```

The server waits up to 30 minutes for an empty world, then restarts with the
remaining players. That is an explicit, documented choice.

**One update window a day, otherwise untouched**

```dotenv
AUTO_UPDATE=true
UPDATE_INTERVAL=86400
RESTART_SCHEDULE=04:30
MAINTENANCE_PLAYER_POLICY=empty
```

An update found before the window merges into the scheduled plan; the window
carries both reasons and stops the server once.

## Limitations

* One schedule per container, with one list of times applied to all selected
  days. Run a second instance for a second calendar.
* Times are minute-granular; seconds are not supported in the environment.
* The schedule is in-process. If the container is not running, nothing fires;
  missed slots are skipped by design.
* The daemon does not hold a game-wide lock while waiting for players. A
  deferred plan is re-evaluated on a bounded interval.
