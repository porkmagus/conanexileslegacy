# Release checklist

Two kinds of gates: the automated ones that run on every commit, and the native
gates that need a disposable AMD64 host with a real Steam download and a Legacy
client. **The image is not production-ready until both pass.**

## Automated gates (CI)

| Gate | Where | Status |
| --- | --- | --- |
| Ruff, Python compiles | `.github/workflows/ci.yml` → static | green in CI |
| `bash -n` on every script, ShellCheck | static | green in CI |
| Compose validation (root + all examples) | static | green in CI |
| No secrets/build output committed | static | green in CI |
| Unit tests | `unit` | green in CI (135 tests, Python 3.12) |
| Image builds for `linux/amd64` | `image` | green in CI on a native amd64 runner |
| Container integration suite | `image` | green in CI (26 checks) |
| Vulnerability scan (advisory) | `image` | green in CI |
| Entrypoint/compose smoke | `compose-smoke` | green in CI |

`latest` is never published by CI. Publishing is a separate workflow with a
protected environment, described below.

## Native acceptance gates

First executed 2026-12-11 on server3 (native AMD64) as a separate stack on ports
7800/7801/27016, with the production server untouched. Evidence:
`docs/development/acceptance-server3.md`.

| ID | Gate | Pass criteria |
| --- | --- | --- |
| G1 ✅ | Fresh anonymous Steam download of the Legacy branch | `conand status` reaches `ready`; `steamapps/appmanifest_443030.acf` build id equals the branch's build id; log shows `steam update verified` |
| G2 ✅ | Legacy client, direct connect | A Legacy (UE4) client joins via `IP:7777`, plays, reconnects |
| G3 ✅ | Configuration mapping, live | Each convenience variable set in `.env` appears in the INI and has the intended in-game effect (name, password, max players, PvP, drop on death, multipliers, region) |
| G4 ◐ | Server-browser visibility | Server appears in the Legacy browser after a few minutes; pinger port open. Separate from G2 on purpose: direct connect can work while listing does not |
| G5 ◐ | Known-good Workshop stack | A real Legacy-compatible mod set downloads, activates in order, and the client can join with those mods |
| G6 ✅ | Update and restart behaviour | Force a build change (or re-run `conand install`): server stops, backs up, updates, verifies, restarts, client rejoins |
| G7 ✅ | Crash and crash-loop behaviour | `docker kill`/kill the game process: restart with backoff; repeat five times: automation stops, state `degraded`, container alive. Verified on server3 with the host's auto-healer paused — see the acceptance notes |
| G8 ✅ | Graceful save verified after restart | `docker stop`, start, load the world: progress made just before the stop is present. Log says `world saved on shutdown` |
| G9 ✅ | Volume migration and restore | A copy of a real (or realistic) volume starts; a backup taken during play restores on a stopped server; the restored world loads |

Legend: ✅ verified on server3 · ◐ partly verified or not testable on that host ·
⏳ needs the owner's Legacy client.

**Merge status (2026-12-11):** the owner merged PR #2 into `master` at
`79a8123` with G1–G3 and G5–G9 verified and G2 recorded as a successful
connection. **G4 was waived for the merge**, not passed: a public browser entry
needs forwarded UDP ports, which the acceptance host did not have. Tagging and
publishing an image are still gated on G4 being either tested with forwarded
ports or explicitly waived in the release notes.

G2 is recorded as a successful connection (client reached character creation);
completing character creation and reconnecting after a restart is still worth
doing once. G4 cannot be tested on server3 because its WAN ports are not
forwarded: the container publishes 7800/7801/27016 and binds all three, which
is the part the image controls. A public listing needs a forwarded port, either
on server3 or by running the stack on a host that already has them.

Record each remaining gate with the date, host and evidence. Until G2 and G4 are
recorded, the CHANGELOG entry stays `Unreleased` and the README keeps its
release-candidate banner.

## Version bump

1. Update `__version__` in `src/cond/__init__.py`.
2. Update `CHANGELOG.md`: move `Unreleased` items under the new version, date it.
3. Update the image tag in `examples/portainer/stack.yml` and the
   `docker run` examples in the docs.
4. `git commit -m "release: vX.Y.Z"`.
5. `git tag -a vX.Y.Z -m "vX.Y.Z"`.

## Publishing to GHCR

One build, then promotion by digest. Never retag a version that was tested as a
different digest.

**Option A — tag push (recommended).**
```bash
git push origin vX.Y.Z
```
The `Publish image` workflow builds `linux/amd64` with provenance and SBOM, pushes
`ghcr.io/porkmagus/conanexileslegacy:X.Y.Z`, and prints the digest in the job
summary. It does **not** move `latest`.

**Option B — manual run.**
Actions → *Publish image* → *Run workflow*: enter `X.Y.Z`, type `publish`.
Tick `publish_latest` only after G1–G9 have passed.

Both paths run in the `release` environment. Configure it once in
*Settings → Environments → release* with yourself as a required reviewer; that
approval is the maintainer gate.

### Making the package public

GitHub does not let a workflow change package visibility. After the first push:

1. Repository → *Packages* → `conanexileslegacy`.
2. *Package settings* → *Danger Zone* → *Change visibility* → **Public**.
3. Under *Manage access*, confirm the package is linked to
   `porkmagus/docker-conanexileslegacy` (the OCI source label does the linking;
   the settings page shows it).
4. Pull anonymously on a clean machine:
   ```bash
   docker pull ghcr.io/porkmagus/conanexileslegacy:X.Y.Z
   ```

Until step 4 succeeds, `examples/portainer/stack.yml` must stay labelled
"not published".

## Release notes template

```markdown
## vX.Y.Z — YYYY-MM-DD

Image: `ghcr.io/porkmagus/conanexileslegacy:X.Y.Z`
Digest: `sha256:…`

### Verified
- CI: static, unit (N tests), image build (amd64), integration suite
- Native: G1 … G9 (host, build id, date)

### Changes
…

### Migration
See docs/migration.md. No volume changes in this release.

### Known limitations
…
```

## Rollback

- Keep the previous image tag. `docker compose` with the old tag against the same
  volumes is a supported rollback: this runtime only writes specific INI keys and
  never migrates the world database.
- The world itself can be rolled back with a `pre-update` archive
  (`conand restore`), independently of the image.
- If a release is bad, delete the tag from the workflow run's summary page
  (*Packages* → version → *Delete*), publish a patch version, and never move
  `latest` backwards silently.
