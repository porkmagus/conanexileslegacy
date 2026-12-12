# Benchmarks, soak runs and resource limits

Nothing here is a performance claim about the game. The harness measures the
runtime's own work, reproducibly, so a change can be compared against the
previous release on the same machine. Frame rate, Wine overhead and world load
need an authorised `linux/amd64` host with the real depot and a client; those
are native gates, not benchmark phases.

## Synthetic harness

```sh
tools/bench.py --trials 3 --size-mb 64 --json-out bench.json
tools/bench.py --phase modlock --items 60 --trials 5
```

| Phase | What it does |
| --- | --- |
| `backup-create` | Creates a synthetic world (`--size-mb`), then snapshots it into an archive `--trials` times |
| `restore` | Restores that archive into fresh volumes `--trials` times |
| `modlock-and-compare` | Builds `--items` synthetic paks, takes a lock and compares it |
| `compression` | Same world at gzip levels 1/3/6/9: median time, bytes, ratio vs level 9 |
| `worker` | Schedules a 0.25 s background job and measures submit/poll latency |

`--entropy mixed` (default) inserts random pages alongside repetitive ones so
compression behaves closer to a real database; `--entropy compressible` keeps the
old, highly compressible fixture. Report both if you compare levels.

Each phase reports every sample plus `median`, `min`, `max`, `samples`, the
world size and (for mods) the pak count. The document also records the
environment: platform, machine, Python, CPU count, kernel and Docker server
version when one is reachable.

**A synthetic world compresses far better than a real one**, so archive bytes
from this harness must not be quoted as "backup size of a real server". Use it
for relative comparisons, not absolute predictions.

## Machine-readable report schema

`tools/bench-schema.json` (committed) is the JSON Schema for benchmark reports
(report schema version 1). `tools/bench.py` emits a `report` object inside the
payload written by `--json-out`; the legacy payload shape, `stats()` dict and
exit codes are unchanged. The report records exactly what was measured:

| Block | Content |
| --- | --- |
| `provenance` | repo commit, dirty flag, image ref and digest (`null` when unknown) |
| `host` | platform, machine, Python, CPU model/cores, kernel, memory, filesystem, container runtime |
| `workload` | synthetic fixture definition: world bytes, mod count/bytes, phases, parameters (incl. the trials *requested*) |
| `feature_flags` | CLI knobs plus an allowlist of non-secret env vars — never a full env dump |
| `cache_state` | `cold` / `warm` / `unknown`, declared via `--cache-state` (default `unknown`) |
| `trials` | one raw record per repetition: phase, series, value, unit, exact command |
| `summary` | per (phase, series): repetitions, median, min, max, stdev, raw samples |
| `comparison` | named baseline plus per-series and overall verdict |
| `scope` | what the report does **not** cover (game performance is out of scope) |

Unknown-value semantics: JSON `null` means "not measured or not knowable here"
and is never a measurement of zero. A percentile key that would not be
justified is *absent*, not null. `cache_state: "unknown"` must never be treated
as `cold`. `generated_at` stamps the run and the comparison embeds the
baseline's `generated_at`, so a stale baseline is visible in the data itself.

### Sample-count policy

* **`p95` only at ≥ 20 repetitions; `p99` only at ≥ 100.** Below the threshold
  the keys are absent — an unjustified percentile on a handful of samples
  invites CI comparisons of noise. Dashboards must treat a missing key as "not
  justified", not zero.
* `stdev` is `null` below 2 samples.
* A verdict is `insufficient-data` unless each compared series has ≥ 3
  repetitions on both sides (`MIN_COMPARABLE_SAMPLES`), or the series is absent
  on one side.

## Comparing two runs

```sh
# 1) capture the baseline once, on the same host you will compare on
tools/bench.py --label v1.3.0 --json-out baseline.json
# 2) run the candidate against it
tools/bench.py --baseline baseline.json --baseline-name v1.3.0 \
  --cache-state warm --json-out candidate.json
# 3) self-check a report against the schema contract (exit 0 valid, 1 invalid)
tools/bench.py --validate-report candidate.json
```

Verdicts are `better` / `same` / `worse` / `insufficient-data`, computed per
(phase, series) from the relative delta of medians against a margin of
`max(5%, pooled relative standard error of the medians, capped at 50%)`; the
overall verdict is the worst decided series. The margins are deliberately
conservative, so a real 3–4% regression may verdict `same` on shared hardware
— read the per-series `relative_delta` when you need a finer answer.

