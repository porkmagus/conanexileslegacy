# Speed/stability/efficiency pass — evidence log (2026-12-12)

This pass integrated five workstreams onto `feat/speed-stability-pass` in one
session: supervisor/worker concurrency robustness, workshop integrity and
startup efficiency, backup/remote/retention integrity, observability, and a
benchmark schema plus soak instrument (see the change inventory below). A sixth
workstream (Agent F, build/dependencies) covers the image build, the supply
chain and scan posture (§9). Engine/Wine
research and a native acceptance run of the published image accompany the code
work; the research lives in [engine-wine-research.md](engine-wine-research.md).

Every number on this page is labelled with its host and conditions. Numbers
measured on the macOS arm64 dev host are **comparative only** and are never
compared against the native amd64 numbers as if they came from the same
machine. "Not run" is a result, not a gap to be filled with an assumption.

| Fact | Value |
| --- | --- |
| Base | origin/main `f4b30e8` — **512 tests green** on Python 3.12.16 (venv) and 3.14 before any change |
| Integrated tip | `b4cb59e` on `feat/speed-stability-pass` — six workstreams: the five-workstream integration `23cc710` (22 commits, 31 files, +4805/−134) plus Agent F's 3 commits and merge `b4cb59e` |
| Tests | 512 → **614** at `23cc710` (lead-verified, Python 3.12.16 **and** 3.14.10) → **617** at `b4cb59e` (512 + 102 + 3; verified in the docs pass: full suite exit 0, 617 collected) |
| Gates | `ruff`, `compileall`, `tools/check_docs.py`, `tools/check_compose.sh` (21 checks), `tools/check_workflows.py` (6 files at `23cc710`, **7** at `b4cb59e`), `shellcheck` — all green (lead-verified at `23cc710`; suite + the three doc gates re-run green at `b4cb59e`) |
| Dev host | macOS arm64, Python 3.12.16 venv — unit tests and comparative measurements only |
| Native host | `server2`, `linux/amd64`, i5-4570T 4 vCPU, 15 GiB RAM, Ubuntu 26.04, kernel 7.0.0-48, SATA SSD |
| Native reference image | `ghcr.io/porkmagus/conanexileslegacy:1.3.0` @ `sha256:a99306a375adc97325200abf2cd8f3b1550d695ea8217bc61c3bc2532450dcf3` (published, pre-pass runtime) |
| Game build | Steam app 443030 beta `conan-exiles-legacy`, buildid **24269196** (appmanifest + conand agree) |

One integration seam was resolved at merge time: the benchmark work-count spies
watched the pre-hardening primitives (`sha256_file`, `os.link`,
`shutil.copyfile`, `Path.rglob`) while the workshop pass had moved sync hashing
to `_hash_stable`, staged placement to `_copy_with_digest` and traversal to
`os.scandir`, and banned hardlinks into generations. Commit `23cc710` pins the
combined contract instead (see §3.1).

## 1. Change inventory (code/tooling commits `f4b30e8..b4cb59e`; docs commits excluded)

