#!/bin/sh
set -eu
repo=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
image=${1:?Usage: sh test-offline.sh IMAGE [PLATFORM]}
platform=${2:-linux/arm64}
test "$(docker image inspect "$image" --format '{{index .Config.Labels "keep-on-prune"}}')" = true

shm=64m
run_tests() {
  docker run --rm --init --platform "$platform" --cpus 1 --memory 2g --memory-swap 2g \
    --cap-drop ALL --security-opt no-new-privileges --shm-size "$shm" \
    --mount "type=bind,source=$repo/tests,target=/tests,readonly" \
    "$@"
}

version=$(docker image inspect "$image" --format '{{index .Config.Labels "org.opencontainers.image.version"}}')
run_tests --network none --env "IMAGE_VERSION=$version" "$image" python3 /tests/capabilities.py
docker run --rm --platform "$platform" --network none --cpus 0.5 --memory 512m --memory-swap 512m \
  --cap-drop ALL --security-opt no-new-privileges --shm-size 128m \
  --mount "type=bind,source=$repo/tests,target=/tests,readonly" \
  --env SMALL_CONTAINER=1 "$image" python3 /tests/capabilities.py -k resources
run_tests --network none "$image" python3 /tests/offline.py
run_tests --network none "$image" python3 /tests/video.py
# A fresh container has no cache to hide a download. The composition uses local fonts.
run_tests --network bridge --env CHECK_EGRESS=1 "$image" python3 /tests/video.py

# Chromium uses a different shared-memory path on a small /dev/shm.
for shm in 64m 256m; do
  volume=$(docker volume create)
  trap 'docker volume rm "$volume" >/dev/null' EXIT
  for phase in exercise remount; do
    run_tests --network none --mount "type=volume,source=$volume,target=/tmp" \
      "$image" python3 /tests/browser_workspace.py "$phase"
  done
  docker volume rm "$volume" >/dev/null
  trap - EXIT
  # The full suite above already exercises both recordings at 64 MiB.
  if [ "$shm" = 256m ]; then
    run_tests --network none "$image" python3 /tests/offline.py -k browser_recording
  fi
done
