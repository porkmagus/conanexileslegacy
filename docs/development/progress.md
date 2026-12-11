# Development progress — 1.0.0 production readiness

Branch: `feat/production-readiness`, branched from `master` at baseline
**`e22f7caa4df3945b7dda8f89b224ebc417571bf7`** (2026-12-11).

Status: **implementation complete, CI green, acceptance run executed against a
real Legacy server.** Nothing is merged, tagged or published. G1, G3, G6, G7, G8
and G9 passed on server3; G5's download/activation half passed. G2 (a Legacy
client joining) and G4 (browser listing) need the owner's client and are the
only gates still open. Details: `docs/development/acceptance-server3.md`.

## Milestone A — test harness and runtime stability

- [x] Audited entrypoint, controller, supervisor program definitions, SteamCMD
      handling, configuration, storage and RCON.
- [x] Replaced supervisor + Redis with one lifecycle owner (`src/cond/daemon.py`).
      Reason: supervisor cannot enforce "never update while running", "one
      SteamCMD at a time" or "verify the build before launch"; Redis existed only
      for the unsupported master/slave mode.
- [x] Deterministic fixtures: mock SteamCMD (`tests/integration/mock/steamcmd.sh`,
      plus a Python fake in `tests/unit/test_steam.py`), fake game binary that can
      save, ignore signals or crash, protocol-faithful RCON server, real UDP A2S
      responder, real SQLite databases in WAL mode.
- [x] Legacy branch metadata parsed as KeyValues (`cond/kv.py`); missing branch,
      empty branch block or non-numeric build id all fail closed. No public
      branch fallback anywhere (`grep -r "public" src/cond` → only log/doc text).
- [x] Fresh install and restart with an existing verified build; Steam-offline
      behaviour keeps a verified install and fails closed without one.
- [x] Bounded timeouts (`STEAM_TIMEOUT`, `UPDATE_TIMEOUT`) and retries
      (`STEAM_RETRIES`) with process-group kill on timeout.
- [x] SteamCMD serialised by `flock` (`steam.lock`); updates refuse to run while
      the game process is alive.
- [x] Update journal + recovery: `prepared` → `installing` → `verifying`; an
      interrupted `prepared` update lets the previous build start, an interrupted
      `installing` update must verify or the runtime refuses to launch.
- [x] Disk-space check before install/update, logged with actual numbers.
- [x] Graceful shutdown: SIGINT to the game's process group (Ctrl+C path) →
      bounded wait → SIGTERM → SIGKILL; save evidence checked against the world
      database and reported honestly when it cannot be confirmed.
- [x] No invented RCON commands: only `broadcast` is sent, and only when the
      plugin is enabled. Shutdown is signal-based.
- [x] States: bootstrapping, installing, preparing-mods, starting, ready,
      degraded, updating, stopping, stopped, failed.
- [x] Health check distinguishes readiness (A2S answer) from liveness; planned
      maintenance counts as healthy, `starting` does not.
- [x] Redis, master/slave controller, supervisor, x11vnc and their packages
      removed; UTF-8 locale and `TZ` applied; timestamped logs with secret
      redaction.
- [x] Non-root game/Steam execution with PUID/PGID, one-time scoped ownership
      adoption (no `chmod -R`), capability drop, and a readable failure when the
      volume is not writable.

## Milestone B — configuration, backups, Workshop

- [x] Environment contract with validation, presence semantics (unset vs empty),
      explicit precedence, and no shell evaluation.
- [x] INI mapping documented with file/section/key and source for each variable
      (`docs/configuration.md`); unverified gameplay keys deliberately omitted.
- [x] `CONANEXILES_<File>_<Section>_<Key>` retained; conflicts with
      `ADMIN_PASSWORD`/`RCON_PASSWORD` are rejected, not silently won.
- [x] Atomic, idempotent INI edits preserving comments and unrelated keys.
- [x] Workshop: numeric ids, trimming, duplicate rejection, order preserved,
      nested/multi-pak discovery, staging → immutable generation → atomic
      `modlist.txt` swap, previous generation retained, managed-empty vs preserve.
- [x] Backup: SQLite backup-API snapshots (WAL-safe), manifests with per-file
      SHA-256, `.sha256` sidecar, retention, disk checks, 0600 permissions,
      serialised by a lock, skipping a first-install backup with no world.
- [x] Restore: checksum + manifest validation, path-traversal rejection,
      stopped-server requirement, mandatory pre-restore archive, stale
      `-wal`/`-shm` removal, post-restore `PRAGMA quick_check`.

## Milestone C — distribution, CI, documentation

- [x] CI: ruff, per-script `bash -n`, ShellCheck, Compose validation for every
      example, unit tests, native amd64 image build, container integration suite,
      advisory Trivy scan, entrypoint/compose smoke test.
- [x] Publish workflow: versioned tag only, `release` environment gate,
      digest-based promotion for `latest`, provenance + SBOM, no
      `pull_request_target`, no secrets for PR code.
- [x] OCI labels (source, licence, revision, version, base name); `SECURITY.md`.
- [x] Compose: local build, Portainer stack (image **not** published), bind
      mounts, modded, two independent servers; upstream multi-instance and Podman
      files moved to `examples/unsupported/`.