| Workstream | Commits | Areas | Tests added | Suite in its worktree |
| --- | --- | --- | --- | --- |
| A — engine/Wine research + native acceptance | `d2fe74d`, merge `39ff3c5` | `docs/development/engine-wine-research.md` (new) | 0 | n/a (doc + host run) |
| B — supervisor/worker robustness | `375b365`, `0baefc6`, `adffe89`, merge `70bffa8` | `jobs.py`, `daemon.py` | +12 | 524 |
| C — workshop integrity + startup efficiency | `d09bfbf`, `d752351`, merge `018ae57` | `mods.py`, `modlock.py`, `steam.py` | +14 | 526 |
| D — backup/remote/retention integrity | `b139698`, `965d168`, `30ee38f`, `09570f2`, `a18ce01`, merge `0e6800c` | `backup.py`, `remotequeue.py`, `remote.py`, `retention.py`, `encryption.py`, `envcfg.py` (one reader block), `tools/bench_backup.py` (new) | +31 | 543 |
| E — observability | `dbfefdc`, merge `9caa495` | `metrics.py` | +2 | 514 |
| G — benchmark schema + soak instrument | `bc3f58a`, `293c197`, merge `575eb16` | `tools/bench.py`, `tools/soak.py`, `tools/bench-schema.json` (new) | +43 | 555 |
| F — build/dependencies audit | `793f7b3`, `d26b16a`, `305b419`, merge `b4cb59e` | `src/Dockerfile` (comment), `.github/workflows/wine-variants.yml`, `.github/workflows/scan-compare.yml` (new), `tests/unit/test_image_tools.py` | +3 | 515 |
| Integration follow-ups | `f144476` (lint clean `bench_backup`), `23cc710` (pin combined work-count contract) | `tools/`, `tests/unit/test_bench_tools.py` | — | — |

512 + 102 = 614 at `23cc710` (lead-verified: green on Python 3.12.16 and 3.14.10);
+3 from Agent F makes **617** at `b4cb59e` (verified in the docs pass: full suite
exit 0, 617 collected).
Every new test was demonstrated failing against unpatched code first where it
was a bug-fix test (per-workstream reports record the red runs).

## 2. Acceptance gate table

