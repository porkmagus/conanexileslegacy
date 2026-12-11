# Independent launch: audit and evidence

Scope: the 2026-12-11 assignment to launch this as an independent product on
`porkmagus/conanexileslegacy` (`main`), using the Indifferent Broccoli Enhanced
project as a *usability* benchmark.

Not done, deliberately: no merge to `main`, no tag, no image push, no package
visibility change, no GitHub release, no `latest` promotion. Those are owner
actions and the runbook for them is [../release-runbook.md](../release-runbook.md).

## Benchmark gap analysis

Benchmarked repository: `indifferentbroccoli/conan-exiles-enhanced-server-docker`
(README, root compose, `.env.example`). Its core strength is that the deployment
is the first thing you see and it is one file. Facts only — this is not a claim
that one project is better overall.

| Aspect | Benchmark (Enhanced) | Ours, before | Ours, now |
| --- | --- | --- | --- |
| README opens with | one-line description, then requirements and deployment | architecture and migration history | one-line product statement, then two deployment routes |
| Default deployment | prebuilt image, one compose file, one bind mount | clone + build, four required-ish fields | prebuilt compose + build overlay; Portainer paste with no `.env` |
| Required configuration | documented `.env`, 12 variables, admin password may be empty | `ADMIN_PASSWORD` required by the runtime, but only reachable via `.env` | one required value, supplied in the stack UI; empty/absent is refused |
| RCON | published by default on `25575/tcp` | not published | not published, documented as private |
| Health signal | none documented | A2S healthcheck + state file | same |
| Save on stop | not addressed | SIGINT escalation + save evidence | same |
| Backups | none | WAL-safe archives + verified restore | same |
| Mod handling | comma-separated ids | staged atomic generations | same |
| Update safety | `UPDATE_ON_START` | verified + journaled | same |
| Documentation | single README | 11 files, migration-flavoured | 13 files with a task index |
| Licence | GPL-3.0 | MIT | MIT |

Deliberately not copied: publishing RCON, exposing every knob in the minimal
example, and using a bind mount as the only persistence option.

Where the benchmark is simpler: one file, one `.env`, no release ceremony. Ours
carries more surface (docs, backups, release digests) as a deliberate trade for
operators who keep a world.

## Identity

- Repository URLs, clone commands, issue paths and the OCI source/url labels now
  point at `porkmagus/conanexileslegacy`; the default branch is `main` everywhere.
- `UPSTREAM.md` and the historical acceptance transcript keep the old names and
  are explicitly labelled historical.
- Image metadata: title, description, licence, vendor `Porkmagus`, documentation
  URL, and `VERSION`/`REVISION`/`CREATED` build args feeding the OCI version,
  revision and created labels.
- Local git was corrected: `origin` → the new URL, `upstream` removed, `main`
  tracking `origin/main`, stale local branches deleted.

## Deployment surface

| File | Role |
| --- | --- |
| `docker-compose.yml` | canonical prebuilt stack (`latest`, `.env`) |
| `docker-compose.build.yml` | build overlay used until GHCR is published |
| `deploy/portainer/stack.yml` | paste-only stack, no `env_file`, fails without `ADMIN_PASSWORD` |
| `deploy/portainer/stack.build.yml` | same stack built from the repository (Portainer Repository mode) |
| `examples/bind-mount`, `examples/modded`, `examples/multi-instance` | advanced layouts, prebuilt image + documented overlay |
| `examples/unsupported/` | historical upstream stacks, unchanged |

The README's Portainer block is checked byte-for-byte against
`deploy/portainer/stack.yml` by `tools/check_docs.py`, so the two cannot drift.

Volume naming decision: the canonical compose pins `name: conanexileslegacy` and
uses `legacy_*` volumes; the old Portainer example's `conan_*` volumes are covered
by an explicit migration recipe in [../migration.md](../migration.md).

## Release engineering

| Before | Now |
| --- | --- |
| `publish.yml` built on tag push and, on a manual `publish_latest` run, rebuilt the version before promoting it — `latest` could point at bytes nobody tested | `release-candidate.yml` builds once and records the digest; `promote.yml` retags that digest and never builds |
| Workflow inputs interpolated into shell source | inputs passed through `env:`; `tools/check_workflows.py` fails the build if that regresses |
| No immutability check | candidate refuses to overwrite an existing version tag, and refuses to proceed if it cannot tell (auth/network error is not "not found") |
| Tag promotion had no conflict handling | promotion verifies the source digest, refuses a target that holds a different digest, and treats a same-digest retry as a no-op |
| `latest` could be moved by a repo-write token at any time | both workflows use `environment: release` and the shared `image-publish` concurrency group |

Local proof of the promotion mechanics (throwaway `registry:2`, no GHCR, nothing
published): [`tools/release-dry-run.sh`](../../tools/release-dry-run.sh) — 8/8
checks, including digest preservation, idempotent retry, missing-tag detection,
conflict detection and `latest` following the digest.

Version labels stay truthful: a promoted `1.0.0` carries the OCI label
`1.0.0-rc.1` because that is what was built. The tag records the release
decision; the release notes record the mapping.

## Verification evidence (this branch)

| Check | Command | Result |
| --- | --- | --- |
| Unit tests | `pytest` | **140 passed** |
| Lint | `ruff check src tests tools` | clean |
| Shell | `bash -n` + `shellcheck --severity=warning`, every `*.sh` | clean |
| Compose matrix | `tools/check_compose.sh` | **10 passed** (incl. "refuses to render without a password", custom ports, RCON unpublished) |
| Docs | `tools/check_docs.py` | passed (links, identity, README/Portainer equality, `.env.example` drift) |
| Workflows | `tools/check_workflows.py` | passed (3 workflow files) |
| Release logic | `tools/release-dry-run.sh` | **8 passed** against a local registry |
| Container image + integration | see the PR's CI run | reported in the PR, not claimed here |

## Outstanding before a public release

1. **G2 completion** — character creation and a reconnect after restart, on the
   published artifact. Needs a Legacy client and ~15 minutes.
2. **G5 modded join** — a client with Pippi installed joining the acceptance
   stack. Download/order/activation is already proven.
3. **G4 listing** — needs forwarded UDP ports at the WAN edge. Owner decision:
   test it, or release with the limitation documented.
4. **Package visibility** — the first GHCR push is private; making it public is a
   manual step, followed by an anonymous pull from a clean Docker config.
5. **Issues** — currently disabled on the repository. The support templates exist
   but the README deliberately links to the repository rather than a dead
   `/issues` URL until it is enabled.
6. **`release` environment** — must exist with a required reviewer, or the
   publish/promote workflows will run without the intended gate.

## What was not touched

Production server, its data, its systemd units and its ports; existing Docker
volumes; GHCR packages (none exist); repository settings; tags; `latest`.
