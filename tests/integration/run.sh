#!/usr/bin/env bash
# Runs the integration tests inside a throwaway Docker-in-Docker container.
#
#   tests/integration/run.sh                # all tests
#   tests/integration/run.sh -x test_offline.py   # arguments are passed to pytest
#   KEEP=1 tests/integration/run.sh         # leave the container up for debugging
#
# Images pulled by the inner daemon are cached in the `surek-it-docker` volume.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
NAME=surek-it
IMAGE=surek-it-dind

docker build -q -t "$IMAGE" "$REPO/tests/integration" >/dev/null

if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker run -d --privileged --name "$NAME" \
    -e DOCKER_TLS_CERTDIR= \
    -v surek-it-docker:/var/lib/docker \
    -v "$REPO":/repo:ro \
    "$IMAGE" >/dev/null
fi

cleanup() {
  if [ -z "${KEEP:-}" ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

for _ in $(seq 60); do
  docker exec "$NAME" docker info >/dev/null 2>&1 && break
  sleep 1
done

# Tests work on a copy: the checkout is mounted read-only and its virtualenv
# belongs to another platform.
docker exec "$NAME" sh -c '
  rm -rf /src /work && mkdir -p /src /work /venv && chown surek /src /work /venv
'
docker exec -u surek "$NAME" sh -c '
  cd /repo && cp -r src tests pyproject.toml README.md /src/ &&
  cd /src && uv sync -q --extra dev
'
docker exec -u surek -e SUREK_INTEGRATION=1 -e SUREK_IT_IMMICH="${SUREK_IT_IMMICH:-}" -w /src/tests/integration "$NAME" \
  uv run -q pytest -p no:cacheprovider "$@"
