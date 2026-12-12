#!/usr/bin/env bash
# Create a win64 prefix and run a Windows console command under Wine.
#
# This is the strongest Wine check that does not need the game depot: it proves
# the selected Wine packaging can initialise a prefix and execute a Windows
# binary. It is run inside the image in CI for the default build and for the
# experimental WINE32=0 build. It is not a substitute for the native game test.
set -euo pipefail

# The image sets WINEPREFIX=/wine for the real server; never reuse that here.
export WINEPREFIX="${WINE_SMOKE_PREFIX:-/tmp/wine-smoke}"
export WINEARCH=win64
export WINEDEBUG="${WINEDEBUG:--all}"
rm -rf "$WINEPREFIX"

if command -v Xvfb >/dev/null 2>&1 && [ -z "${DISPLAY:-}" ]; then
    Xvfb :99 -screen 0 1024x768x16 >/tmp/xvfb-smoke.log 2>&1 &
    export DISPLAY=:99
    sleep 1
fi

echo "wine: $(wine --version)"
if ! wineboot -i >/tmp/wineboot.log 2>&1; then
    echo "wineboot failed:" >&2
    tail -50 /tmp/wineboot.log >&2
    exit 1
fi
test -d "$WINEPREFIX/drive_c/windows/system32" || {
    echo "prefix has no drive_c/windows/system32" >&2
    exit 1
}

if ! output="$(wine cmd /c "echo wine-smoke-ok" 2>/tmp/wine-cmd.err)"; then
    echo "wine cmd failed:" >&2
    tail -30 /tmp/wine-cmd.err >&2
    exit 1
fi
grep -qi "wine-smoke-ok" <<< "$output" || {
    echo "unexpected wine cmd output: $output" >&2
    exit 1
}

echo "prefix created and wine cmd executed"
