# Release checklist

A release needs two things: green automation, and a native acceptance run that
proves the game actually works. This page records what is verified, what is not,
and who has to decide the difference.

## Automated gates

| Check | Where | Status |
| --- | --- | --- |
| Ruff, `compileall` | `ci.yml` → static | green |
| `bash -n` per script, ShellCheck | static | green |
| Compose validation (all stacks, custom ports, no RCON published) | static | green |
| Documentation links, identity strings, Portainer/README equality | static | green |
| `.env.example` drift against the runtime | static | green |
| Workflow structure (no `pull_request_target`, no input interpolation into shell) | static | green |
| Unit tests (248, Python 3.12) | `unit` | green |
| Release-promotion dry run against a local registry | `release-logic` | green |
| Image build (`linux/amd64`) | `image` | green on a native amd64 runner |
| Container integration suite (32 checks) | `image` | green |
| Advisory vulnerability scan | `image` | green (advisory) |
| Entrypoint / Compose smoke | `compose-smoke` | green |

CI never pushes an image. Publishing is the `Release candidate` workflow; moving a
tag is the `Promote release` workflow. Both sit behind the `release` environment.

## Native acceptance gates

Executed 2026-12-11 on server3 (native AMD64, i5-12400, 14 GiB) as a separate
stack on ports 7800/7801/27016, with the production server untouched. Full
transcript: [acceptance-server3.md](development/acceptance-server3.md).

| ID | Gate | Status | Evidence |
| --- | --- | --- | --- |
| G1 | Fresh anonymous Steam download of the Legacy branch | ✅ | build `24269196`, `BetaKey` recorded, 4.53 GB depot, `steam update verified` |
| G2 | Legacy client direct connect, play, reconnect | ◐ | client connected and reached character creation, A2S 1/20. **Character creation and a reconnect after restart were not completed** |
| G3 | Live configuration mapping | ✅ | A2S echoed the configured name; query port bound; `MaxPlayers` correct after the launch-switch fix |
| G4 | Public server-browser listing | ⏳ | Not testable on server3: WAN ports not forwarded. The container publishes 7800/7801/27016 and binds all three. **Waived for merge only; not a release waiver** |
| G5 | Real Workshop stack | ◐ | Pippi `880454836` downloaded, hashed into a generation, listed in `modlist.txt`, server reached `ready` with the mod loaded. **A modded client join was not performed** |
| G6 | Update and restart | ✅ | `update --check` current; a container recreate reused the verified install and reached `ready` in 63 s |
| G7 | Crash and crash-loop | ✅ | five SIGKILLs, backoff 15→30→60→120 s, then `crash loop detected; automatic restarts stopped`, container stayed up |
| G8 | Save survives restart | ✅ | `world saved on shutdown`, world reloaded (11 then 12 actors) |
| G9 | Restore on a stopped server | ✅ | pre-restore copy written, archive applied, world reloaded |

Legend: ✅ verified · ◐ partly verified, with the gap named · ⏳ blocked by
environment, not by code.

### What the gaps mean

- **G2** needs one more human session: create a character, move, restart the
  container, confirm the character is still there. Fifteen minutes on a
  disposable host.
- **G5** needs a client with the same mod installed to join. The download,
  ordering and activation half is proven.
- **G4** needs forwarded UDP ports at the WAN edge. Nothing in the image can
  supply that. It is a deployment decision, not a defect.

### Owner decision points

1. **Release without G4?** If the product is documented as "direct connect; server
   listing depends on your network", that is a defensible release. Record the
   decision in the release notes — do not silently promote the gate to passed.
2. **Release before G2's reconnect is tested?** Not recommended: "the world
   survives a restart" is the single most important promise this project makes.
3. **Pin the Portainer stack to a version or leave `latest`?** The shipped file
   uses `latest`; a pinned tag is safer for a fleet and requires a manual bump
   per release.

## v1.1 gates

The v1.1 runtime adds collection resolution, maintenance planning and optional
notifications. These gates are separate from the v1.0 native run; none of them
inherits a v1.0 waiver.