- [x] Docs: README, configuration, mods, backups/restore, migration, security,
      troubleshooting, architecture, release checklist, contributing, changelog.
      `LICENSE` and `UPSTREAM.md` retained.

## Test evidence (actual runs, this branch)

| Check | Command | Result |
| --- | --- | --- |
| Unit suite | `.venv/bin/python -m pytest -q` | **139 passed** |
| Lint | `ruff check src tests` | clean |
| ShellCheck | `shellcheck --severity=warning` on every `*.sh` | clean |
| Image build (amd64) | `docker buildx build --platform linux/amd64 --load` | **ok**, 620 MB |
| Container integration | `docker run … /tests/integration/run.sh` | **26 passed, 0 failed** |
| Compose, no password | `docker compose run --rm conan config` | exit **78**, `ADMIN_PASSWORD is required` |
| Compose, with password | `docker compose run --rm conan config` twice | exit 0, second run idempotent |
| Compose validation | `docker compose config --quiet` on root + 4 examples | ok |
| GitHub Actions CI | run `48734345958` on `feat/production-readiness` | **4/4 jobs green** (static, unit, amd64 image + integration + Trivy, entrypoint/compose smoke) |
| Live acceptance | server3, project `conan-legacy`, build `24269196` | G1, G3, G6, G7, G8, G9 pass; G5 mechanics pass; G2/G4 pending owner |

Integration suite covers: image inventory (no supervisor/Redis/VNC, Wine, Xvfb,
UTF-8), per-script syntax, config write + idempotency, secret-free debug log,
backup create/verify/restore round trip, full mock install → launch → SIGTERM →
clean save, interrupted-update fail-closed, and entrypoint ownership adoption
that preserves file modes.

## Decisions and trade-offs

- **Python runtime instead of shell + supervisor.** The lifecycle rules are
  stateful and interlock (update vs mods vs backup vs shutdown); shell made them
  untestable. Stdlib only, so no new dependency surface.
- **SIGINT as the graceful path.** Conan is a console app: Ctrl+C is the
  documented/normal stop. The runtime escalates and reports whether a save was
  observed, rather than claiming one.
- **Minimal first-install INI.** The upstream image wrote a 60-key template that
  pinned stale gameplay values; the game fills its own defaults.
- **No RCON `shutdown`.** It appears in community tooling for the Enhanced
  server, but could not be verified for Legacy, so it is not used.
- **Crash loop keeps the container alive** in `degraded` instead of exiting and
  letting the restart policy thrash.
- **Empty named volumes are re-populated by Docker on every start**, so an empty
  `/backups` reports the image UID until it contains files; the entrypoint
  re-applies ownership and the marker takes over once data exists. Documented.

## Knowingly not done

- Supervisor/Podman/Redis multi-instance: removed or archived as unsupported.
- `game_backup_*.db` autosaves are excluded from archives by design.
- Mod compatibility cannot be proven by SteamCMD; only presence/integrity is.
- ARM, Windows and Enhanced clients: out of scope.

## Independent launch (2026-12-11)

The project left its upstream fork and became `porkmagus/conanexileslegacy` on
`main`. Beyond the rename, this phase was about deployment ergonomics and release
correctness: a prebuilt-first compose file with a build overlay, a paste-only
Portainer stack, a rewritten README, digest-based release promotion, and three
new CI checks (deployment, documentation, workflows) plus a local-registry dry run
of the promotion logic. Evidence and the benchmark gap analysis:
`docs/development/launch-readiness.md`.

## Acceptance run (server3, 2026-12-11)

Executed on a native AMD64 host against the real Steam depot. Full transcript and
evidence: `docs/development/acceptance-server3.md`.

| Gate | Result |
| --- | --- |
| G1 fresh anonymous Legacy download | pass — build `24269196`, `BetaKey=conan-exiles-legacy`, 4.53 GB depot, 44 s |
| G2 Legacy client connect | pass — owner connected to `192.168.4.12:7800`, log shows login → character creation, A2S 1/20 |
| G3 live configuration mapping | pass — A2S name, query port, game port, `MaxPlayers` (after fix) |
| G4 server-browser listing | not testable on server3 (WAN ports not forwarded); container port surface verified instead |
| G5 real Workshop stack | mechanics pass — Pippi `880454836`, generation `35792eef620d`, server ready with the mod loaded; client join pending |
| G6 update + restart | pass — `update --check` current; recreate reused the verified install, ready in 63 s |
| G7 crash / crash loop | pass — SIGKILL → `code=-9` → 15 s backoff → ready (`crashes=1`) |
| G8 save survives restart | pass — `world saved on shutdown`, 11 actors reloaded |
| G9 migration + restore | pass — pre-restore copy, restore applied, 12 actors reloaded |

Three real defects were found and fixed by this run; they are recorded in
`CHANGELOG.md` and each has a regression test.

## Remaining release gates

G2 is recorded (connection reached character creation). G4 remains open by
environment: a public listing needs forwarded UDP ports, which server3 does not
have. Until G4 is either tested with forwarded ports or explicitly waived: no
tag, no `latest`, no merge to `master`.
