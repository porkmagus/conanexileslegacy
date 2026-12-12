#!/bin/bash
# Validate every deployment file the project ships.
#
# Run from anywhere: tools/check_compose.sh
# Used by CI ("compose" job) and safe to run locally. It creates a throwaway
# .env when the repository does not have one, and removes it again, so an
# operator's real .env is never touched.
set -u

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root" || exit 78

pass=0
fail=0
created_env=0
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"; rm -f "$root/.envfile-legacy.test.yml"; if [ "$created_env" = 1 ]; then rm -f .env; fi' EXIT

if [ ! -f .env ]; then
    cp .env.example .env
    printf 'ADMIN_PASSWORD=%s\n' "compose-check-password" >> .env
    created_env=1
fi

ok() { printf 'ok   %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf 'FAIL %s\n' "$1"; fail=$((fail + 1)); }

expect_ok() {
    local name="$1"
    shift
    if "$@" >"$scratch/out" 2>&1; then
        ok "$name"
    else
        bad "$name"
        sed 's/^/     /' "$scratch/out" | tail -5
    fi
}

expect_fail() {
    local name="$1"
    shift
    if "$@" >"$scratch/out" 2>&1; then
        bad "$name (expected failure)"
    else
        ok "$name"
    fi
}

# ---- canonical deployment -------------------------------------------------
expect_ok "docker-compose.yml (prebuilt)" docker compose config --quiet
expect_ok "docker-compose.yml + build overlay" \
    docker compose -f docker-compose.yml -f docker-compose.build.yml config --quiet

# ---- the canonical file is the whole contract -----------------------------
# Every public setting is present (active or commented), presence-sensitive
# settings stay commented, the password is required and no env_file is needed.
if python3 tools/check_compose_settings.py >"$scratch/settings" 2>&1; then
    ok "docker-compose.yml documents every supported setting"
else
    bad "docker-compose.yml does not document every supported setting"
    sed 's/^/     /' "$scratch/settings" | tail -10
fi

# ...and it renders with no .env at all, which is the promise.
if (cd "$root" && env -u ADMIN_PASSWORD ADMIN_PASSWORD=no-env-required-password \
    docker compose --env-file /dev/null config --quiet >"$scratch/noenv" 2>&1); then
    ok "docker-compose.yml renders without any .env file"
else
    bad "docker-compose.yml needs an .env file"
    sed 's/^/     /' "$scratch/noenv" | tail -5
fi

# ---- legacy .env deployments keep working --------------------------------
# The documented migration is to uncomment `env_file: - .env`. That path must
# still inject presence-sensitive settings, which the canonical file leaves
# commented out on purpose.
legacy_overlay="$root/.envfile-legacy.test.yml"
cat > "$legacy_overlay" <<'YAML'
services:
  conan:
    env_file:
      - .env
YAML
printf 'MOD_IDS=111111222,333333444\n' >> .env
if docker compose -f docker-compose.yml -f "$legacy_overlay" config 2>"$scratch/legacy.err" \
    | grep -q 'MOD_IDS: 111111222,333333444'; then
    ok "the documented env_file overlay still injects presence-sensitive .env values"
else
    bad "the documented env_file overlay does not inject .env values"
    sed 's/^/     /' "$scratch/legacy.err" | tail -5
fi
rm -f "$legacy_overlay"

# ---- Portainer files ------------------------------------------------------
expect_ok "deploy/portainer/stack.yml (with password)" \
    env ADMIN_PASSWORD=compose-check-password docker compose -f deploy/portainer/stack.yml config --quiet
expect_fail "deploy/portainer/stack.yml refuses to render without a password" \
    env -u ADMIN_PASSWORD docker compose -f deploy/portainer/stack.yml config --quiet
expect_ok "deploy/portainer/stack.build.yml (with password)" \
    env ADMIN_PASSWORD=compose-check-password docker compose -f deploy/portainer/stack.build.yml config --quiet

# ---- advanced examples ----------------------------------------------------
for profile in dedicated shared constrained; do
    expect_ok "examples/resource-profiles/$profile.yml" \
        env ADMIN_PASSWORD=compose-check-password docker compose -f "examples/resource-profiles/$profile.yml" config --quiet
    expect_fail "examples/resource-profiles/$profile.yml refuses to render without a password" \
        env -u ADMIN_PASSWORD docker compose -f "examples/resource-profiles/$profile.yml" config --quiet
done
expect_ok "docs/development/acceptance/compose.yml" \
    env ADMIN_PASSWORD=compose-check-password docker compose -f docs/development/acceptance/compose.yml config --quiet
expect_fail "acceptance compose refuses to render without a password" \
    env -u ADMIN_PASSWORD docker compose -f docs/development/acceptance/compose.yml config --quiet
for dir in examples/bind-mount examples/modded examples/multi-instance \
    examples/s3-offsite examples/metrics; do
    # Deterministic env: base defaults, then the example's own values, then a
    # throwaway password, so a developer's local .env can never mask a broken
    # example.
    cp .env.example "$dir/.env"
    if [ -f "$dir/.env.example" ]; then
        cat "$dir/.env.example" >> "$dir/.env"
    fi
    printf 'ADMIN_PASSWORD=%s\n' "compose-check-password" >> "$dir/.env"
    expect_ok "$dir/docker-compose.yml" \
        docker compose --env-file "$dir/.env" -f "$dir/docker-compose.yml" config --quiet
    rm -f "$dir/.env"
done

# Overlay examples are not standalone stacks: they refine the canonical file.
expect_ok "examples/resource-limits overlay" \
    docker compose -f docker-compose.yml -f examples/resource-limits/docker-compose.yml config --quiet

# ---- interpolation: custom ports reach the published mappings -------------
custom="$scratch/custom.yml"
if GAME_PORT=7800 PINGER_PORT=7801 QUERY_PORT=27016 docker compose config >"$custom" 2>"$scratch/err"; then
    if grep -q 'published: "7800"' "$custom" && grep -q 'published: "7801"' "$custom"; then
        ok "custom GAME_PORT/PINGER_PORT interpolate into the port mappings"
    else
        bad "custom ports did not reach the published mappings"
    fi
else
    bad "custom port interpolation failed"
    sed 's/^/     /' "$scratch/err" | tail -5
fi

# ---- RCON must never be published by default ------------------------------
rcon_published=0
for file in docker-compose.yml deploy/portainer/stack.yml deploy/portainer/stack.build.yml \
    examples/bind-mount/docker-compose.yml examples/modded/docker-compose.yml \
    examples/multi-instance/docker-compose.yml examples/s3-offsite/docker-compose.yml \
    examples/metrics/docker-compose.yml; do
    if grep -E '^\s*-\s*"?\$\{?RCON_PORT' "$file" | grep -v '^\s*#' >/dev/null 2>&1; then
        rcon_published=1
        printf '     %s publishes RCON\n' "$file"
    fi
done
if [ "$rcon_published" = 0 ]; then
    ok "RCON is not published by any shipped compose file"
else
    bad "a shipped compose file publishes RCON by default"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
