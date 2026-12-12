# Release runbook

The exact sequence for the maintainer. Nothing here is automated end to end on
purpose: every irreversible step (public package, stable tag, `latest`) is a
human action with a check before it.

## 0. Once, before the first release

| Task | Where | Why |
| --- | --- | --- |
| **Enable Issues** | Settings → Features → Issues | The support templates and README support links assume the tracker exists. It is currently **disabled**, which is why the README points at the repository rather than `/issues`. |
| Create the `release` environment | Settings → Environments → `release` → required reviewers: yourself | The publish and promote workflows run only after that approval. |
| Decide on Discussions | Settings → Features | Optional. Code of conduct/support questions can live there instead of issues. |
| Protect `main` | Settings → Branches | Recommended: require the CI checks, no force pushes. |
| Confirm GHCR namespace | Packages | The first publish creates the package as **private**; making it public is a separate manual step. |
| Repository About | Settings → General | Paste the description and topics below. |
| Social preview | Settings → General → Social preview | Upload a 1280×640 image if one exists; GitHub builds a text card otherwise. No asset is shipped with the repository. |

Suggested description:

> Legacy (UE4) Conan Exiles dedicated server for Docker — verified installs, atomic Workshop mods, WAL-safe backups, one container.

Suggested topics:

> `docker` `docker-compose` `conan-exiles` `conan-exiles-legacy` `dedicated-server` `self-hosted` `steamcmd` `wine` `portainer` `game-server`

## 1. Prepare the version

1. `src/cond/__init__.py` → `__version__ = "X.Y.Z"` (or keep it if the candidate
   is a pure rebuild).
2. `CHANGELOG.md` → move `Unreleased` items under the version, date them.
3. Commit through a PR into `main` and let CI go green.

Do not tag yet. The tag is a release artifact, not a bookmark.

## 2. Build the candidate

Actions → **Release candidate** → *Run workflow*:

| Input | Value |
| --- | --- |
| version | `X.Y.Z-rc.1` |
| confirm | `build` |

The job:

1. validates the version,
2. refuses to continue if that tag already exists (and refuses if it cannot tell),
3. builds `linux/amd64` with provenance and an SBOM,
4. pushes `ghcr.io/porkmagus/conanexileslegacy:X.Y.Z-rc.1`,
5. prints and uploads `candidate.json` with the digest,
6. prints an advisory Trivy scan of the published image.

**Record the digest.** Everything downstream is keyed to it.

Pushing a tag like `vX.Y.Z-rc.1` triggers the same workflow, with the version
taken from the tag.

## 3. Make it pullable

The first push creates a private GHCR package.

1. Repository → **Packages** → `conanexileslegacy`.
2. Package settings → Danger Zone → **Change visibility → Public**.
3. Confirm the package is linked to `porkmagus/conanexileslegacy`.

Then prove it from a machine that has never logged in:

```bash
DOCKER_CONFIG="$(mktemp -d)" docker pull ghcr.io/porkmagus/conanexileslegacy:X.Y.Z-rc.1
```

An authenticated `docker pull` proves nothing about public access. This one must
work with an empty config directory on a native AMD64 host.

## 4. Accept the artifact

Deploy **the digest**, not the tag, so nothing can move underneath you:

```bash
docker run --rm --platform linux/amd64 \
  ghcr.io/porkmagus/conanexileslegacy@sha256:<digest> --version
```

Then, on a disposable host with a Legacy client:

- [ ] Fresh install from the published image (G1)
- [ ] `conand status` reaches `ready`
- [ ] Legacy client joins, **creates a character**, plays, disconnects
- [ ] `docker stop` → `docker start` → the character is still there (G2 + G8)
- [ ] A modded stack downloads and a client with the mod joins (G5)
- [ ] List the server in the browser if the ports are forwarded (G4), or record
      the decision to release without it
- [ ] `conand backup`, `conand restore --yes` on a stopped server (G9)
- [ ] Kill the game process twice; it comes back (G7)

Write the evidence into the release notes. If a gate is skipped, say so there.

## 5. Promote

Actions → **Promote release** → *Run workflow*:

| Input | Value |
| --- | --- |
| source_version | `X.Y.Z-rc.1` |
| expected_digest | the digest from step 2 |
| target_version | `X.Y.Z` |
| publish_latest | `true` only if this is the release you want new users to get |
| confirm | `promote` |

The job verifies that `source_version` still resolves to `expected_digest`, then
copies that manifest to the target tag with `skopeo` and re-checks the result.
The copy is byte-identical, so the stable tag carries the same digest you pasted;
`imagetools create` is deliberately not used because it wraps a single-manifest
image in a new index and changes the digest. Nothing is built. If the target tag
already exists with a different digest, the job refuses.

Result:

- `X.Y.Z` → `sha256:…` (the tested digest)
- `latest` → same digest, only if requested
- the image's OCI `version` label still says `X.Y.Z-rc.1`, because that is what
  was built. That is intentional: the **tag** records the release decision, the
  **label** records the build. Note the mapping in the release.

## 6. Publish the release

Use [release-notes-template.md](release-notes-template.md). Include:

- image reference **by digest** as well as tag,
- the version label it was built as,
- which native gates passed, and which were waived with the reason,
- upgrade notes (usually: pull the new image, `docker compose up -d`).

## 7. After publication

- Update the README release status block, the version badge and the "v1.1"
  markers; the follow-up checklist is in
  [development/v1.1-release-handoff.md](development/v1.1-release-handoff.md).
- Keep `latest` a valid, moving tag with the **Retag latest** workflow when you
  want new users to get the current tested digest without a version number. It
  copies the digest; it never builds or moves a stable version tag.
- Re-run the anonymous pull test one final time against `X.Y.Z` and `latest`.
- Keep the candidate digest in the release notes so a future reader can prove
  that `latest` and `X.Y.Z` are the same bytes.

## If something is wrong

- **Before promotion:** delete the candidate tag in the package, fix, publish a
  new `-rc.N`.
- **After promotion:** never move `X.Y.Z` or `latest` backwards. Publish `X.Y.Z+1`,
  promote it, and state clearly in the release notes that the previous tag is
  withdrawn. Deleting a published version is possible in the package settings and
  is the nuclear option.

## v1.2 specifics

1. The candidate is `1.2.0-rc.1`; the runtime reports `1.2.0` and the README
   still says v1.1 is published. Promote only after the v1.2 gates in the
   [release checklist](release-checklist.md#v120-gates) and
   [handoff](development/v1.2-release-handoff.md) are recorded.
2. The image now installs `age` and hash-locked Python dependencies. The image
   job asserts both before any acceptance run.
3. Run the offsite drill twice: once against the local pinned service (CI) and
   once against the owner's real bucket/prefix. The first proves the code path;
   the second proves the provider.
4. Encrypted backups are only restorable with the matching `age` identity. Keep
   a v1.2 image and the identity for as long as those backups matter.
5. Rollback to v1.1 is safe for the world and the local archives, but v1.1
   cannot read encrypted remote backups.
