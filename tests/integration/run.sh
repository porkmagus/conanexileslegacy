#!/bin/bash
# Container-level checks that need a real Docker daemon and the real image.
#
# Run from the repository root:
#   docker build --platform linux/amd64 -t conanexileslegacy:test ./src
#   docker run --rm --platform linux/amd64 -v "$PWD/tests:/tests:ro" \
#       conanexileslegacy:test bash /tests/integration/run.sh
#
# Steam and the game are replaced by the mocks in tests/integration/mock, so no
# Steam account, download or game licence is involved.
set -euo pipefail

pass=0
fail=0

check() {
    local name="$1"
    shift
    local output
    if output="$("$@" 2>&1)"; then
        printf 'ok   %s\n' "$name"
        pass=$((pass + 1))
    else
        printf 'FAIL %s\n%s\n' "$name" "$output"
        fail=$((fail + 1))
    fi
}

check_output() {
    local name="$1"
    local expected="$2"
    shift 2
    local output
    output="$("$@" 2>&1)" || {
        printf 'FAIL %s (command failed)\n%s\n' "$name" "$output"
        fail=$((fail + 1))
        return
    }
    if [[ "$output" == *"$expected"* ]]; then
        printf 'ok   %s\n' "$name"
        pass=$((pass + 1))
    else
        printf 'FAIL %s (expected %q)\n%s\n' "$name" "$expected" "$output"
        fail=$((fail + 1))
    fi
}

# ---------------------------------------------------------------------------
# image contents
# ---------------------------------------------------------------------------
check "conand runs" /usr/local/bin/conand --version
check "rconcli is executable" test -x /usr/bin/rconcli
check "steamcmd is installed" test -x /opt/steamcmd/steamcmd.sh
check "wine is installed" bash -c 'wine --version'
check "xvfb is installed" bash -c 'command -v Xvfb'
check "python is 3.12+" python3 -c 'import sys; assert sys.version_info >= (3, 12)'
check "supervisor is gone" bash -c '! command -v supervisord'
check "redis is gone" bash -c '! command -v redis-cli'
check "vnc is gone" bash -c '! command -v x11vnc'
check "utf-8 locale" python3 -c 'import locale,sys; locale.setlocale(locale.LC_ALL, ""); sys.exit(0 if "utf8" in locale.setlocale(locale.LC_ALL).lower().replace("-", "") else 1)'

# ---------------------------------------------------------------------------
# every shell script parses on its own
# ---------------------------------------------------------------------------
for script in /entrypoint.sh /tests/integration/mock/steamcmd.sh /tests/integration/mock/fake-game.sh; do
    check_output "bash -n $script" "" bash -n "$script"
done

# ---------------------------------------------------------------------------
# configuration precedence inside the real image
# ---------------------------------------------------------------------------
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

export CONAND_ROOT="$work/conanexiles"
export CONAND_WINE="$work/wine"
export CONAND_BACKUPS="$work/backups"
export CONAND_RUN="$work/run"
mkdir -p "$CONAND_ROOT" "$CONAND_WINE" "$CONAND_BACKUPS" "$CONAND_RUN"
# conand drops to PUID when started as root, exactly as it does in production;
# give the scratch tree the ownership a real volume would have.
chown -R 1000:1000 "$work"

export ADMIN_PASSWORD="integration-secret"
export SERVER_NAME="Integration Legacy"
export PVP_ENABLED="true"
export MAX_PLAYERS="25"
unset CONANEXILES_INSTANCENAME || true

/usr/local/bin/conand config >/dev/null
check "config writes ServerName to Engine.ini" \
    grep -q '^ServerName=Integration Legacy$' \
    "$CONAND_ROOT/ConanSandbox/Saved/Config/WindowsServer/Engine.ini"
check_output "config is idempotent" '"changes": []' \
    /usr/local/bin/conand config
check "ServerSettings carries the admin password" \
    grep -q '^AdminPassword=integration-secret$' \
    "$CONAND_ROOT/ConanSandbox/Saved/Config/WindowsServer/ServerSettings.ini"
check "passwords stay out of a debug log" bash -c '
    LOG_LEVEL=debug /usr/local/bin/conand config >"$0" 2>&1
    ! grep -q "integration-secret" "$0"
' "$work/log.txt"

# ---------------------------------------------------------------------------
# v1.1 read-only surfaces and configuration validation
# ---------------------------------------------------------------------------
check_output "mods status is read-only" '"mode": "preserved"' \
    /usr/local/bin/conand mods status --json
check_output "maintenance status is read-only" '"maintenance": null' \
    /usr/local/bin/conand maintenance status --json
check_output "notifications are disabled by default" '"enabled": false' \
    /usr/local/bin/conand notify status --json
