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

## Native reference: cold and warm starts

On the acceptance host (`server2`, i5-4570T 4 vCPU / 15 GiB / SATA SSD, Ubuntu
26.04) a cold start on empty volumes reached the query port in **3m59s**, while
a warm restart of the same stack was ready in **64s** (published `1.3.0` image,
game build 24269196, 0 players, 2026-12-12). Warm reuses the verified install
and skips branch resolution (48s), SteamCMD depot install and verify (86s) and
INI generation (7s) entirely; its game boot is 59s against 89s on first boot
(the first boot runs one-time settings migrations). A clean stop takes
**9–11s** including a confirmed world save. Treat 64s as the warm-restart
expectation on a comparable host; slower disks and larger worlds stretch the
world-load phase. These are the published-image reference numbers, not a
before/after pair for this pass's code — see
[the pass evidence log](development/speed-stability-evidence.md).

## Startup visibility (what changed, and what it costs)

A 49-item Legacy pack with no progress output is indistinguishable from a hang,
which is what made the owner's incident hard to read. Two things changed:

* **SteamCMD output is streamed** instead of captured with `communicate()`.
  Pipes are drained continuously, so a chatty child can never block on a full
  pipe, and the read loop is where the progress parsing happens — no extra
  thread, no extra process.
* **Progress is reported from the counters SteamCMD prints** (`progress: x (a /
  b)`, `Downloading item N`, `Success. Downloaded item N`) and rate limited to
  one line per 10 % step or per 15 s, plus a heartbeat every ~12 s of silence.

The cost is bounded and measured on the dev host (`tests/unit/test_streaming.py`,
`tests/unit/test_progress.py`):

| Property | Bound | How it is enforced |
| --- | --- | --- |
| Memory per captured stream | 8 MiB capture ceiling, plus a 200-line tail | `run_command_stream(max_capture_bytes=…)`; truncation is explicit (`StreamResult.truncated`) |
| Longest single line | 8 KiB, then the record is truncated and the rest discarded | `_LineSplitter` |
| Log lines from a transfer | ≤ 1 per 10 % step, ≤ 1 per 15 s | `StartupProgress.steam()` throttles |
| Heartbeat rate | 1 per 12 s of silence | `StartupProgress.tick()` |
| Extra processes / threads | 0 | the pump runs in the supervising thread |

`app_info` keeps its old *contract* (full text, or an error) but reads the text
from the stream: if the capture is truncated it fails closed rather than parsing
partial metadata as "no build id". Depot updates stream with capture disabled —
only the tail is kept for diagnostics — so a long validate pass costs no
retained memory.

Startup stage boundaries are the same phases the runtime always had; the change
is that each one is printed when it starts, with the previous stage's duration.
No stage ever claims a verification that has not happened: the mod-generation
line is printed after the paks are hashed.

### Startup phase costs (native, published image)

The native reference in the section above still applies unchanged — this pass
adds no work to a warm start. Cold start phases are dominated by SteamCMD
(48 s branch resolution and app info, 86 s depot install and verify on
`server2`), which is exactly where the new progress lines appear.

## Mod sync work counts

Mod-sync cost is pinned by operation counters (content-hash passes, byte copies,
atomic writes) rather than wall-clock, and the formulas are regression-checked
in CI. For N managed single-pak items:

* first activation: N content hashes and N digest-verified copies (one read pass
  each). Bytes are copied into a generation, never hardlinked from staging.
* warm, unchanged re-sync: **2N hashes, zero copies, one state write** —
  `manifest.json` and `modlist.txt` are rewritten only when content changed.
* a same-size corrupted pak in the active generation is repaired in one copy.

The 2N warm hash count is deliberate: the second pass proves the bytes already
in the generation match the freshly staged digests — metadata is a hint, never
authorization to reuse a file. Expect the warm mod poll to cost two hash reads
per pak file and almost no writes.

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

### Backup I/O priority (opt-in)

`BACKUP_LOW_PRIORITY=true` runs the external `age` encrypt/decrypt helper under
`nice -n 19` and `ionice -c 3` when those tools exist (absent tools mean a plain
command and one warning — never an error, never privileges). The runtime itself
is deliberately never reniced: nice is inherited across fork/exec and cannot be
raised back without privilege, so the Wine/game child would keep the lowered
priority permanently. In-process gzip, hashing and upload cannot be
deprioritised per thread. For whole-service deprioritisation use cgroup v2
`CPUWeight`/`IOWeight` — a systemd slice with the game in its own slice is the
supported mechanism. Default is `false`.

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
near zero while `worker.busy` is true, the split is working.

Metrics scraping stays optional and cheap, but know where the cost lives. One
`collect()` + render costs ~118 µs median at 0 archives (macOS arm64 synthetic,
comparative only) and the state file is read once per scrape. The part that
grows is the backups-directory walk: ~2 ms per scrape at 500 archives, linear in
retention. At 15–30 s scrape intervals that is harmless; if retention reaches the
thousands, prefer a slower scrape interval over expecting it to be free. While
the A2S query fails, `players`/`max_players` are `null` (unknown), not the last
stale count — chart gaps, not frozen lines. The scrape itself no longer fails
while a maintenance plan exists (it returned 500 for the whole
pending/active-maintenance window before).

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
[performance-evidence.md](development/performance-evidence.md). What the
speed/stability/efficiency pass changed, its gate statuses, measured numbers and
rejected experiments are recorded in
[speed-stability-evidence.md](development/speed-stability-evidence.md); the
benchmark methodology is in [benchmarks.md](benchmarks.md).
