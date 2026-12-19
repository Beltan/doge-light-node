#!/usr/bin/env bash
# Tells whether the indexer can use this node, by reading blocks with the indexer's own image and client code,
# over the same address and login it will use.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

INDEXER_IMAGE=${INDEXER_IMAGE:-ghcr.io/flare-foundation/verifier-utxo-indexer:v1.1.2@sha256:87bf6348d24f1a673368f620a19460f59f0911430cffce860592cf12cfb978ff}

address=$RPC_BIND
[ "$address" != 0.0.0.0 ] || address=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')
SOURCE_NAME=doge NODE_RPC_URL=http://$address:$RPC_PORT AUTH_USERNAME=$RPC_USER AUTH_PASSWORD=$RPC_PASSWORD \
  docker run --rm -i -e SOURCE_NAME -e NODE_RPC_URL -e AUTH_USERNAME -e AUTH_PASSWORD \
  --entrypoint python "$INDEXER_IMAGE" - < scripts/check.py
