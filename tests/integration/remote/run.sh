#!/bin/bash
# Run the remote-backup integration suite against a real S3-compatible service.
#
#   tests/integration/remote/run.sh
#
# Starts a pinned adobe/s3mock container (no cloud account, no credentials),
# waits for it to accept connections, and runs the s3-marked pytest module.
# Set S3MOCK_IMAGE to change the pinned image, or CONAND_TEST_S3_ENDPOINT to use
# an already-running service (the bucket must be creatable there).
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
port="${S3MOCK_PORT:-9090}"
image="${S3MOCK_IMAGE:-adobe/s3mock:5.2.3}"
container="conand-s3mock-$$"
started=0

cleanup() {
    if [ "$started" = 1 ]; then
        docker rm -f "$container" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

if [ -z "${CONAND_TEST_S3_ENDPOINT:-}" ]; then
    if ! command -v docker >/dev/null 2>&1; then
        echo "docker is required to start the local S3 service" >&2
        exit 1
    fi
    echo "starting $image on 127.0.0.1:${port}"
    docker run -d --rm --name "$container" \
        -e "COM_ADOBE_TESTING_S3MOCK_STORE_INITIAL_BUCKETS=${CONAND_TEST_S3_BUCKET:-conan-backup-test}" \
        -p "127.0.0.1:${port}:9090" "$image" >/dev/null
    started=1
    readiness="favicon"
    export CONAND_TEST_S3_ENDPOINT="http://127.0.0.1:${port}"
fi

if [ "${readiness:-tcp}" = "favicon" ]; then
echo "waiting for ${CONAND_TEST_S3_ENDPOINT}/favicon.ico"
python3 - "$CONAND_TEST_S3_ENDPOINT" <<'PY'
import sys
import time
import urllib.error
import urllib.request

url = sys.argv[1].rstrip("/") + "/favicon.ico"
deadline = time.time() + 120
last = "no response"
while time.time() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            if response.status == 200:
                print("service is ready")
                raise SystemExit(0)
            last = f"HTTP {response.status}"
    except (urllib.error.URLError, OSError) as error:
        last = str(error)
    time.sleep(1)
print(f"service did not become ready: {last}", file=sys.stderr)
raise SystemExit(1)
PY
else
echo "waiting for ${CONAND_TEST_S3_ENDPOINT}"
python3 - "$CONAND_TEST_S3_ENDPOINT" <<'PY'
import socket
import sys
import time
from urllib.parse import urlsplit

parts = urlsplit(sys.argv[1])
host, port = parts.hostname or "127.0.0.1", parts.port or 80
deadline = time.time() + 120
while time.time() < deadline:
    try:
        with socket.create_connection((host, port), timeout=2):
            print("service is accepting connections")
            raise SystemExit(0)
    except OSError:
        time.sleep(1)
print("service did not become ready", file=sys.stderr)
raise SystemExit(1)
PY
fi

export CONAND_TEST_S3_BUCKET="${CONAND_TEST_S3_BUCKET:-conan-backup-test}"
export CONAND_TEST_S3_REGION="${CONAND_TEST_S3_REGION:-us-east-1}"
export PYTHONPATH="${root}/src${PYTHONPATH:+:${PYTHONPATH}}"

cd "$root"
python3 -m pytest tests/integration/test_remote_s3.py -q "$@"
