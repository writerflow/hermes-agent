#!/usr/bin/env bash
# Build hermes-pin-test:<pin-commit> from the pin alone (network is used here, at build time only).
# Usage: scripts/build_pin_test_image.sh <clone> <pin-commit>
#   <clone>      a git clone that holds the pin commit (for example after fetching the pin tag)
#   <pin-commit> the full 40-character pin commit ID
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <clone> <pin-commit>" >&2
  exit 3
fi
clone="$1"
pin="$2"
if ! [[ "$pin" =~ ^[0-9a-f]{40}$ ]]; then
  echo "pin must be a full 40-character commit ID" >&2
  exit 3
fi
git -C "$clone" cat-file -e "${pin}^{commit}"

tools="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
scratch_root="${PATCH_TOOLS_SCRATCH:-$HOME/.cache/hermes-patch-builds-dev}"
context="$scratch_root/pin-context/$pin"
rm -rf "$context"
mkdir -p "$context"
trap 'rm -rf "$context"' EXIT

# The pin's tree only: no .git, no PR code.
git -C "$clone" archive --format=tar "$pin" | tar -x -C "$context"

docker build --target runtime_base -t "hermes-pin-test-base:$pin" "$context"
docker build -f "$tools/docker/pin-test.Dockerfile" \
  --build-arg "BASE=hermes-pin-test-base:$pin" --build-arg "PIN=$pin" \
  -t "hermes-pin-test:$pin" "$context"
docker image inspect --format '{{.Id}} {{.Size}}' "hermes-pin-test:$pin"
