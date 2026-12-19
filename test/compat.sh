#!/usr/bin/env bash
# Does the unmodified indexer store the same data from this pruned node as from Flare's full node?
# Both nodes follow one regtest chain (made by make_chain.py on Flare's node, with enough data to fill a block file),
# ours is pruned past the blocks that created the spent outputs, then Flare's indexer image indexes each node into its
# own database and the two databases are compared row by row. Uses the repo's files as they are.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); repo=$(dirname "$here"); tmp=$here/tmp

FLARE_NODE=ghcr.io/flare-foundation/connected-chains-docker/dogecoind:v1.14.9@sha256:7314b6a42e626dbe125add01bf8aaff73935fb0373e60e0341013362f1dcd970
INDEXER=ghcr.io/flare-foundation/verifier-utxo-indexer:v1.1.2@sha256:87bf6348d24f1a673368f620a19460f59f0911430cffce860592cf12cfb978ff
POSTGRES=postgres:18@sha256:52e6ffd11fddd081ae63880b635b2a61c14008c17fc98cdc7ce5472265516dd0
HOST=172.17.0.1 OURS_PORT=28555 FLARE_PORT=28556 FLARE_P2P=28557
FIRST=1900   # the indexer starts after this block; make_chain.py spends outputs of old, pruned blocks above it