## Startup and recovery scenarios

The synthetic harness measures archive and mod-lock work. Startup behaviour is
measured differently, because the interesting numbers are *phase boundaries*, and
those come from the runtime's own log lines (one per stage, with the previous
stage's duration) rather than from a timer wrapped around a synthetic call.

The scenario matrix a native run should cover, with what each one proves:

| Scenario | Fixture | What it proves | Status |
| --- | --- | --- | --- |
| Cold 49-item pack | empty volumes, 49 ids | every stage line appears; per-item lines count to 49; `[WORKSHOP] 49/49 resolved` matches | native — **not run** here |
| Warm, unchanged 49-item pack | same volumes, restart | no transfer for the 48 that are local; `n already local (no transfer)` in the summary | native — **not run** here |
| 49 → 48 (one removed) | same volumes, 48 ids | the 48 keep their bytes; no re-download storm | native — **not run** here |
| 48 → 49 (one added) | same volumes, 49 ids | only the new id transfers | native — **not run** here |
| Reorder only | same ids, new order | identical bytes, correct `modlist.txt` order, no transfer | native — **not run** here |
| One changed pak | tampered fixture | exactly one item re-fetched and re-hashed | native — **not run** here |
| Steam outage | blocked egress | warm start still verifies locally; a cold start fails with the marker line, not a hang | native — **not run** here |
| Interrupted download | SIGTERM mid-transfer | stop honoured in seconds, staging discarded, resume on next start | synthetic **PASS** (`tests/unit/test_streaming.py`) |
| Output flood | 20 000 lines | capture bounded, log rate-limited, no unbounded growth | synthetic **PASS** (`test_capture_is_bounded_even_under_a_flood`) |
| Multi-line GCam errors | recorded fixture lines | grouped by namespace, still printed, not called fatal | synthetic **PASS** (`tests/unit/test_logscan.py`) |
| Ready despite warnings | GCam lines + A2S answer | `Ready` is reported with the warning summary, no false crash | synthetic **PASS** (`test_crash_recovery.py::test_startup_progress_is_published_while_running` + classifier tests) |
| Crash loop → reset | 5 crashes, one reset request | brake engages, container stays up, one launch after the reset, none after a replay | synthetic **PASS** (`test_crash_recovery.py`) |

Record for each native run: stage start/end timestamps from the log, bytes
reported by SteamCMD, items resolved/cached/failed from the `[WORKSHOP]` summary,
A2S latency, and shutdown duration. Quote the log lines, not a re-derivation.

## Methodology rules

1. **Same host only.** Compare runs from one machine, kernel and filesystem.
   macOS arm64 dev-host numbers are comparative-only and must never be compared
   against native `linux/amd64` numbers — different CPU, kernel, filesystem and
   syscall profile. The `host`/`provenance` blocks exist to police exactly this.
2. **Alternate A/B pairs.** Interleave baseline and candidate runs (A B A B …,
   minimum 5 pairs), never all-A-then-all-B, so thermal drift, background load
   and cache warming bias both sides equally.
3. **Label cache state.** Declare `--cache-state cold|warm|unknown` on every run
   and only compare like with like. `cold` requires a reboot or purge-level
   cache eviction to guarantee; if you cannot guarantee it, use `warm` or
   `unknown` and say so.
4. **Provenance hygiene.** Run from a clean worktree (`provenance.repo_dirty`
   must be false for publication-grade numbers) and set `CONAND_IMAGE_DIGEST`
   when benchmarking a built image so the digest lands in the report.
5. **Scope discipline.** Only the synthetic phases may be compared this way.
   Game frame rate, join times and Wine overhead are native gates; no synthetic
   verdict may be quoted as a game-performance claim.

## Soak harness

```sh
tools/soak.py --duration-hours 24 --interval 60 --out soak.jsonl
tools/soak.py --summarise soak.jsonl --require-ready 0.99
```

It polls an existing stack (`docker compose exec -T conan conand status --json`
by default) and appends one JSON line per sample. `--sample-cmd` can add any
extra JSON, for example `docker stats` for the container. The summary reports
the state histogram, the ready fraction, player min/median/max and the number of
failed samples.

