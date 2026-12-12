# Runtime performance sprint — evidence

Baseline: `main` at `04c8aa6d096556b370de43bdfe6ba03916a1aa4a` (all seven CI
jobs green, run 48936726786, 492 unit tests). Every number below was measured in
this pass or is explicitly marked unavailable.

## Change table

| # | Change | Baseline | Candidate | Delta | Confidence | Decision |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Steam check / Workshop poll / scheduled backup moved to a single-flight worker | 0.33 s of work inside the supervision loop per slow job | submit **0.019 ms**, poll **0.006 ms** while it runs | loop no longer blocks | high (direct measurement) | **accepted** |
| 2 | Prepared Workshop candidate reused at activation | change check downloads + hashes, maintenance downloads + hashes again | check downloads + hashes once; activation reuses it | one full pack download + hash avoided per changed set | high (unit-tested, byte-identical candidate) | **accepted** |
| 3 | `BACKUP_COMPRESSION_LEVEL` (1–9) | level 9 fixed | level configurable, default 9 | level 1: −18.6% CPU, +0.4% bytes on 32 MiB mixed | medium (synthetic, data-dependent) | **accepted as opt-in; default unchanged** |
| 4 | State writes serialised with the worker | one writer | one writer at a time (`_state_lock`) | removes a temp-file race | high (code-level) | **accepted** |
| 5 | `loop_lag` + `worker` in state JSON | absent | additive fields | observable bottleneck | high | **accepted** |
| 6 | `WINE32=0` slim image | 2.682 GB | 1.903 GB | −779 MB | high for size, **none for game compatibility** | **deferred** (native gate) |
| 7 | WineHQ stable 11 | 2.413 GB measured | — | larger than slim | — | **rejected** for default |
| 8 | Lower gzip default | level 9 | level 1/3/6 | small size cost for CPU | medium | **rejected as default** (data-dependent) |
| 9 | Game tick / net rate knobs | unknown effective cap | not mapped | — | none | **deferred** (no verified Legacy key) |
| 10 | Host sysctl / pinning / priorities | — | — | — | none | **rejected** (unsupported as defaults) |

## Raw synthetic results (2026-12-12)

Host: macOS arm64, 10 CPUs, Python 3.12.16, Docker daemon unavailable. Synthetic
fixtures only.

```
backup-compression (32 MiB, mixed entropy)
  level 1: 0.279 s  16.92 MB  ratio 1.004
  level 3: 0.285 s  16.92 MB  ratio 1.004
  level 6: 0.307 s  16.87 MB  ratio 1.001
  level 9: 0.342 s  16.86 MB  ratio 1.000
worker-responsiveness
  submit_ms median 0.019  poll_ms median 0.006  job_s median 0.334
```

Reproduce with `tools/bench.py --phase compression --phase worker --size-mb 32 --trials 3`.

## Gates

| Gate | Status | Evidence |
| --- | --- | --- |
| P1 Reproducible baseline | **PASS (synthetic)** | dated JSON from `tools/bench.py`, environment block included; native game baseline NOT RUN |
| P2 Loop responsiveness | **PASS (synthetic + tests)** | worker never runs inline; maintenance defers while a backup runs; shutdown bounded; unit tests for scheduling, application, deferral |
| P3 Warm mod/startup efficiency | **PARTIAL** | prepared candidate avoids the second download+hash in unit tests; no native byte measurement |
| P4 Backup compression tradeoff | **PASS (synthetic)** | levels 1/3/6/9 measured; restore/verify still pass; default unchanged |
| P5 Metrics/idle overhead | **PARTIAL** | `loop_lag`/`worker` added; no before/after idle CPU measurement (no Docker locally) |
| P6 Security/failure tests | **PASS (unit)** | stale candidate, changed selection, missing staging, worker error, backup-busy deferral |
| P7 Existing + new tests | **PASS** | 511 tests locally on 3.12 and 3.14; CI matrix + container suite on the PR |
| P8 Native game/client | **NOT RUN** | no authorised host/client |
| P9 Native CPU/memory/tick | **NOT RUN** | no native baseline; no verified tick counter |
| P10 Native soak/recovery | **NOT RUN** | needs host; commands in `docs/development/acceptance/` |
| P11 Tuning examples | **PASS** | `examples/resource-profiles/` validated by `check_compose.sh`; no new ports/services |
| P12 Security/dependencies | **PASS** | no dependency change; pip-audit clean; Trivy comparison unchanged |
| P13 Docs/delivery | **PASS** | this file, `docs/performance.md`, draft PR, no publish |

## Native runbook (owner)

1. Build the exact commit locally or use the candidate digest; do not use a test
   image on a production host.
2. `docs/development/acceptance/` — start the stack on 7877/7878/27115 with fresh
   volumes.
3. Record the baseline described in `docs/performance.md`: A2S p50/p95/p99,
   game CPU/RSS and cgroup memory from `/sys/fs/cgroup`, restart timing, and one
   backup with a Workshop poll running.
4. Compare with the previous image on the same host/kernel/world copy; three
   trials, medians.
5. Soak 24 h with `tools/soak.py`, then repeat the backup during play.

Tick/frame time is only reportable if a documented Legacy counter is found and
verified against the build. None was established here; do not infer it from A2S.

## Known limitations

* No native game or Docker measurement was possible on this host; every
  "PASS" above is unit/synthetic unless stated.
* The compression tradeoff is data-dependent; the mixed fixture is a proxy, not
  a player world.
* A running backup cannot be cancelled; shutdown waits at most
  `min(60, SHUTDOWN_TIMEOUT)` and then proceeds.
* The worker is single-flight by design: a long Steam outage delays the next
  background job (not health, not shutdown).