work=$tmp/repo
compose() { docker compose -p doge-light-test --project-directory "$work" -f "$work/docker-compose.yaml" "$@"; }
cleanup() {
  docker rm -fv dogelt-flare dogelt-ix-ours dogelt-ix-flare dogelt-db-ours dogelt-db-flare >/dev/null 2>&1 || true
  [ -f "$work/docker-compose.yaml" ] && compose down -v >/dev/null 2>&1 || true
  docker network rm dogelt >/dev/null 2>&1 || true
  docker volume rm dogelt-flare >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
finish() {
  local code=$?
  [ $code -eq 0 ] || { echo "== last lines of the light node's log"; compose logs --no-log-prefix --tail 15 2>/dev/null; } || true
  cleanup; exit $code
}
trap finish EXIT; cleanup
mkdir -p "$work"; cp -r "$repo"/{docker-compose.yaml,dogecoin.conf,.env.example,scripts,proxy} "$work"

echo "== nodes"
docker volume create dogelt-flare >/dev/null
docker run -d --name dogelt-flare -v dogelt-flare:/opt/dogecoin/.dogecoin/db -p $HOST:$FLARE_PORT:22555 -p $HOST:$FLARE_P2P:18444 --entrypoint /opt/dogecoin/bin/dogecoind \
  "$FLARE_NODE" -regtest -txindex=1 -server -datadir=/opt/dogecoin/.dogecoin/db -rpcport=22555 -port=18444 -rpcallowip=0.0.0.0/0 \
  -blockmaxsize=1000000 -blockmaxweight=4000000 -rpcuser=test -rpcpassword=test -printtoconsole >/dev/null
printf '\nconnect=%s:%s\n' $HOST $FLARE_P2P >> "$work/dogecoin.conf"
{ sed -e 's/^PRUNE_MB=.*/PRUNE_MB=1/' -e "s/^RPC_PORT=.*/RPC_PORT=$OURS_PORT/" "$repo/.env.example"; echo REGTEST=1; } > "$work/.env"
# The indexer logs in as it did at its previous node: user "admin", password "old-password".
sed -i "s/^INDEXER_RPC_AUTH=.*/INDEXER_RPC_AUTH='admin:00ff\$$(printf old-password | openssl dgst -sha256 -hmac 00ff | awk '{print $NF}')'/" "$work/.env"
"$work/scripts/setup.sh" >/dev/null
export COMPOSE_PROJECT_NAME=doge-light-test
if [ -n "${SEED:-}" ]; then export SEED_CMD="'$work/scripts/seed-from-full-node.sh' dogelt-flare && docker compose --project-directory '$work' up -d"
else compose up -d; fi
password=$(sed -n 's/^RPC_PASSWORD=//p' "$work/.env")

python3 "$here/make_chain.py" "http://test:test@$HOST:$FLARE_PORT" "http://indexer:$password@$HOST:$OURS_PORT" $FIRST | tee "$tmp/chain"

# dogecoind finds a spent transaction as long as it is in the memory cache. After a restart it has only the disk.
compose restart node
spent=$(sed -n 's/.*spent transaction: //p' "$tmp/chain")
cli() { compose exec -T node /opt/dogecoin/bin/dogecoin-cli -regtest -datadir=/opt/dogecoin/.dogecoin/db -rpcport=22555 -rpcuser=indexer -rpcpassword="$password" -rpcwait "$@"; }
if cli getrawtransaction "$spent" 1 >/dev/null 2>&1; then echo "FAIL: dogecoind alone still finds the spent transaction, so this test proves nothing"; exit 1; fi
echo "  dogecoind alone no longer finds the spent transaction $spent"

echo "== indexers"
docker network create dogelt >/dev/null
index() { # name, node port, user, password
  docker run -d --name "dogelt-db-$1" --network dogelt -e POSTGRES_DB=db -e POSTGRES_USER=db -e POSTGRES_PASSWORD=db "$POSTGRES" >/dev/null
  until docker exec "dogelt-db-$1" pg_isready -h 127.0.0.1 -U db -d db >/dev/null 2>&1; do sleep 1; done
  local env=(--network dogelt -e DJANGO_SETTINGS_MODULE=project.settings.remote -e SECRET_KEY=unused -e ALLOWED_HOST='*' -e CORS_ALLOWED_ORIGINS=https://172.17.0.1
    -e DB_NAME=db -e DB_USER=db -e DB_PASSWORD=db -e DB_HOST="dogelt-db-$1" -e DB_PORT=5432
    -e SOURCE_NAME=doge -e NODE_RPC_URL="http://$HOST:$2" -e AUTH_USERNAME="$3" -e AUTH_PASSWORD="$4"
    -e INITIAL_BLOCK_HEIGHT=$FIRST -e NUMBER_OF_BLOCK_CONFIRMATIONS=60 -e PRUNE_KEEP_DAYS=15 -e INDEXER_POLL_INTERVAL=2)
  docker run --rm "${env[@]}" "$INDEXER" django-management migrate >/dev/null
  docker run -d --name "dogelt-ix-$1" "${env[@]}" "$INDEXER" django-management block_indexing >/dev/null
}
index ours $OURS_PORT admin old-password & a=$!; index flare $FLARE_PORT test test & b=$!
wait $a && wait $b || { echo "FAIL: an indexer did not start"; exit 1; }

sql() { docker exec "dogelt-db-$1" psql -U db -d db -Atc "$2"; }
target=$(($(docker exec dogelt-flare /opt/dogecoin/bin/dogecoin-cli -regtest -rpcuser=test -rpcpassword=test -rpcport=22555 getblockcount) - 60))
for n in ours flare; do
  for _ in $(seq 90); do
    [ "$(sql $n 'select latest_indexed_height from utxo_indexer_tipsyncstate' 2>/dev/null)" = "$target" ] && continue 2
    sleep 1
  done
  echo "FAIL: the $n indexer did not reach block $target"; docker logs --tail 15 "dogelt-ix-$n"; exit 1
done

echo "== databases (blocks $((FIRST + 1))..$target)"
for t in utxoblock utxotransaction transactioninput transactioninputcoinbase transactionoutput; do
  for n in ours flare; do sql $n "select to_jsonb(t) - 'id' from utxo_indexer_$t t order by 1" > "$tmp/$n.$t"; done
  rows=$(wc -l < "$tmp/flare.$t")
  [ "$rows" -gt 0 ] && cmp -s "$tmp/ours.$t" "$tmp/flare.$t" || { echo "FAIL: $t differs"; diff "$tmp/ours.$t" "$tmp/flare.$t" | head -5; exit 1; }
  echo "  $t: $rows rows, identical"
done
echo "  spent output types: $(sql ours "select string_agg(distinct script_key_type, ', ') from utxo_indexer_transactioninput")"
echo "  restarts of the indexer on our node: $(docker inspect -f '{{.RestartCount}}' dogelt-ix-ours)"

echo "== scripts/check.sh"
"$work/scripts/check.sh"
echo "PASS"