`--report-out` writes a machine-readable soak report (schema 2): ready fraction
excluding *and* including declared planned downtime (`--plan` windows, 24 h
minimum enforced), crash/memory/cycle/duration fields and a teardown record.
`--teardown-cmd` tears the stack down at the end and fails the run (exit 2) if
the teardown breaks; `--record-event` logs restart/backup cycles into the same
JSONL. `tools/soak.py --emit-runbook DIR` writes the executable owner runbook
plus a plan template for the 24 h minimum / 72 h preferred native soak.

It never starts or reconfigures a stack: point it at a disposable one (the
optional `--teardown-cmd` is a command you supply, run once at the end).
A native soak of **24 h minimum, 72 h preferred** is an owner gate; the harness
is what makes that gate reproducible. If no host is available, record it as not
run rather than inferring stability from a short run.

## Image size and cold start

Those two are measured by CI on the native build, not by the synthetic harness:

* the image job records `docker image inspect --format '{{.Size}}'` for the
  candidate and for the 24.04 control,
* a cold start is `docker run` on a fresh volume; the runtime's own `status`
  timeline gives `installing → starting → ready`, and A2S readiness is the only
  definition of "ready" used here.

Both numbers belong in `docs/development/v1.3-evidence.md` with the host,
kernel and image digest beside them.

## Image size and layer attribution

`tools/image_inventory.py` answers "why is this image this size" with three
independent views of one image:

```sh
tools/image_inventory.py --image conanexileslegacy:ci --label candidate \
  --json-out candidate.json --markdown-out candidate.md
tools/image_inventory.py --image conanexileslegacy:ci-control --label control \
  --compare-to candidate.json --json-out control.json
```

It records `docker image inspect` size and labels, every `docker history` layer
with its unpacked size, `dpkg-query` `Installed-Size` for every package (name,
version, architecture), the venv's installed distributions, and `du` of the
directories that usually dominate (`libwine`, the venv, locale, man/doc, apt
lists). Run it on the same host for every image being compared; the numbers are
unpacked bytes, not registry transfer bytes.

CI runs it for the 26.04 candidate and the 24.04 control on every build and
uploads `image-attribution` (JSON + markdown). The 24.04 control is the same
Dockerfile with `--build-arg UBUNTU_IMAGE=ubuntu:24.04`, built on the same
runner, so a size difference is attributable to userspace and packaging rather
than to the Dockerfile.

The two Wine experiments are built and measured by the separate
`Wine variants (experimental)` workflow:

| Variant | Build argument | Measured size | Purpose |
| --- | --- | --- | --- |
| default | — | 2.682 GB | the supported build |
| slim | `--build-arg WINE32=0` | **1.903 GB** (−779 MB) | omit `wine32:i386`; Wine prefix + `wine cmd` pass, game unqualified |
| winehq | `--build-arg WINE_FLAVOR=winehq` | **2.413 GB** (−269 MB) | WineHQ stable 11; larger than slim, not selected |

Both run `tools/wine_prefix_smoke.sh` inside the image (create a win64 prefix,
run `wine cmd /c echo`). That is a Wine-level check, **not** a game test: the
native gate is still required before either variant can become the default.

## Optional resource limits

No limits are set by default. If you need them, Compose supports them without
changing the image:

```yaml
services:
  conan:
    # Docker Standalone enforces these; `deploy.resources` alone is Swarm-only
    # and is silently ignored by `docker compose up` on a standalone engine.
    mem_limit: 12g
    mem_reservation: 8g
    cpus: 4.0
    cpuset: "0-3"
```

Rules of thumb:

* **Memory:** the Legacy server plus Wine needs several GiB. An OOM kill looks
  like a crash loop: the game disappears with exit code 137 and the crash brake
  eventually stops automation. Raise the limit before raising restart counts.
* **CPU:** Wine runs the game single-threaded for its main loop. A CPU quota
  below ~2 cores makes saves and mod loading visibly slower; core pinning is not
  a proven win and is not recommended as a default.
* **Disk:** `DISK_MIN_FREE_GB` (default 10) is what the runtime checks before an
  install or update. Give `/backups` room for retention plus one restore.
* **`cpuset`** changes which cores the game may use. Measure before claiming an
  improvement; on a shared host it can make things worse.

Never add `privileged`, `network_mode: host`, a Docker socket mount or disabled
seccomp/AppArmor profiles to "make it faster". Those trade the security model
for no measured gain.
