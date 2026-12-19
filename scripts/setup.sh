#!/usr/bin/env bash
# Creates .env and the RPC login. Safe to run again: an existing .env and password are kept.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

[ -f .env ] || cp .env.example .env
chmod 600 .env
set -a; . ./.env; set +a

if [ -z "${RPC_PASSWORD:-}" ]; then
  RPC_PASSWORD=$(openssl rand -hex 32)
  sed -i "s/^RPC_PASSWORD=.*/RPC_PASSWORD=$RPC_PASSWORD/" .env
fi

# Same format as Dogecoin Core's share/rpcuser/rpcuser.py: user:salt$HMAC-SHA256(salt, password)
salt=$(openssl rand -hex 16)
hash=$(printf %s "$RPC_PASSWORD" | openssl dgst -sha256 -hmac "$salt" | awk '{print $NF}')
sed -i "s/^RPC_AUTH=.*/RPC_AUTH='$RPC_USER:$salt\$$hash'/" .env

cat <<TXT
Ready. If the node was already running: docker compose up -d, because the login hash is new.

In fdc-suite-deployment/.env:
  DOGE_NODE_URL=http://$RPC_BIND:$RPC_PORT
  DOGE_NODE_USERNAME=$RPC_USER
  DOGE_NODE_PASSWORD=<RPC_PASSWORD from $PWD/.env>
TXT
