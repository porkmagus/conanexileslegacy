# Performance

This page covers what the runtime does to stay responsive while it is *not*
serving frames: supervision, mod staging, backups and idle overhead. It does not
claim a tick-rate or player-latency number — those need a native host and a real
client (see [the acceptance stack](development/acceptance/README.md)).

## The one architectural change

Before v1.3.1, the supervision loop ran three expensive things inline: the Steam
build check, the Workshop change check (download + hash) and the scheduled backup
(snapshot + gzip). A slow Steam reply or a 60-pak pack could stall health checks,
crash handling, countdowns and shutdown for seconds to minutes.

Now those three run on **one background worker**: a single daemon thread, one job
at a time, a bounded result channel (`src/cond/jobs.py`). The worker never
changes lifecycle state. It returns a value; the supervisor validates it and
decides. The rules:

| Concern | Owner |
| --- | --- |
| Game process, state machine, maintenance plan | supervisor thread only |
| Active mod generation, `modlist.txt` | supervisor thread only |
| `BACKUP_COMPRESSION_LEVEL` snapshot/compression | worker, serialised by `backup.lock` |
| Steam metadata / Workshop downloads | worker **and** update path, serialised by `steam_lock` |
| Applying a result (notify, plan, activate) | supervisor thread |
| Shutdown | supervisor; waits up to 60 s for a running backup, then keeps going |

A job cannot be cancelled mid-call — Python cannot safely kill a thread. It is
bounded by its own timeout (SteamCMD, backup) instead, and shutdown never blocks
on one for longer than the configured grace.

Two extra guards make this safe:

* **Single-flight.** A second job is refused while one runs. There is no queue to
  grow, no overlapping backup/update, no starvation lottery.
* **Prepared mod candidates.** When the Workshop check finds a change, it keeps
  the downloaded and hashed copy. Maintenance activates those exact bytes
  instead of downloading and hashing the same pack again. It is invalidated on a
  selection/build change, after six hours, on a missing directory, or if
  activation fails (then the normal path re-downloads).

## Measured, synthetic (2026-12-12, macOS arm64 dev host)

These are runtime-work measurements from `tools/bench.py`, not game results.
They say nothing about Wine or frame pacing.

### Does a slow job block the loop?

| Metric | Value |
| --- | --- |
| submit while a 0.25 s job runs | **0.019 ms** median |
| poll while it runs | **0.006 ms** median |
| job duration | 0.33 s |

Before, that 0.33 s was inside the loop's own call stack. The state machine and
health checks could not run during it.

### gzip level on a 32 MiB mixed-entropy world

| Level | Median | Archive | vs level 9 |
| --- | --- | --- | --- |
| 1 | 0.279 s | 16.92 MB | +0.4% |
| 3 | 0.285 s | 16.92 MB | +0.4% |
| 6 | 0.307 s | 16.87 MB | +0.1% |
| 9 | 0.342 s | 16.86 MB | — |

On *mixed* data (half random pages), level 1 buys **18.6% less CPU** for **0.4%
more bytes**. On a mostly repetitive fixture the same comparison flatters level 9
because everything compresses. The honest conclusion: the tradeoff is real but
data-dependent, so **the default stays 9** and `BACKUP_COMPRESSION_LEVEL` is the
operator's lever. The archive format, manifest, checksums and restore path are
unchanged.

## What was deliberately not changed

* **Wine / WineHQ / slim image.** The 779 MB `WINE32=0` saving is a packaging
  result; adopting it needs a real client join (see [hardening](development/v1.3-hardening.md)).
* **Game tick and network settings.** No Legacy-verified key for tick rate was
  established in this pass, so nothing was mapped or changed. Community flags
  remain hypotheses, not defaults.
* **Host sysctls, CPU pinning, I/O priority, swap/THP.** Out of scope and unsafe
  as defaults. Container-level limits are documented below instead.
* **Compression format.** Still deterministic `.tar.gz`; no parallel gzip, no
  alternative codec.

## Observability

`conand status --json` now includes two additive fields:

| Field | Meaning |
| --- | --- |
| `loop_lag` | how long the last supervision iteration took, excluding sleep |
| `worker` | `{busy, job, pending, completed, failed}` |

`loop_lag` is the number to watch during a backup or a Steam outage: if it stays
near zero while `worker.busy` is true, the split is working. Metrics scraping is
unchanged and still optional.

## Compose resource profiles

Three optional overlays live in [`examples/resource-profiles/`](../examples/resource-profiles/README.md):
dedicated host, shared host, constrained test host. They use only Compose
Standalone keys (`cpus`, `cpu_shares`, `mem_limit`, `mem_reservation`) and add no
ports, volumes or privileges. Read the tradeoffs there before applying one.

## Reproducing this

```sh
tools/bench.py --phase compression --phase worker --size-mb 32 --trials 3
tools/bench.py --phase backup --phase restore --size-mb 64 --entropy mixed
```

The JSON output carries the environment (machine, Python, Docker/Kernel) and raw
samples. Compare runs only on the same host and kernel, and never attribute a
userspace change to a different kernel.

Native game measurements (A2S latency, CPU/RSS of the game, real tick data if a
verified counter exists) remain **NOT RUN**; the runbook is in
[performance-evidence.md](development/performance-evidence.md).
