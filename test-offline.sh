#!/bin/sh
set -eu
repo=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
image=${1:?Usage: sh test-offline.sh IMAGE [PLATFORM]}
platform=${2:-linux/arm64}
test "$(docker image inspect "$image" --format '{{index .Config.Labels "keep-on-prune"}}')" = true

run_tests() {
  docker run --rm --init --platform "$platform" --cpus 1 --memory 2g --memory-swap 2g \
    --cap-drop ALL --security-opt no-new-privileges --shm-size 64m \
    --mount "type=bind,source=$repo/tests,target=/tests,readonly" \
    "$@"
}

run_tests --network none "$image" python3 /tests/offline.py
run_tests --network none "$image" python3 /tests/video.py
# A fresh container has no cache to hide a download. The composition uses local fonts.
run_tests --network bridge --env CHECK_EGRESS=1 "$image" python3 /tests/video.py
