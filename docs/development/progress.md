# Development progress — 1.0.0 production readiness

Branch: `feat/production-readiness`, branched from `master` at baseline
**`e22f7caa4df3945b7dda8f89b224ebc417571bf7`** (2026-12-11).

Status: **implementation complete, CI green, native acceptance gates pending.**
Nothing is merged, tagged or published. The image builds and the container test
suite passes on a native amd64 runner; the game itself has not been run from
this branch.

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
| Unit suite | `.venv/bin/python -m pytest -q` | **135 passed** |
| Lint | `ruff check src tests` | clean |
| ShellCheck | `shellcheck --severity=warning` on every `*.sh` | clean |
| Image build (amd64) | `docker buildx build --platform linux/amd64 --load` | **ok**, 620 MB |
| Container integration | `docker run … /tests/integration/run.sh` | **26 passed, 0 failed** |
| Compose, no password | `docker compose run --rm conan config` | exit **78**, `ADMIN_PASSWORD is required` |
| Compose, with password | `docker compose run --rm conan config` twice | exit 0, second run idempotent |
| Compose validation | `docker compose config --quiet` on root + 4 examples | ok |
| GitHub Actions CI | run `48734345958` on `feat/production-readiness` | **4/4 jobs green** (static, unit, amd64 image + integration + Trivy, entrypoint/compose smoke) |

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

## Remaining release gates (blockers for "production ready")

G1 fresh anonymous Legacy download · G2 Legacy client direct connect · G3 live
configuration mapping · G4 server-browser listing · G5 real Workshop stack ·
G6 update + restart · G7 crash/crash-loop · G8 save survives restart ·
G9 volume migration + backup restore.

All require a disposable AMD64 host and a Legacy client; none has been run. See
`docs/release-checklist.md` for pass criteria. Until they pass: no tag, no
`latest`, no merge to `master`.