| Gate | Status | Evidence |
| --- | --- | --- |
| S1 Baseline | **PASS** | `f4b30e8` = 512 tests green on 3.12.16 and 3.14 before any change; published image 1.3.0 pinned as the native reference |
| S2 Parallel delivery | **PASS** | 6 workstreams integrated (22 commits to `23cc710` + Agent F's 3 commits and merge `b4cb59e`); 614 tests green on 3.12.16 and 3.14.10 at `23cc710`, 617 at `b4cb59e`; ruff/compileall/check_docs/check_compose(21)/check_workflows(7 files)/shellcheck green; one merge-time seam pinned by `23cc710` |
| S3 Lifecycle | **PASS** | Agent B: +12 tests (524) — planned stops excluded from the crash brake, unverified-install relaunch refusal, worker survives `SystemExit`, no silent staging leaks, `wait_idle` publication ordering, honest A2S player counts |
| S4 Mod efficiency | **PASS** | Agent C: +14 tests (526) — verified reuse (never metadata), no mutable inodes in generations, TOCTOU refusal; work counts pinned (§3.1) |
| S5 Startup | **PASS** | Startup work pinned by tests: no-op sync writes only the state record, one staging walk per download (was two), verified install reuse; reference phase timings recorded (§3.2) |
| S6 Backup efficiency | **PASS** | Agent D: +31 tests (543) — atomic finalisation, one-pass streaming restore, two-phase install, single-pass queue fixes; restore extraction 0.37 s → 0.15 s (comparative only, §3.3) |
| S7 Resource isolation | **PASS** | `BACKUP_LOW_PRIORITY` opt-in knob (+4 encryption tests) with kernel caveats documented; the runtime process is deliberately never reniced; whole-service deprioritisation documented as cgroup `CPUWeight`/`IOWeight` |
| S8 Wine & engine | **PARTIAL** | Research merged and labelled VERIFIED/HYPOTHESIS ([engine-wine-research.md](engine-wine-research.md)); Wine 10.0 behaviour confirmed in the native run. **Tick rate: NOT MEASURED** — no trustworthy counter exists server-side and the `Engine.ini` net-rate keys remain HYPOTHESIS; slim and WineHQ-11 variants UNQUALIFIED |
| S9 Observability | **PASS** | Agent E: +2 tests (514) — `/metrics` scrape survives a maintenance plan (was 500), one state-file read per scrape; scrape costs measured (§3.4) |
| S10 Native client | **NOT RUN** | No game client on the acceptance host; owner steps recorded in §5 (join, character persistence, modded join) |
| S11 Stability | **PARTIAL** | 24 h self-teardown soak armed on `server2` at 2026-12-12T10:23:20Z; **not yet harvested at time of writing** (§6). The soak instrument itself landed in code (`tools/soak.py`) |
| S12 Security | **PASS** | Agent F: all 31 code-scanning alerts dispositioned — 29 fixed 2026-12-12 (22 via the Dockerfile `apt-get upgrade` build rescan, 7 via the pebble removal), 2 dismissed `won't fix` with evidence (libgphoto2 CVE-2026-138158: fix published in no resolute pocket, `-proposed` deleted, hard `Depends` of `libwine`; attack path needs a USB camera and the container exposes no USB/udev). Zero open alerts at report time; all 8 requirements pins hash-verified against published wheels (§9) |
| S13 Delivery | **PASS** | 22 commits for the five workstreams on `feat/speed-stability-pass`; all static gates green (lead-verified at `23cc710`, re-run green in the docs pass); `tools/bench-schema.json` committed as the machine-readable format; raw evidence bundle deliberately not committed (§8) |

## 3. Before/after measurements

### 3.1 Mod sync work counts (Agent C) — algorithmic counters

Operation counts from a counting harness (hash passes, byte copies, atomic text
writes) over N synthetic single-pak items; `cold` = first sync into an empty
mods root, `warm` = immediate re-sync of the identical set, `corrupt` = re-sync
after a same-size byte flip in the active generation. The counters are
host-independent; the harness ran on the **macOS arm64 dev host (comparative
only)** and is not wall-clock evidence.

| Scenario | Baseline (f4b30e8) | After (this pass) |
| --- | --- | --- |
| Cold sync, N items | N hashes, N hardlink placements, 3 writes | N hashes, N digest-copies (one read pass each), 3 writes |
| Warm (no-op) re-sync | N hashes, 0 copies, **3 writes** (manifest + modlist rewritten) | **2N hashes**, 0 copies, **1 write** (state record only) |
| Corrupt same-size pak | silently kept, reported success | repaired in 1 copy + 1 write |
| Empty managed list | 2 writes | 2 writes |

Reading the deltas: the warm hash count **rises from N to 2N** — the second
pass is the content proof that reuse requires ("a same-size modified pak must
never be accepted"); that cost is the deliberate price of correctness. The warm
activation writes drop from 3 to 1 (`manifest.json`/`modlist.txt` are rewritten
only when content changed), and a corrupt generation is now repaired instead of
blessed. Cold placement copies bytes (with the digest computed during the copy)
instead of hardlinking mutable staging inodes into a generation. The combined
contract at the integrated tip is pinned by
`test_bench_tools.py::test_noop_mod_sync_hashes_once_per_pak_and_copies_nothing`
(`23cc710`): 3 hashes + 3 digest-copies on first activation of a 3-pak fixture,
2N hash-proven reuse with zero copies on a verified no-op, one `os.scandir` per
existing item dir, and `os.link`/`shutil.copyfile` never called.

### 3.2 Native phase timings — `server2`, published image 1.3.0 (pre-pass runtime), game build 24269196, 0 players

These are single-run acceptance timings for the **published 1.3.0 image** (the
pass's own code is not yet in an image — see Agent F, §9). They are the native
reference for warm-restart expectations, not a before/after pair for the pass.
Raw timestamps: evidence bundle (`cel-reports/a-native/`, not committed).

| Phase | Duration | Conditions |
| --- | --- | --- |
| `docker pull` (3.76 GB image) | 2m29s | once, before the stack |
| `compose up` → conand started | 3s | |
| Branch resolution | 48s | cold only |
| SteamCMD depot install + verify | 86s | cold only (`steam update starting` → `verified`) |
| INI generation | 7s | cold only |
| Game launch (Xvfb + game pid) | 2s | |
| Game boot → query port up | 89s cold / 59s warm | first boot includes one-time settings migrations |
| **Cold total (`compose up` → A2S up)** | **3m59s** | empty volumes |
| **Warm restart (`compose up` → ready)** | **64s** | verified install present, no download; world load 2.6 s / 11 actors |
| **Clean shutdown** (`compose stop`) | **11s** and **9s** (two runs) | `world saved on shutdown evidence=database write`, `clean_save=True` |
| External auto-heal stop → clean | 29s | third-party agent restarted an unhealthy container; the stop was graceful |

Gates from the same run: A2S probe `players=0/40 proto=2` (pass, twice);
`conand rcon help` and a shutdown broadcast round-trip over RCON (pass, RCON
private); manual backup `20261212T101853Z-1abd91db` (20 files, build 24269196,
`.sha256` sidecar, uid 1000); save survives restart (0 → 11 actors);
`conand doctor` 12 pass / 0 warn / 0 fail; container integration suite **32
passed, 0 failed** (tests at `f4b30e8`). Resource model at idle: game RSS
3.88 GB, container 4.10 GiB / 15 GiB, CPU ≈ 87 % of one core steady (idle
busy-loop tolerance of the Shipping server under Wine — noted, not judged).

### 3.3 Backup pipeline (Agent D) — macOS arm64 (Apple M4, 24 GiB, APFS, warm page cache): comparative only

| Pass over one archive | Before | After (shipped) |
| --- | --- | --- |
| Restore extraction (validate + manifest + extract), 537 MB incompressible | 0.37–0.41 s (three decompress passes) | **0.15 s (2.5×)** — one streaming pass |
| Same, 2 MB archive | 0.21 s | **0.06 s (3.5×)** |
| `verify()` | 0.28 s | unchanged (streaming verify measured slower — rejected) |
| Sidecar SHA-256 read | 0.18 s | unchanged (tamper check) |
| Upload manifest facts | one full re-inflate of the finished archive | 0 — `build`/`mod_ids` recorded at enqueue (legacy fallback kept) |

Supporting measurements, same host (comparative only): SQLite snapshot 35 MB →
0.05 s, 277 MB → 0.34 s; SHA-256 2.8–2.9 GB/s; peak RSS 54 MiB through the
fixture set; remote-queue journal 150 fsync'd mutations in 0.04 s on macOS
(**on Linux ext4 each fsync is a journal flush — expect ~10–100 ops/s**; the
per-mutation fsync is deliberate durability). `tools/bench_backup.py` is the
committed, reproducible benchmark for this pipeline.

### 3.4 Metrics scrape cost (Agent E) — macOS arm64 synthetic: comparative only

| Workload | Median | p95 | n |
| --- | --- | --- | --- |
| `collect()` state-only scrape (0 archives) | 58.8 µs | 64.3 µs | 200 |
| `collect()+render()` full scrape (0 archives) | 117.7 µs | 122.9 µs | 200 |
| `collect()` with 500 archives in the backups dir | 2010.6 µs | 2052.8 µs | 200 |
| `collect()+render()` with 500 archives | 2125.7 µs | 2200.5 µs | 200 |
| one state-file read | 13.6 µs | 15.2 µs | 1000 |

Deltas: the eliminated duplicate state read saves ≈ 13.6 µs per scrape; the
backups-directory walk is the dominant per-scrape cost and grows linearly with
retention (≈ +1952 µs at 500 archives). At real scrape intervals (15–30 s) this
is harmless; see [performance](../performance.md) for the operator guidance.
With `METRICS_ENABLED` the only recurring cost is one `collect()+render()` per
scrape plus the sampler tick — no hot-path instrumentation exists anywhere else
(algorithmic fact, not a timing claim).

## 4. Accepted and rejected experiments

Each workstream report carries its own rejected-experiment list; the summary:

* **A (research):** rejected `-nomansmanc` (zero footprint in any doc or forum —
  garbled folklore, do not use) and the esync/fsync flags (Proton-only env
  switches, no-ops under stock Wine). Accepted as VERIFIED: RCON Source
  protocol + quirks, launch-flag documentation, Wine 10 vs 11 sync story.
  Tick-rate knobs stayed HYPOTHESIS (§7).
* **B:** rejected per-class bounded queues (single-flight is the design;
  refused submits retry every tick), condition-variable `wait_idle` (churn),
  bare `except BaseException` (lint B036; `(Exception, SystemExit)` + `finally`
  covers it), and nulling `self.child` in `_stop_game` (the dead child's exit
  code is still needed).
* **C:** rejected a persistent identity cache to skip warm re-hashing
  ("metadata is a hint, never authorization"), a `presence + size` no-op gate
  (forbidden — accepts same-size corruption), keeping `os.link` with a
  hash-verify (mutable inode would still enter the generation), dropping Steam
  `validate` (only mechanism that re-fetches bad chunks), and a shared-helper
  refactor needing non-owned files.
* **D:** rejected streaming single-pass `verify()` (measured *slower*: 0.69 s vs
  0.28 s on 537 MB), merging verify + extraction (changes error precedence),
  hashing while writing (weakens write verification), `posix_fadvise(DONTNEED)`
  (the upload re-reads the archive next), changing the default compression
  level 9 → 6 (no workload evidence), batching journal fsyncs (weakens crash
  durability), renicing the runtime (nice is inherited by the game child), and
  volume-layout/rate-limiter controls (designed, not landed — larger than "small
  and safe").
* **E:** rejected caching the backups inventory (changes `conand_backup_*`
  freshness semantics), A2S latency percentiles (no honest window at
  1-sample-per-interval rates), and log event rate-limiting (changes observable
  log output).
* **G:** rejected timing-based regression tests (flaky on shared runners; exact
  operation counts instead), the `jsonschema` dependency (hand-rolled validator,
  schema-tested), instrumenting `src/cond` (test spies only), always-emit
  percentiles (omission is the honest encoding below the sample threshold), and
  sub-second soak intervals (record-level fixtures instead).
* **F:** rejected pinning `-proposed` for libgphoto2 (policy; the entries are
  deleted anyway), removing libgphoto2 to clear the alerts (hard `Depends` of
  `libwine` for an unreachable attack path), `apt-get dist-upgrade` (can
  add/remove packages), making `WINE32=0` or WineHQ-11 the default (both
  unqualified for the game), bumping `python-dateutil` to 4.0.0 (botocore caps
  it at `<3.0.0`), stripping docs/man/locales for size (nothing proves they are
  unused), SHA-pinning every third-party action (repo-wide churn with Dependabot
  implications — handed to the lead, §10), and folding compressed-size
  measurement into `tools/image_inventory.py` (minutes per CI run).

## 5. NOT RUN — native client gates (owner steps)

No game client was available on the acceptance host; these remain owner gates
with the steps recorded in the acceptance report:

| Gate | Owner steps |
| --- | --- |
| Legacy client join | On a Windows box, opt the *game* (app 440900) into beta `conan-exiles-legacy`, match build 24269196, direct-connect to the acceptance stack's game port. Expect `PreLogin` → logged in → Character Creation, and A2S `players=1/40` |
| Character persistence | Finish character creation, log out, reconnect and confirm the same character; then `conand backup` + restart + re-login |
| Modded join | Set `MOD_IDS=880454836` (Pippi), restart, confirm `.pak` generation + `/Game/Mods/…` load lines + modded client join |
| Public server-browser listing | Needs WAN UDP forwarding at the edge — deliberately out of scope |

## 6. Soak status (PARTIAL)

Soak conditions were met after the shakedown (clean run, 16 G free > 10 G
threshold), so **one detached soak stack is running** on `server2` (project
`cel-a`, 4th boot, warm, ready 2026-12-12T10:24:24Z). A **24 h hard
self-teardown is armed** (`soak_teardown.sh`, `setsid nohup`, **armed
2026-12-12T10:23:20Z**): after 86400 s it harvests logs, runs `docker compose
down -v` for this run's resources only and writes `FINAL_STATUS`. The soak has
**NOT been harvested at time of writing** — this gate stays PARTIAL until the
harvest is collected.

Harvest before the 24 h timer fires (from the acceptance runbook):

```bash
ssh -i ~/.ssh/homelab_key sean@192.168.4.11 \
  'docker logs -t cel-a-conan-1 > soak-live.log 2>&1; docker exec cel-a-conan-1 conand status; docker exec cel-a-conan-1 conand doctor'
```

Verify the timer is still armed: `ssh … 'pgrep -af soak_teardown.sh; cat
/home/sean/cel-accept/a-native/TEARMED'`. Early teardown (replaces the timer):
`kill <teardown pid>; docker compose down -v` in the run directory. Nothing of
the run outlives 24 h without a teardown path.

## 7. Tick rate — NOT MEASURED

No trustworthy tick counter exists in the observable surface (server log, A2S,
conand). The dedicated server log for build 24269196 contains **no** "max tick
rate" boot line across four boots; the only tick-related lines are
`UNetDriver::TickDispatch` startup stall warnings (≈ 27–30 s between netdriver
ticks during world load), and their `DeltaTime: 0.03` is *consistent with* a
30 Hz target but is **not** a rate measurement. The UE4-generic `Engine.ini`
keys (`NetServerMaxTickRate` et al.) remain **HYPOTHESIS** for this build —
generic INI keys are not automatically honored (`MaxPlayers` precedent).
Measurement protocol (client-side counter on a disposable instance) in
[engine-wine-research.md](engine-wine-research.md).

## 8. Reproducing the measurements, and raw artifacts

**Machine-readable format.** `tools/bench-schema.json` (committed) is the
benchmark report schema (report schema version 1). `tools/bench.py` emits the
report additively under the bench payload's `report` key: provenance (commit,
image ref/digest), host metadata, workload definition, `cache_state`, raw
trials, per-(phase, series) summaries and a baseline comparison with verdicts
(`better`/`same`/`worse`/`insufficient-data`). `null` means "not measured", never
zero; a percentile key that would not be justified is absent, not null.
Methodology rules (alternating A/B pairs, same-host-only comparisons,
cache-state labelling, sample-count policy) are in
[benchmarks](../benchmarks.md).

```sh
# capture a baseline, then compare a candidate against it on the SAME host
tools/bench.py --label v1.3.0 --json-out baseline.json
tools/bench.py --baseline baseline.json --baseline-name v1.3.0 --cache-state warm
# self-check a report against the schema contract (exit 0 valid / 1 invalid)
tools/bench.py --validate-report baseline.json
# reproducible backup-pipeline benchmark (Agent D)
python3 tools/bench_backup.py
# soak: emit the executable owner runbook + plan template, then run with the plan
tools/soak.py --emit-runbook /path/to/soak-dir
tools/soak.py --plan /path/to/soak-dir/soak-plan.json --report-out soak-report.json \
  --teardown-cmd 'docker compose down' --duration-hours 24
```

`tools/soak.py` reports ready fraction excluding and including declared planned
downtime (`--plan` windows, 24 h minimum enforced), crash/memory/cycle/teardown
fields, and exits non-zero on a broken teardown. A 24 h minimum / 72 h preferred
native soak on the acceptance stack is the stability gate (S11).

**Raw artifacts policy.** The full agent reports and the native run's log
bundle (sanitized `a-native/` logs, timings, doctor/status/A2S captures) exist in
the pass's evidence bundle on the lead's machine and are **deliberately not
committed** to this repository. Nothing this pass committed contains test
fixtures at real-world size, secrets, keys, game assets or player data; the
committed machine-readable artifacts are `tools/bench-schema.json` and the tools
that produce/consume reports.

## 9. Build and dependencies (Agent F)

Commits `793f7b3`, `d26b16a`, `305b419` (+3 tests; suite 515 in its own worktree,
based on `f4b30e8`), merged as `b4cb59e`. Every claim below is locally verified
in the workstream report (`cel-reports/f.md` — evidence bundle, not committed);
its §2 carries the verbatim commands and raw output.

**Security posture (S12): zero open code-scanning alerts.** All 31 alerts are
dispositioned: 29 fixed on 2026-12-12 (22 by the Dockerfile's `apt-get upgrade`
build rescan at 04:48Z, 7 by the pebble removal at 08:26Z), and 2 dismissed
`won't fix` with evidence — libgphoto2 (CVE-2026-138158): the upstream fix is
published in **no** resolute pocket (the `.3` version was never published,
`-proposed` entries are deleted; Launchpad-verified), libgphoto2 is a hard
`Depends` of `libwine` (amd64) and `libwine:i386` (via `wine32`), and the
attack path needs a malicious USB camera the container cannot expose (no
`/dev/bus/usb`, no udev). `apt-get upgrade` picks a real fix up when Ubuntu
publishes one; never pin `-proposed`.

**Build (`src/Dockerfile`).** The `apt-get upgrade` that lands security-pocket
fixes shares the single install `RUN` — no extra layer (the old comment claimed
otherwise; corrected in `793f7b3`). Plain `upgrade` never adds or removes
packages, so a fix that needs a *new* binary package must be added to the
install list. The accepted tradeoff is that image content becomes a function of
build date (the base digest still pins the starting point); compensating
evidence is the weekly freshness build with package inventory, per-build
`tools/image_inventory.py` artifacts, and `/etc/conand-image.json` provenance in
every image. `dist-upgrade` was rejected (it can add/remove packages).

**Supply chain.** `src/requirements.txt` is fully current — boto3/botocore
1.44.23, jmespath 1.1.0, s3transfer 0.19.3, six 1.17.0, urllib3 2.8.0,
prometheus-client 0.26.0 — and all 8 `--hash=sha256` values match the published
wheels exactly (PyPI JSON API, 2026-12-12). `python-dateutil` stays 2.9.0.post0
deliberately: botocore declares `python-dateutil<3.0.0,>=2.1`, so 4.0.0 is
uninstallable — this is a constraint, not a stale pin.

**CI workflows.** `wine-variants.yml` lost its stale
`fix/v1.3-final-hardening` push trigger (now `workflow_dispatch` + weekly
schedule) and passes matrix values to shell only through `env:`
(`VARIANT_NAME` / `VARIANT_ARGS`). The new `.github/workflows/scan-compare.yml`
is dispatch-only and non-blocking: Trivy scans of any two published refs, a
new/fixed-CVE diff into the step summary, one pip-audit, artifact upload — it
never builds, pushes or gates a release. `tools/check_workflows.py` now passes
over **7** workflow files.

**WineHQ 11 source (verified 2026-12-12).** `dl.winehq.org` resolute serves
`wine-stable 11.0.0.0~resolute-1` in `main/binary-amd64` and **no**
`binary-i386` index (HTTP 404), so the WineHQ variant is amd64-only — it cannot
install `wine32`. It stays a build-arg variant, **unqualified for the game**
until the acceptance battery passes, and must never become the default.

### Deferred owner commands — variant build + qualification battery

**Run only after the 24 h soak (§6) is harvested.** The verbatim, owner-ready
runbook is `f.md` §8 (evidence bundle, not committed): sequential cold builds of
the three variants (default, `WINE32=0`, WineHQ 11) on `server2`, the
qualification battery from [engine-wine-research.md](engine-wine-research.md)
§6.2 per variant (cold start, A2S probe, `conand status/doctor/rcon help/backup`,
ntsync engagement record, memory capture, two clean stops + one warm restart,
`tests/integration/run.sh`), then image inventory and size comparisons against
the published control. Baseline to diff against (`server2`, image `1.3.0` /
game build 24269196, 2026-12-12): depot install+verify **86 s**, INI gen **7 s**,
launch→query **89 s** (first boot), cold total **3m59s**, warm restart **64s**,
clean shutdown **9–11s**, integration suite **32 passed / 0 failed**. The
runbook's guard steps abort on a leftover soak container, busy ports or ≤3 G
free disk, and mark the WineHQ variant **unavailable** (never substituted with
wine-devel/staging) if its source check fails.

## 10. Risks, observable behaviour changes, rollback

**Behavioural changes operators may notice** (all deliberate; each is pinned by
tests in its workstream):

* `players` / `max_players` in status output are now **null while the A2S query
  is failing**, instead of showing the last known count as current. Unknown
  reads as unknown. This is the one observable behaviour change with no opt-out
  (Agent B).
* Crash recovery **refuses to relaunch an unverified or half-updated install**
  and idles in DEGRADED with "install is not verified; not restarting", instead
  of crash-backoff relaunching (Agent B).
* Shutdown notifications on runs where the last stop failed to confirm a world
  save carry the **warning variant instead of "The world was saved and
  confirmed."** Exit code is unchanged (0) (Agent B).
* Backup/restore I/O errors surface as **`BackupIOError(BackupError, OSError)`**
  — a `ConanError` for the CLI (exit codes instead of tracebacks) and an
  `OSError` for callers matching errno semantics. The dual inheritance exists to
  preserve a pre-existing `pytest.raises(OSError)` pin (Agent D).
* **Retention keep-budget semantics**: only complete backups (archive + manifest)
  fill the keep budget, orphan manifests are cleaned at any age, and mismatched
  archives are left untouched (Agent D).
* A warm (no-op) mod sync costs **2N hashes** per poll/boot (was N): content
  proof is the price of never reusing bytes without verification (Agent C).
* Symlinked `.pak` entries are never enumerated; an item whose only paks are
  symlinks becomes "unavailable" (explicit error; `MOD_SKIP_UNAVAILABLE` still
  applies) (Agent C).
* Soak tooling: unparseable tail lines in a JSONL are skipped and counted
  (`unreadable_lines`) instead of aborting summarisation; new exit codes 2
  (broken teardown) / 3 (invalid plan) (Agent G).

**Other risks.** `BackgroundWorker` gained an optional `on_drop` hook and an
internal completing flag (API additive; `busy`/`stats`/`submit`/`poll`/`JobResult`
unchanged). Cold-path mod sync transiently holds staging + generation on disk
(a 40-mod pack ≈ double mod bytes during sync; ENOSPC now fails cleanly with the
previous generation intact). Crash backoff can still stall the supervisor up to
300 s (known, deferred: segmentation needs a behaviour decision). The pre-pass
runtime timed on `server2` is not the pass's runtime — native re-measurement
needs the pass's image. **Follow-up for the lead (not in CHANGELOG):**
third-party GitHub Actions are pinned by mutable version tags, not commit SHAs;
repo-wide SHA-pinning (with Dependabot re-tuning) is the deliberate next step
(f.md F6). The `apt-get upgrade` build makes image content a function of build
date (§9) — accepted, with the weekly freshness inventory as compensating
evidence.

**Rollback.** Revert the integration merge commits on the branch
(`9caa495`, `575eb16`, `70bffa8`, `018ae57`, `0e6800c`, `39ff3c5`, `b4cb59e`)
plus the two follow-ups (`f144476`, `23cc710`), e.g. `git revert -m 1 <merge>` in
reverse integration order. The pass ships **no schema migration**: backup archives
remain v1.0–v1.3 format (manifest schema 1) and restore under either revision.
The `RemoteOp` journal's additive `build`/`mod_ids` fields are written only by
this pass's code; the pre-pass reader's behaviour on such journals is **not
tested** — roll back the code before letting the old runtime consume a
pass-written journal, or verify that first.
