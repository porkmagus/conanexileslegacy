#!/bin/bash
set -euo pipefail
source /usr/bin/conanexiles_controller
fixture='"branches"
{
    "public"
    {
        "buildid" "999"
    }
    "conan-exiles-legacy"
    {
        "buildid" "123"
    }
}'
[[ "$(printf '%s\n' "$fixture" | parse_legacy_build)" == 123 ]]
[[ -z "$(printf '%s\n' '"public" { "buildid" "999" }' | parse_legacy_build)" ]]
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
LEGACY_EXE="$tmp/server.exe"
LEGACY_MARKER="$tmp/marker"
printf 'exe' > "$LEGACY_EXE"
get_installed_build() { echo 123; }
if legacy_ready; then exit 1; fi
echo 999 > "$LEGACY_MARKER"
if legacy_ready; then exit 1; fi
echo 123 > "$LEGACY_MARKER"
legacy_ready
grep -Fx 'app_update 443030 -beta conan-exiles-legacy validate' /install.txt
echo 'Legacy selection and launch guard tests passed.'