| ID | Gate | Status | Evidence |
| --- | --- | --- | --- |
| V1 | Public collection resolves with reference order | ✅ | live `3051482503`: 23 children, 21 usable, 2 unavailable, `sortorder` preserved, cached resolution, `MOD_IDS` equivalent printed; re-run from inside the built image on server2 |
| V2 | Collection-backed server with real Known Legacy mods, client joins | ❌ not run | needs a disposable AMD64 host + Legacy client and a full Steam download |
| V3 | Scheduled restart with players online | ◐ | covered by unit tests with a fake clock; not yet run on a live server |
| V4 | Deferred and forced policy on a live server | ◐ | unit-tested decision matrix; not yet run live |
| V5 | Discord manual opt-in | ❌ not run | no real webhook is committed or used in CI; `notify test` is a dry run by default |
| V6 | v1.0 → v1.1 migration on a disposable copy | ◐ | old config parses identically (unit); a real volume copy is still to be run |
| V7 | README/Portainer paste test | ✅ | Compose validation + docs checker; no `.env` required for the pasted stack |
| V8 | Image smoke on a native AMD64 host | ✅ | built on server2; 32/32 integration checks, live collection resolution from inside the image; see the v1.1 evidence log |

None of the partial gates may be carried into release notes as a pass. The owner
promoted `1.1.0` on 2026-12-11 with V2 and V5 still open; they remain **not run**,
not passed. Candidate run: 48858983218. Promotion run: 48862013906.

## Release process

Step-by-step owner instructions, including the anonymous-pull test and the GHCR
visibility change, live in [release-runbook.md](release-runbook.md). The short
version:

1. `Release candidate` workflow → publishes `X.Y.Z-rc.N`, prints a digest.
2. Make the package public, pull it anonymously on a clean AMD64 host, run the
   minimal compose against the digest.
3. Finish the open gates on that artifact.
4. `Promote release` workflow → retags **the same digest** as `X.Y.Z` (and
   `latest` only when asked). Nothing is rebuilt.
5. Create the GitHub release with the notes template, recording the digest and the
   version label it was built as.

## Rollback

- Keep the previous digest. Running the old tag against the same volumes is
  supported: the runtime writes only specific INI keys and never migrates the
  world database.
- Restore a `pre-update` archive to roll the *world* back independently of the
  image.
- If a bad image is published, delete that version from the package (GitHub →
  Packages → version → Delete), publish a patch, and move `latest` forward only.
  `latest` never moves backwards silently.
- Workflow-enforced tag immutability is not registry-enforced immutability: a
  human with package write access can still overwrite a tag. Treat the workflow
  as the rule, and the package audit log as the proof.

## v1.2.0 gates

The release adds optional remote backup, encryption, restore, metrics and
operator commands. These gates are in addition to the v1.1 list; none is
silently promoted.

| # | Gate | Evidence |
| --- | --- | --- |
| V12-1 | Unit suite, ruff, compileall on the candidate commit | CI unit job + local log |
| V12-2 | Real local S3-compatible drill (upload, deep verify, idempotent retry, collision, prune, clean-volume refusal) | CI `remote-s3` job |
| V12-3 | Image builds on linux/amd64, `age` and the pinned Python deps are importable | CI image job |
| V12-4 | Default stack starts with only `ADMIN_PASSWORD`; no new port or service | compose smoke job |
| V12-5 | Fresh install + join on a native AMD64 host | owner transcript |
| V12-6 | Existing v1.1 world migrated in place | owner transcript |
| V12-7 | Modded join after migration | owner transcript |
| V12-8 | Remote backup uploaded, listed and deeply verified against the owner's bucket | owner transcript (provider named) |
| V12-9 | Restore into a disposable volume, client connects, world is correct | owner transcript |
| V12-10 | Encrypted upload + restore; wrong identity refused | owner transcript |
| V12-11 | Metrics scrape answers; `doctor --online` passes | owner transcript |
| V12-12 | Diagnostics export contains no sentinel secret | owner transcript |
| V12-13 | Shutdown within `stop_grace_period` with the uploader draining | log timestamps |
| V12-14 | Anonymous pull of the candidate digest | command output |

Record pass/partial/not run with the reason. A provider that was not actually
tested must be named as "not tested" in the notes; the code supports the S3 API,
not every provider's quirks.
