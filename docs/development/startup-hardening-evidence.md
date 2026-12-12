# Startup UX, crash recovery and one-file deployment — evidence

**Baseline:** `main` @ `3463d4a28b966b74c863af79917eb2a76471462b`
(merge of PR #16, "Speed, stability and efficiency pass"). The brief's
"last inspected main" `f4b30e8` was already superseded by that merge, so this
pass started from `3463d4a` and the tree was clean (`git status --porcelain` = 0
lines) before the first edit.

**Branch:** `feat/startup-ux-recovery`. **Release state:** no tag exists in the
repository and none was created; the published image is unchanged by this branch.
**Production:** untouched.

What this pass adds, in the order it matters to an operator:

1. live, honest startup progress from the first second (`[STARTUP n/6]`,
   `[WORKSHOP i/N]`, `[HEARTBEAT]`);
2. a crash brake that is configuration instead of a hardcoded constant, and that
   a single command can clear on a live supervisor without recreating the
   container;
3. one canonical Compose file with every supported setting and no `.env`
   requirement, guarded by a checker;
4. a bounded classifier for the engine's `Couldn't find file for package` noise,
   kept separate from real fatal evidence.

## Gates

Legend: **PASS** = observed on this machine, **PARTIAL** = implemented and
unit-tested but the end-to-end path cannot be exercised here, **NOT RUN** = not
possible on this host (no Docker daemon, no Legacy client), with the exact
command to run it.

| Gate | Requirement | Status | Evidence |
| --- | --- | --- | --- |
| U1 | Live progress before SteamCMD exits | **PASS** | `tests/unit/test_streaming.py::test_lines_arrive_before_the_child_exits` and `::test_idle_hook_fires_while_the_child_is_silent` — first line is observed < 250 ms into a 350 ms child; ≥ 3 idle ticks during a silent 600 ms child |
| U2 | Heartbeat under silence, bounded output | **PASS** | `test_progress.py::test_heartbeat_reports_stage_elapsed_and_last_activity`, `::test_heartbeat_is_silent_before_the_interval`, `test_streaming.py::test_capture_is_bounded_even_under_a_flood` (20 000 lines, capture capped at 64 KiB) |
| U3 | True per-item counts, no invented percentages | **PASS** | `test_progress.py::test_per_item_lines_use_the_requested_order`, `::test_progress_without_a_denominator_reports_no_percentage`, `test_steam_stream.py::test_parse_event_never_invents_a_percentage_without_a_denominator`, `::test_workshop_summary_separates_local_content_from_transfer` |
| U4 | Unchanged 49-item warm start avoids a full transfer | **PARTIAL** | The per-item "already local" probe (`SteamClient.workshop_item_present`) and the grouped summary line are unit-tested; the 49-item native measurement is **NOT RUN** (no Legacy client here) |
| U5 | One removed/added/changed mod and reorder reuse bytes safely | **PARTIAL** | Pre-existing generation/plan machinery is unchanged and still covered by the existing mod suite; this pass only adds the report of local content. Native 49→48 / 48→49 / reorder timing **NOT RUN** |
| U6 | Integrity, rollback, lockfile, interrupted staging | **PASS** (unchanged) | Existing suite: `test_mods.py`, `test_modlock.py`, `test_recovery.py`; nothing in this branch relaxes a hash, a lock or a staging rule |
| U7 | Startup/shutdown cancellation and bounded recovery | **PASS** | `test_streaming.py::test_stop_request_terminates_promptly`, `::test_timeout_kills_the_whole_process_group` (child's grandchild is dead), `test_steam_stream.py::test_a_stop_request_interrupts_instead_of_failing`; `Interrupted` maps to a clean stop, not a crash |
| U8 | Noisy GCam-style log classified without a false crash | **PASS** | `test_logscan.py::test_missing_packages_are_grouped_by_mod_namespace`, `::test_the_summary_says_warnings_are_not_fatal_on_their_own`, `::test_group_table_is_bounded` |
| U9 | Actual fatal/exit evidence | **PASS** | `test_logscan.py::test_a_fatal_marker_is_counted_separately_from_asset_warnings`; `test_crash_recovery.py::test_a_crash_writes_a_bounded_report_and_keeps_it_after_a_reset` (exit code 3 recorded, report retained after a reset) |
| U10 | No-`.env` deployment, all public options visible | **PASS** | `tools/check_compose_settings.py` (every runtime variable present, presence-sensitive ones commented, required password, no `env_file`); `tools/check_compose.sh` adds "renders without any .env file" |
| U11 | Legacy Compose/env compatibility, unchanged volumes | **PASS** | `tools/check_compose.sh` 23/23: canonical file, build overlay, Portainer stack (+ its password failure), three resource profiles, acceptance stack, five examples, custom-port interpolation, RCON-not-published. Project name and all three named volumes are unchanged |
| U12 | Complete CI/security regression | **PASS** (local) | `ruff check src tests tools`, `compileall`, the unit suite, `check_docs.py`, `check_compose.sh`, `check_compose_settings.py`, `check_workflows.py`, `bash -n` + `shellcheck` on `src/entrypoint.sh`. The GitHub run is the authority; see the PR |
| U13 | Native benchmarks / client / soak | **NOT RUN** | No Docker daemon (`colima` stopped) and no Legacy client on this host. Owner command: `docker compose -f docs/development/acceptance/compose.yml up -d` then `tools/bench.py` per [performance-evidence.md](performance-evidence.md) |
| U14 | One-command live reset/resume, no duplicate children | **PASS** | `test_crash_recovery.py::test_a_live_reset_resumes_the_server_once_and_acknowledges`, `::test_a_duplicate_request_does_not_launch_a_second_game`, `::test_resetting_a_healthy_server_is_a_no_op_for_the_game`; `test_cli_brake.py` covers delivery, acknowledgment, offline and no-supervisor paths |
| U15 | Compose-configurable enable/disable/threshold/window | **PASS** | `test_envcfg.py` (defaults, custom, invalid values), `test_crash_recovery.py::test_startup_boots_past_a_persisted_lock_when_the_brake_is_disabled`, `::test_disabling_the_brake_does_not_hide_an_unverified_install` |
| U16 | Crash evidence, stale PID cleanup, replay/race handling, bounded backoff | **PASS** | `test_crash_recovery.py::test_a_stale_pid_is_cleared_and_kept_only_as_history` (`game_pid` → `last_game_pid`), `::test_crash_reports_are_bounded` (10 kept), `::test_a_duplicate_request_does_not_launch_a_second_game`, `::test_history_is_bounded` |

## Behaviour changes an operator will notice

| Before | After | Why |
| --- | --- | --- |
| A braked runtime returned from `serve()`, so the container exited (and an auto-healer restarted it into the same lock). | The runtime stays up in `degraded` with no game process, keeps publishing status and keeps consuming reset requests. `restart: unless-stopped` no longer turns a crash loop into a restart storm. | The process that holds the brake is the only one that can clear it. |
| `conand crash-brake reset` wrote the state file and stopped there: a live supervisor kept its in-memory lock. | `reset` sends one request through the existing file-permission channel, the supervisor acknowledges it, clears memory *and* disk and resumes once; the CLI reports the supervisor's own outcome and exits non-zero when unacknowledged. | The documented recovery has to actually recover. |
| Crash window and threshold were constants in `daemon.py` and `cli.py`. | `CRASH_BRAKE_ENABLED` / `CRASH_BRAKE_MAX_CRASHES` / `CRASH_BRAKE_WINDOW_SECONDS`, validated in `envcfg`, shared by daemon and CLI. Defaults unchanged (5 / 1800 s). | One authoritative policy; opt-out without editing code. |
| `docker-compose.yml` required `env_file: .env` and exposed five settings. | One self-contained file, ~100 settings, no `.env`; required `ADMIN_PASSWORD` interpolation; presence-sensitive settings commented. | The deployment is the file, not the file plus a template. |
| SteamCMD output was captured with `communicate()`: silence until exit. | Output is streamed, parsed for progress, bounded, and the group is killed promptly on stop. | Four silent minutes looked exactly like a hang. |

Compatibility notes are recorded in [compatibility.md](../compatibility.md).

## What was deliberately not done

* **No per-item SteamCMD launches.** Batching is what keeps a 49-item set to one
  invocation. Progress is reported from the batch, and the log says
  `batch running` when Steam cannot attribute the transfer.
* **No hardlinks from the mutable Steam cache into a generation**, and no
  size-only reuse. Content hashes remain the only proof; the new "already local"
  probe is a *hint* used for reporting, never for activation.
* **No automatic mod removal, world rollback or repair** in response to
  missing-asset warnings. Warnings are summarised, fatal events are separated,
  and the isolation workflow is documented instead.
* **No second process, no network endpoint** for the reset path: one request
  file with `0600` inside the volume the runtime already owns.
* **No A2S-only restart.** Nothing restarts on a single failed probe, log silence
  or an error count.

## Measurements on this host

macOS arm64 (27.2.1), Python 3.12.16, `pytest 9.2.0`. Synthetic work only — these
are runtime properties, not game performance.

| Measurement | Value | How |
| --- | --- | --- |
| Unit suite | **697 passed** in 139 s (baseline `3463d4a`: 617) | `python -m pytest` — 80 new tests in `test_streaming.py`, `test_progress.py`, `test_steam_stream.py`, `test_logscan.py`, `test_crash_recovery.py`, `test_cli_brake.py` plus additions to `test_envcfg.py` |
| Streaming pump: first line delivered | < 250 ms after spawn | `test_lines_arrive_before_the_child_exits` |
| Streaming pump: timeout kill latency | 0.60 s for a 0.6 s timeout on a 120 s child | `test_timeout_kills_the_whole_process_group` |
| Streaming pump: capture bound under flood | ≤ 64 KiB retained for 20 000 × 200-byte lines | `test_capture_is_bounded_even_under_a_flood` |
| Compose contract | 23/23 checks | `./tools/check_compose.sh` |
| Kernel page cache / disk | untouched | no new volume, no new file format |

Native startup phase timings (cold/warm, bytes transferred, cache hits) are
**NOT RUN**; the published reference (3m59s cold, 64s warm on `server2`) is in
[performance.md](../performance.md).

## How the work was organised

The brief asked for parallel workstreams A–E with isolated worktrees. This pass
was executed **sequentially by the lead agent**, not by subagents: the changes are
interdependent (the progress reporter is consumed by the Steam client, the mod
manager, the daemon and the CLI; the crash brake's policy is shared by the daemon,
the CLI and `doctor`), and splitting them across worktrees would have produced
conflicting edits in `daemon.py`, `envcfg.py` and `cli.py` that then needed to be
merged by hand. No delegation is claimed and none was fabricated. File ownership
was therefore trivially single-owner per module.

## Reproducing the gates

```bash
cd ~/dev/conanexileslegacy
source .venv/bin/activate
ruff check src tests tools
python -m compileall -q src/cond
python -m pytest                       # full suite; the count is printed last
python3 tools/check_docs.py
python3 tools/check_compose_settings.py
./tools/check_compose.sh               # needs the docker compose CLI (no daemon)
python3 tools/check_workflows.py
bash -n src/entrypoint.sh && shellcheck --severity=warning src/entrypoint.sh
```

Everything above ran on this branch; the exact counts are in the PR description.
A container build, the container integration suite, the S3 drill and native game
acceptance are **NOT RUN** here and are listed as owner actions in the PR.
