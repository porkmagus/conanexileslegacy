#!/bin/bash
# Stand-in for `wine64 ConanSandboxServer-Win64-Shipping.exe`.
#
# Behaviour is chosen with FAKE_GAME_MODE:
#   ok      write the world database and exit 0 on SIGINT (a clean save)
#   noSave  exit 0 on SIGINT without touching the database
#   marker  print a save marker and exit 0
#   ignore  ignore SIGINT and SIGTERM, forcing the runtime to escalate to SIGKILL
#   crash   exit 3 immediately
set -uo pipefail

mode="${FAKE_GAME_MODE:-ok}"
db="${FAKE_GAME_DB:-/tmp/game.db}"

on_int() {
    case "$mode" in
        ignore)
            ;;
        noSave)
            exit 0
            ;;
        marker)
            echo "SaveWorld"
            exit 0
            ;;
        *)
            mkdir -p "$(dirname "$db")"
            printf 'save' >> "$db"
            echo "World saved"
            exit 0
            ;;
    esac
}

on_term() {
    case "$mode" in
        ignore) ;;
        *) exit 1 ;;
    esac
}

trap on_int INT
trap on_term TERM

if [[ "$mode" == "crash" ]]; then
    exit 3
fi

echo "fake server started"
while true; do
    sleep 0.2
done
