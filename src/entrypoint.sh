#!/bin/bash
# Root-only preparation, then drop privileges and hand over to the runtime.
#
# This script is the only part of the container that runs as root. It does four
# things and nothing else:
#   1. applies TZ so the process sees the operator's timezone,
#   2. maps the `conan` user onto PUID/PGID,
#   3. adopts ownership of the mounted volumes *once*, narrowly scoped to the
#      three mount points (never a blind recursive chmod),
#   4. proves the target user can write, then execs the runtime as that user.
set -euo pipefail

log() { printf '%s INFO  entrypoint: %s\n' "$(date -Iseconds)" "$*" >&2; }
fail() {
    local message="$1"
    local code="${2:-78}"
    printf '%s ERROR entrypoint: %s\n' "$(date -Iseconds)" "$message" >&2
    exit "$code"
}

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

# A container that already runs unprivileged cannot do any of the setup below.
if [[ "$(id -u)" -ne 0 ]]; then
    log "running as uid $(id -u); skipping ownership setup"
    exec /usr/local/bin/conand "$@"
fi

[[ "$PUID" =~ ^[0-9]+$ ]] || fail "PUID must be numeric, got '$PUID'"
[[ "$PGID" =~ ^[0-9]+$ ]] || fail "PGID must be numeric, got '$PGID'"
(( PUID > 0 )) || fail "PUID=0 would run the game as root; set PUID to an unprivileged id"
(( PGID > 0 )) || fail "PGID=0 would run the game as root; set PGID to an unprivileged id"
(( PUID < 4294967295 )) || fail "PUID is out of range"
(( PGID < 4294967295 )) || fail "PGID is out of range"

# ---- timezone -------------------------------------------------------------
if [[ -n "${TZ:-}" ]]; then
    if [[ -e "/usr/share/zoneinfo/${TZ}" ]]; then
        ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime
        printf '%s\n' "$TZ" > /etc/timezone
    else
        log "TZ '${TZ}' is not in the image timezone database; keeping UTC"
        export TZ=UTC
    fi
fi

# ---- user mapping ---------------------------------------------------------
if ! id conan >/dev/null 2>&1; then
    fail "the image is missing the 'conan' user; rebuild the image"
fi
if [[ "$(id -g conan)" != "$PGID" ]]; then
    groupmod --non-unique --gid "$PGID" conan
fi
if [[ "$(id -u conan)" != "$PUID" ]]; then
    usermod --non-unique --uid "$PUID" --gid "$PGID" conan
fi

mkdir -p /conanexiles /wine /backups /run/conand /home/conan
chown "$PUID:$PGID" /run/conand || fail "cannot prepare /run/conand"
chown "$PUID:$PGID" /home/conan || fail "cannot prepare /home/conan"

STATE_DIR="/conanexiles/.conand"
mkdir -p "$STATE_DIR" || fail "cannot create $STATE_DIR (is the volume writable?)"
OWNERSHIP_FILE="$STATE_DIR/ownership.txt"

record_owner() {
    local path="$1"
    if [[ -f "$OWNERSHIP_FILE" ]]; then
        local temporary="$OWNERSHIP_FILE.tmp"
        awk -v p="$path" '$1 != p' "$OWNERSHIP_FILE" > "$temporary" 2>/dev/null || true
        [[ -f "$temporary" ]] && mv -f "$temporary" "$OWNERSHIP_FILE"
    fi
    printf '%s %s\n' "$path" "$PUID:$PGID" >> "$OWNERSHIP_FILE"
}

recorded_owner() {
    local path="$1"
    [[ -f "$OWNERSHIP_FILE" ]] || return 0
    awk -v p="$path" '$1 == p {value = $2} END {print value}' "$OWNERSHIP_FILE"
}

# Adopt ownership of one mount point at most once, and never blindly: the
# top-level directory is always checked, and the deep scan only runs when the
# marker does not prove that this exact path was already adopted.
#
# Note: Docker re-populates an *empty* named volume from the image on every
# container start, which resets the directory's owner to the image uid. An empty
# /backups therefore looks un-adopted at each start; the check below notices and
# re-applies a cheap chown of an empty directory.
adopt_ownership() {
    local path="$1"
    local want="$PUID:$PGID"
    local actual recorded
    actual="$(stat -c '%u:%g' "$path" 2>/dev/null || echo unknown)"
    recorded="$(recorded_owner "$path")"

    if [[ "$actual" == "$want" ]]; then
        if [[ "$path" == "/opt/steamcmd" ]]; then
            # Container-local directory: ownership never survives a restart, but
            # it is small and freshly correct in every new container.
            return 0
        fi
        if [[ "$recorded" == "$want" ]]; then
            log "ownership of $path already $want"
            return 0
        fi
    fi

    log "adopting ownership of $path -> $want"
    if ! chown -R "$want" "$path" 2>/dev/null; then
        fail "cannot change ownership of $path; for externally managed network volumes set SKIP_OWNERSHIP_FIX=true"
    fi
    record_owner "$path"
}

ensure_writable() {
    local path="$1"
    if setpriv --reuid="$PUID" --regid="$PGID" --init-groups -- test -w "$path"; then
        return 0
    fi
    # The marker can be stale (a replaced volume, a restored /conanexiles, an
    # image cache entry). Fix it here instead of telling the operator to chmod.
    log "WARN: $path was not writable by $PUID:$PGID; re-applying ownership"
    if chown -R "$PUID:$PGID" "$path" 2>/dev/null \
        && setpriv --reuid="$PUID" --regid="$PGID" --init-groups -- test -w "$path"; then
        record_owner "$path"
        log "$path is writable again"
        return 0
    fi
    fail "$path is not writable by $PUID:$PGID — check the mount and its ownership (see docs/migration.md)"
}

if [[ "${SKIP_OWNERSHIP_FIX:-false}" =~ ^(1|true|yes|on)$ ]]; then
    log "SKIP_OWNERSHIP_FIX is set; leaving volume ownership untouched"
else
    for path in /conanexiles /wine /backups /opt/steamcmd; do
        adopt_ownership "$path"
    done
fi

# ---- prove the unprivileged user can work ---------------------------------
for path in /conanexiles /wine /backups /opt/steamcmd /home/conan; do
    ensure_writable "$path"
done

export HOME=/home/conan
export TZ="${TZ:-UTC}"
log "starting as uid=$PUID gid=$PGID tz=$TZ"
exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups --inh-caps=-all -- /usr/local/bin/conand "$@"