check "entrypoint keeps machine-readable stdout clean" bash -c '
    /entrypoint.sh notify status --json 2>/dev/null | python3 -c "import json,sys; json.load(sys.stdin)"
'
check_output "a bad restart schedule is rejected" "RESTART_SCHEDULE" \
    bash -c 'RESTART_SCHEDULE=25:00 /usr/local/bin/conand config 2>&1; exit 0'
check_output "both mod sources are rejected" "mutually exclusive" \
    bash -c 'MOD_IDS=111 MOD_COLLECTION_ID=222 /usr/local/bin/conand config 2>&1; exit 0'

# ---------------------------------------------------------------------------
# backup + restore round trip on a real SQLite database
# ---------------------------------------------------------------------------
db="$CONAND_ROOT/ConanSandbox/Saved/game.db"
sqlite3 "$db" "CREATE TABLE t (value TEXT); INSERT INTO t VALUES ('one');"
archive="$(/usr/local/bin/conand backup --reason integration | python3 -c 'import json,sys; print(json.load(sys.stdin)["path"])')"
check "backup archive exists" test -f "$archive"
check "backup verifies" /usr/local/bin/conand backups verify "$archive"

sqlite3 "$db" "INSERT INTO t VALUES ('two');"
/usr/local/bin/conand restore "$archive" --yes >/dev/null
check "restore rolled the database back" bash -c "[ \"\$(sqlite3 '$db' 'SELECT count(*) FROM t;')\" = 1 ]"

# ---------------------------------------------------------------------------
# lifecycle: install from the mock SteamCMD, then a clean SIGTERM shutdown
# ---------------------------------------------------------------------------
export CONAND_STEAMCMD_BIN=/tests/integration/mock/steamcmd.sh
export FAKE_STEAMCMD_STATE="$work/steam-state"
export FAKE_INSTALL_DIR="$CONAND_ROOT"
export CONAND_WINE_BIN=/tests/integration/mock/fake-game.sh
export FAKE_GAME_MODE=ok
export FAKE_GAME_DB="$db"
export AUTO_UPDATE=false
export BACKUP_ENABLED=false
export SHUTDOWN_TIMEOUT=20

rm -f "$CONAND_ROOT/.conand/update.json"
: > "$work/serve.log"
/usr/local/bin/conand serve >>"$work/serve.log" 2>&1 &
serve_pid=$!
for _ in $(seq 1 150); do
    grep -q "game process started" "$work/serve.log" && break
    kill -0 "$serve_pid" 2>/dev/null || break
    sleep 0.2
done
if ! grep -q "game process started" "$work/serve.log"; then
    printf 'FAIL server launches the verified mock install\n--- serve.log ---\n'
    tail -25 "$work/serve.log"
    fail=$((fail + 1))
else
    printf 'ok   server launches the verified mock install\n'
    pass=$((pass + 1))
fi

kill -TERM "$serve_pid"
wait "$serve_pid" || true
check "SIGTERM produces a clean save" grep -q "world saved on shutdown" "$work/serve.log"
check "runtime reports stopped" grep -q "state: stopped" "$work/serve.log"
check "world database was written" test -s "$db"

# ---------------------------------------------------------------------------
# a half-written update must fail closed
# ---------------------------------------------------------------------------
printf '{"phase": "installing", "expected": "999999"}\n' > "$CONAND_ROOT/.conand/update.json"
check_output "unverified interrupted update fails closed" "half-updated" \
    bash -c 'timeout 60 /usr/local/bin/conand serve; exit 0'

# ---------------------------------------------------------------------------
# entrypoint: narrow ownership adoption for existing root-owned volumes
# ---------------------------------------------------------------------------
check "entrypoint adopts root-owned volumes and keeps file modes" bash -c '
    set -euo pipefail
    unset CONAND_ROOT CONAND_WINE CONAND_BACKUPS CONAND_RUN CONAND_STEAMCMD_BIN CONAND_WINE_BIN
    mkdir -p /conanexiles/ConanSandbox
    printf "x" > /conanexiles/ConanSandbox/stale.db
    chmod 0640 /conanexiles/ConanSandbox/stale.db
    chown -R root:root /conanexiles
    ADMIN_PASSWORD=integration-secret PUID=4321 PGID=4321 /entrypoint.sh config >/dev/null
    uid="$(stat -c %u /conanexiles/ConanSandbox/stale.db)"
    mode="$(stat -c %a /conanexiles/ConanSandbox/stale.db)"
    [[ "$uid" == "4321" && "$mode" == "640" ]]
'

# ---------------------------------------------------------------------------
printf '\n%d passed, %d failed\n' "$pass" "$fail"
[[ "$fail" -eq 0 ]]
