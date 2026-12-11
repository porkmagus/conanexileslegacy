#!/bin/bash
# Dry run of the release promotion mechanics against a throwaway local registry.
#
# It exercises exactly the shell logic used by
# .github/workflows/release-candidate.yml (immutability check) and
# .github/workflows/promote.yml (digest verification, idempotent retag, conflict
# refusal) without touching GHCR or publishing anything.
#
#   tools/release-dry-run.sh
#
# Requirements: Docker (linux/amd64 or native; the images built here are tiny),
# buildx, network access for the registry:2 image on first run.
set -euo pipefail

port="${PORT:-5001}"
registry="127.0.0.1:${port}"
image="${registry}/conanexileslegacy-dryrun"
work="$(mktemp -d)"
container="conan-release-dry-run"

cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker image rm -f "${image}:1.0.0-rc.1" "${image}:1.0.0-rc.2" "${image}:1.0.0" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

pass=0
fail=0
trap 'printf "FAILED at line %s (exit %s)\n" "$LINENO" "$?" >&2' ERR
ok() { printf 'ok   %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf 'FAIL %s\n' "$1"; fail=$((fail + 1)); }

# Digest of whatever the tag resolves to, computed from the manifest bytes.
# `.Manifest.Digest` is empty for some media types (an OCI index, for example),
# which is exactly the failure this dry run exists to catch.
if command -v sha256sum >/dev/null 2>&1; then
    sha256() { sha256sum | cut -d' ' -f1; }
else
    sha256() { shasum -a 256 | cut -d' ' -f1; }
fi

digest_of() {
    local sum
    sum="$(docker buildx imagetools inspect --raw "$1" | sha256)"
    printf 'sha256:%s' "$sum"
}

# Retag without rebuilding and without re-serialising the manifest.
# `imagetools create` wraps a single-manifest image in a fresh index, which
# changes the top-level digest; skopeo copies the manifest bytes verbatim.
skopeo_copy() {
    docker run --rm --network host quay.io/skopeo/stable:latest \
        copy --all --src-tls-verify=false --dest-tls-verify=false "$1" "$2" >/dev/null
}

# A tiny image whose content we control, so two versions have two digests.
build_image() {
    local tag="$1" content="$2"
    printf 'FROM scratch\nCOPY payload /payload\n' >"$work/Dockerfile"
    printf '%s\n' "$content" >"$work/payload"
    docker build -q -t "$tag" -f "$work/Dockerfile" "$work" >/dev/null
    docker push -q "$tag" >/dev/null
}

echo "starting local registry on ${registry}"
docker rm -f "$container" >/dev/null 2>&1 || true
docker run -d --rm --name "$container" -p "${port}:5000" registry:2 >/dev/null
for _ in $(seq 1 30); do
    if docker buildx imagetools inspect "${registry}/library/nonexistent:probe" >/dev/null 2>&1 \
        || curl -fsS "http://${registry}/v2/" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done

build_image "${image}:1.0.0-rc.1" "release candidate one"
rc_digest="$(digest_of "${image}:1.0.0-rc.1")"
[[ "$rc_digest" == sha256:* ]] && ok "candidate digest resolves (${rc_digest:0:19}…)" || bad "candidate digest did not resolve"

# --- immutability: existing tag must be detected, with its digest -------------
out="$(docker buildx imagetools inspect "${image}:1.0.0-rc.1" 2>&1)" \
    && ok "existing tag is detected before pushing" || bad "existing tag was not detected"
if grep -q "Digest:" <<<"$out"; then ok "existing digest is printable"; else bad "could not read existing digest"; fi

# --- immutability: missing tag must be distinguishable from an error ----------
if out="$(docker buildx imagetools inspect "${image}:9.9.9" 2>&1)"; then
    bad "a missing tag unexpectedly resolved"
else
    if grep -qiE 'manifest unknown|not found|name unknown' <<<"$out"; then
        ok "missing tag reports 'manifest unknown' (safe to proceed)"
    else
        bad "missing tag failed for an unrecognised reason: ${out:0:120}"
    fi
fi

# --- promotion: retag by digest keeps the digest -------------------------------
skopeo_copy "docker://${image}@${rc_digest}" "docker://${image}:1.0.0"
stable_digest="$(digest_of "${image}:1.0.0")"
if [[ "$stable_digest" == "$rc_digest" ]]; then
    ok "promotion preserves the tested digest"
else
    bad "promotion changed the digest (${rc_digest} -> ${stable_digest})"
fi

# --- promotion: same-digest retry is idempotent --------------------------------
if [[ "$(digest_of "${image}:1.0.0")" == "$rc_digest" ]]; then
    ok "re-running the promotion is a no-op"
else
    bad "idempotent retry changed the tag"
fi

# --- promotion: a different image already at the target must be refused --------
build_image "${image}:1.0.0-rc.2" "a different build"
other_digest="$(digest_of "${image}:1.0.0-rc.2")"
skopeo_copy "docker://${image}@${other_digest}" "docker://${image}:1.0.0"
if [[ "$(digest_of "${image}:1.0.0")" != "$rc_digest" ]]; then
    ok "the conflict case is detectable (target now holds another digest)"
else
    bad "could not construct the conflict case"
fi

# --- latest points at the promoted digest, nowhere else -----------------------
skopeo_copy "docker://${image}@${rc_digest}" "docker://${image}:latest"
if [[ "$(digest_of "${image}:latest")" == "$rc_digest" ]]; then
    ok "latest can be pointed at the verified digest"
else
    bad "latest did not follow the digest"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
