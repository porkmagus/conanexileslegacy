# Monitoring and resource warnings

The runtime can expose a small, read-only snapshot of itself in the Prometheus
text format. It is **off by default**, binds to **loopback by default**, and
never changes game state, streams logs or answers arbitrary queries.

This is a snapshot, not a time-series database. Keep history in Prometheus (or
whatever already watches your hosts); the container stores nothing.

## Enable it

```dotenv
METRICS_ENABLED=true
# Keep loopback for a sidecar scrape on the same network namespace, or use
# 0.0.0.0 inside a dedicated Docker network and publish no host port.
METRICS_BIND=127.0.0.1
METRICS_PORT=9109
METRICS_SAMPLE_INTERVAL=15
```

```bash
docker compose exec conan conand metrics          # the exact exposition text
docker compose exec conan conand metrics --json   # the snapshot as JSON
```

There is no default host port. The optional
[`examples/metrics/docker-compose.yml`](../examples/metrics/docker-compose.yml)
runs Prometheus on a dedicated network and reaches `conan:9109`; the game ports
are unchanged.

If you expose the port beyond loopback: isolate it on a monitoring network, put
TLS and authentication in a trusted reverse proxy, and rate-limit it there. The
endpoint has no authentication of its own by design.

## Metric semantics

A value that cannot be established is **omitted**, never reported as `0`.
`conand_players 0` means zero players; a missing `conand_players` means the
runtime has no fresh player sample. Check `conand_player_data_age_seconds` and
`conand_a2s_checked_age_seconds` before treating a number as current.

| Metric | Type | Meaning |
| --- | --- | --- |
| `conand_up` | gauge | 1 when a runtime state file exists and is younger than 120 s |
| `conand_state{state}` | gauge | 1 for the current lifecycle state (bounded label set) |
| `conand_ready` | gauge | 1 when state is `ready`, the last A2S query succeeded and is under 90 s old |
| `conand_uptime_seconds` | gauge | Seconds since the runtime process started |
| `conand_state_file_age_seconds` | gauge | Age of the state file |
| `conand_build_info{build,version}` | gauge | Build id and runtime version, value 1 |
| `conand_a2s_up` | gauge | 1 when the last query-port probe succeeded |
| `conand_a2s_latency_seconds` | gauge | Duration of the last A2S query |
| `conand_a2s_checked_age_seconds` | gauge | Age of the last A2S query |
| `conand_players` / `conand_players_max` | gauge | Last A2S player count / cap (omitted when unknown) |
| `loop_lag` (state field) | observation | Seconds the last supervision iteration took, excluding sleep. Near zero during a backup or Steam outage means the background split is working |
| `conand_player_data_age_seconds` | gauge | Age of the player count |
| `conand_recent_crashes` | gauge | Crashes inside the 30-minute crash window |
| `conand_next_restart_timestamp_seconds` | gauge | Next scheduled restart, Unix seconds |
| `conand_maintenance_active` | gauge | 1 while a maintenance plan is counting/deferred/executing |
| `conand_maintenance_due_timestamp_seconds` | gauge | When the pending plan is due, Unix seconds |
| `conand_mods_active` | gauge | Managed Workshop ids in the active generation |
| `conand_mods_pending_changes` | gauge | Change-plan entries not yet applied |
| `conand_backup_last_success_timestamp_seconds` | gauge | Newest local archive (or last daemon backup) |
| `conand_backup_age_seconds` | gauge | Age of that archive |
| `conand_backup_last_duration_seconds` | gauge | Duration of the last backup operation |
| `conand_backup_last_bytes` | gauge | Size of the newest archive |
| `conand_backup_last_ok` | gauge | 1 when the last backup operation succeeded |
| `conand_backup_count` / `conand_backup_bytes` | gauge | Local archives on `/backups` |
| `conand_remote_queue_depth` | gauge | Pending + running offsite uploads (only when remote is enabled) |
| `conand_remote_failed` | gauge | Uploads that exhausted retries; needs `remote sync` |
| `conand_remote_oldest_pending_age_seconds` | gauge | Age of the oldest unfinished upload |
| `conand_remote_last_success_timestamp_seconds` | gauge | Last verified upload |
| `conand_disk_free_bytes{volume}` / `conand_disk_total_bytes{volume}` | gauge | `data`, `wine`, `backups` |
| `conand_process_cpu_seconds_total` | counter | CPU time used by the runtime process |
| `conand_process_resident_memory_bytes` | gauge | Runtime RSS |
| `conand_process_open_fds` / `conand_process_threads` | gauge | Runtime descriptors / threads |
| `conand_cgroup_memory_usage_bytes` / `conand_cgroup_memory_limit_bytes` | gauge | Container cgroup usage and limit (`limit` omitted when unlimited) |
| `conand_cgroup_cpu_seconds_total` | counter | Container CPU time |
| `conand_cgroup_cpu_throttled_seconds_total` | counter | Container CPU throttling time |
| `conand_cgroup_cpu_throttled_periods_total` / `conand_cgroup_cpu_periods_total` | counter | Throttled / observed periods |
| `conand_cgroup_oom_kills_total` | counter | OOM kills recorded for the cgroup |
| `conand_cgroup_info{version}` | gauge | `1` or `2` |
| `conand_pressure_some_avg10{resource}` | gauge | PSI 10-second average (cpu/memory/io), percent |
| `conand_pressure_some_seconds_total{resource}` | counter | PSI total stall time, seconds |
| `conand_metrics_sample_timestamp_seconds` | gauge | When the rendered snapshot was taken |
| `conand_metrics_sample_age_seconds` | gauge | Its age at scrape time |
| `conand_resource_warning{kind}` | gauge | 1 for an active `disk`/`memory`/`throttling` warning |

