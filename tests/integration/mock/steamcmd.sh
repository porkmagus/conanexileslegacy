#!/bin/bash
# Minimal SteamCMD stand-in for integration tests.
#
# Honours the same arguments the runtime uses and writes the same artefacts a
# real install would leave behind (appmanifest + shipping executable), so the
# runtime's verification logic is exercised for real.
set -euo pipefail

state="${FAKE_STEAMCMD_STATE:-/tmp/fake-steamcmd-state}"
mode="${FAKE_STEAMCMD_MODE:-ok}"

count=0
if [[ -f "$state" ]]; then
    count="$(cat "$state")"
fi
printf '%s\n' "$((count + 1))" > "$state"

case "$mode" in
    sleep)
        sleep 30
        ;;
    fail)
        echo "Error! App '443030' state is 0x202 after update job."
        exit 1
        ;;
    fail-twice)
        if (( count < 2 )); then
            echo "Error! App '443030' state is 0x202 after update job."
            exit 1
        fi
        ;;
esac

args=" $* "
case "$args" in
    *app_info_print*)
        cat <<'APPMANIFEST'
"443030"
{
	"common"
	{
		"name"		"Conan Exiles Dedicated Server"
	}
	"depots"
	{
		"branches"
		{
			"public"
			{
				"buildid"		"999"
			}
			"conan-exiles-legacy"
			{
				"buildid"		"424242"
			}
		}
	}
}
APPMANIFEST
        ;;
    *runscript*)
        install="${FAKE_INSTALL_DIR:-/conanexiles}"
        mkdir -p "$install/steamapps" "$install/ConanSandbox/Binaries/Win64"
        printf '"AppState"\n{\n\t"appid"\t"443030"\n\t"buildid"\t"424242"\n}\n' \
            > "$install/steamapps/appmanifest_443030.acf"
        printf 'MZ' > "$install/ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe"
        echo "Success! App '443030' fully installed."
        ;;
esac

exit 0
