#!/usr/bin/env bash
set -euo pipefail

image=${1:?supply an image tag}
test "$(uname -m)" = aarch64
docker build --platform linux/arm64 \
  --label "org.opencontainers.image.source=https://github.com/f5-sales-demo/self-hosted-runner" \
  --label "org.opencontainers.image.revision=$(git rev-parse HEAD)" \
  --file Dockerfile.arm64-container-build --tag "$image" .
test "$(docker image inspect --format '{{.Architecture}}' "$image")" = arm64
# Expand the smoke checks inside the container.
# shellcheck disable=SC2016
docker run --rm --read-only --network none --user 1001 \
  --tmpfs /tmp --env RUSTUP_HOME=/tmp/rustup --env CARGO_HOME=/tmp/cargo \
  --cap-drop ALL --security-opt no-new-privileges \
  "$image" /bin/bash -ec '
    test "$(id -u)" = 1001
    ! command -v sudo
    test "$(uname -m)" = aarch64
    test -x /home/runner/run.sh
    test -x /home/runner/bin/Runner.Listener
    git lfs version
    test "$(python --version)" = "Python $1"
    test "$(python3 --version)" = "Python $1"
    test -f "/opt/hostedtoolcache/Python/$1/arm64.complete"
    python3 -m venv /tmp/python-smoke
    test "$(/tmp/python-smoke/bin/python --version)" = "Python $1"
    test "$(node --version)" = "v$2"
    test "$(node -p process.arch)" = arm64
    test "$(npm --version)" = "$3"
    test -f "/opt/hostedtoolcache/node/$2/arm64.complete"
    test "$("/opt/hostedtoolcache/node/$2/arm64/bin/node" --version)" = "v$2"
    export RUNNER_RUNTIME_DIR=/tmp/runner-work RUNNER_TOOL_CACHE=/tmp/runner-work/_tool
    mkdir -p "$RUNNER_RUNTIME_DIR"
    /usr/local/libexec/prepare-runner-tool-cache
    test -f "$RUNNER_TOOL_CACHE/node/$2/arm64.complete"
    test "$("$RUNNER_TOOL_CACHE/node/$2/arm64/bin/node" --version)" = "v$2"
    jq --version
    rustup --version
    docker --version
    docker buildx version
    docker compose version
  ' toolchain-smoke "$(cat .python-version)" "$(cat .node-version)" "$(jq -er .npm catalog/node-runtime.json)"
