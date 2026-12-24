#!/usr/bin/env bash
# Start a built MeTube image and check that it works, so that a broken image is
# not published: see image_check.py for what is checked.
#
#   .github/scripts/test-image.sh IMAGE [PLATFORM]
#
# CONTAINER_CLI names the tool to run it with (default: docker).
set -euo pipefail

image=${1:?usage: test-image.sh IMAGE [PLATFORM]}
platform=${2:-}
cli=${CONTAINER_CLI:-docker}
here=$(cd "$(dirname "$0")" && pwd)
name="metube-image-test-$$"

finish() {
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "The image does not work: $image${platform:+ ($platform)}"
        echo "--- the container's log:"
        "$cli" logs "$name" 2>&1 | tail -n 60 || true
    fi
    "$cli" stop "$name" >/dev/null 2>&1 || true
    "$cli" rm "$name" >/dev/null 2>&1 || true
    exit "$status"
}
trap finish EXIT

# The clip is served from inside the container, which MeTube refuses by default.
"$cli" run -d --name "$name" ${platform:+--platform "$platform"} \
    -e ALLOW_PRIVATE_ADDRESSES=true "$image" >/dev/null
"$cli" exec "$name" python3 -u -c "$(cat "$here/image_check.py")"
echo "The image works: $image${platform:+ ($platform)}"
