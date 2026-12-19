#!/usr/bin/env bash
# Fills this node's empty data volume from a full node with a transaction index on the same machine, which keeps
# running. See seed.py. Usage: scripts/seed-from-full-node.sh <docker volume of the full node>
set -euo pipefail
cd "$(dirname "$0")/.."
source_volume=${1:?usage: $0 <docker volume of the full node>}
set -a; . ./.env; set +a
volume=${COMPOSE_PROJECT_NAME:-doge-light-node}_data

docker volume inspect "$source_volume" >/dev/null
[ -z "$(docker ps -q --filter volume="$volume")" ] || { echo "stop the light node first: docker compose down" >&2; exit 1; }
docker compose create >/dev/null 2>&1   # creates the volume with compose's labels

# Both volumes have to be in one mount, or hard links between them fail. That mount holds every volume of this machine,
# so the image and the package are pinned by hash and the container that gets it has no network.
packages=$(mktemp -d); trap 'rm -rf "$packages"' EXIT
image=python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
echo "plyvel==1.5.1 --hash=sha256:8b26b09d6ae9c679c877153aa4bd7f763e5e983a61b7c0c955653e7a494b6126" > "$packages/requirements.txt"   # x86-64
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$packages:/packages" "$image" \
  pip install -q --disable-pip-version-check --root-user-action=ignore --no-compile --only-binary :all: --require-hashes --target /packages -r /packages/requirements.txt
docker run --rm --network none -e PYTHONPATH=/packages -e PYTHONDONTWRITEBYTECODE=1 -v "$packages:/packages:ro" -v "$(docker info -f '{{.DockerRootDir}}')/volumes:/volumes" -v "$PWD/scripts/seed.py:/seed.py:ro" \
  "$image" python -u /seed.py "/volumes/$source_volume/_data/${REGTEST:+regtest/}" "/volumes/$volume/_data/${REGTEST:+regtest/}" "${COPY_MBPS:-200}"