Notes:

* `a2s` values come from the daemon's normal health sample; a scrape never
  queries the game.
* `_total` metrics are process counters and reset with the container. Use
  `rate()`/`increase()` and expect resets.
* `/proc/pressure` inside a container is whatever the kernel exposes to it; the
  PSI metrics are informational and are not used for warnings.
* If `/proc` or a cgroup field is missing, the metric is omitted. That includes
  the local development case (macOS has no `/proc`).

## Resource warnings

Thresholds only produce a log line, a metric and (optionally) a Discord event.
They never kill, restart, resize or re-prioritise anything.

```dotenv
RESOURCE_DISK_WARN_PERCENT=15        # free space on /backups
RESOURCE_MEMORY_WARN_PERCENT=90      # used / cgroup limit (host total if no limit)
RESOURCE_THROTTLE_WARN_PERCENT=25    # throttled periods / periods
RESOURCE_ALERT_COOLDOWN=3600
```

Each warning activates at its threshold with a 5-point hysteresis band (it
clears only after recovering past 5 points), and repeats at most once per
cooldown. A recovery event is emitted once. Unset means that warning is off.

The existing `DISK_MIN_FREE_GB` check remains authoritative for installs and
updates; these thresholds are advisory.

## Prometheus and Grafana

[`examples/metrics/`](../examples/metrics/) contains a working scrape config and
alert rules. Import them as-is:

```bash
docker compose -f docker-compose.yml -f examples/metrics/docker-compose.yml up -d
# Prometheus UI is reachable inside the compose network only:
docker compose -f examples/metrics/docker-compose.yml exec prometheus \
  wget -qO- http://localhost:9090/api/v1/targets
```

Alerts cover runtime down, not-ready, stale/failed backups, offsite backlog and
failures, disk, memory, throttling and repeated crashes. Thresholds are starting
points; adjust them to your world and host.

There is no bundled Grafana dashboard JSON in this release. The metric names
above are the contract; a dashboard built from them will keep working as long as
those names do (they are additive-only).

## Verifying the endpoint

```bash
docker compose exec conan conand doctor --online   # probes loopback only
docker compose exec conan conand metrics | head -40
```

A metrics failure never marks the game unhealthy: if the bind fails the daemon
logs an error and keeps running.
