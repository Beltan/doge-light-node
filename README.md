# doge-light-node

A pruned Dogecoin node for Flare's FDC DOGE indexer (`verifier-utxo-indexer`), which runs against it unmodified.
It replaces a public RPC or the full node in `fdc-suite-deployment/nodes-mainnet/doge`.

| | Full node (Flare's setup) | This one |
|---|---|---|
| Blocks on disk | ~185 GB + transaction index | `PRUNE_MB`, 5 GB by default |
| UTXO set on disk | same | same |
| Dogecoin Core | Flare's image, v1.14.9 | the same image, plus a small proxy |

## How it works

For every input of a block the indexer needs the address and amount of the output being spent, which can be years old.
Dogecoin's `getblock` doesn't include them, so the indexer calls `getrawtransaction` on the old transaction. A normal
node can only answer that with its whole history and a transaction index.

dogecoind does keep the spent outputs next to each recent block, in `blocks/rev*.dat` (the "undo data"), but has no call
that returns them. `proxy/` fills that gap:

1. The indexer talks to the proxy, which passes every call to dogecoind and returns the answer unchanged.
2. When a `getblock <hash> 2` passes through, the proxy reads the outputs that block spent from the undo files.
   Each record is checked against dogecoind's own checksum.
3. `getrawtransaction` for those transactions is answered from that. dogecoind itself describes the scripts
   (`decodescript`), so types and addresses are exactly what it would have sent.

The answers contain only what the indexer reads: the txid and the spent outputs. Outputs that no recent block spent have
a `null` value, which the indexer's database refuses, so a mistake would stop the indexer instead of storing wrong data.
Don't use this as a general-purpose Dogecoin RPC.

The proxy is ~300 lines of Python without dependencies (`proxy/server.py`, `proxy/undo.py`). dogecoind's own port is not
published.

## Start

```bash
scripts/setup.sh        # creates .env and the RPC login
docker compose up -d
scripts/check.sh        # says READY when the indexer can use the node
```

The first sync downloads and validates the whole chain (~185 GB, kept pruned). Dogecoin has no snapshots like Bitcoin's.

**Replacing a full node on the same machine** needs no sync. Between `setup.sh` and `docker compose up -d` run
`scripts/seed-from-full-node.sh <docker volume of that node>`. It takes over that node's data while it keeps running,
without its transaction index. It needs free disk for the UTXO set and, for a while, the block index (~40 GB together).
The first start then takes ~20 minutes, in which dogecoind deletes the old block files and answers nothing.
Only finished block files are shared with the old node, as hard links; both nodes can be removed independently.

## Switch the indexer over

Only when `scripts/check.sh` says READY. The indexer crashes on a node that is behind its database, so leave it on the
current node until then.

1. In `fdc-suite-deployment/.env` set `DOGE_NODE_URL`, `DOGE_NODE_USERNAME` and `DOGE_NODE_PASSWORD` to the values
   `setup.sh` printed (the password is in this repo's `.env`).
2. Put the same three values in `verifiers/doge/indexer.env` (`NODE_RPC_URL`, `AUTH_USERNAME`, `AUTH_PASSWORD`) and
   `verifiers/doge/verifier.env` (`UNDERLYING_NODE_URL`, `_USER`, `_PASS`), by hand or with `./generate-config.sh`.
3. In `verifiers/doge/`: `docker compose up -d --no-deps indexer-indexer`.

To go back, restore the old values and repeat step 3.

## Settings

In `.env` (see `.env.example`): `PRUNE_MB`, `DBCACHE_MB`, and where the RPC is published. Everything fixed is in
`dogecoin.conf`.

- **`PRUNE_MB`** decides how long the indexer can be down and still catch up. A new indexer database starts 22.5 days
  back (32,400 blocks, ~1 GB at today's block sizes). dogecoind's minimum is 2200.
- **`RPC_BIND`** defaults to `172.17.0.1`, reachable from containers on the same machine only. For an indexer on another
  server use `0.0.0.0` and list that server in `ALLOW_FROM`; the proxy drops everyone else.
- **`INDEXER_RPC_AUTH`** takes the `rpcauth` value of the node this one replaces, so the indexer keeps its login.
- **`MEM_LIMIT`, `CPUS`**: set both on a shared host.

## Tests

`test/compat.sh` (docker, a few minutes, no mainnet data) syncs this node and Flare's full node with a transaction index
on one private chain, fills a block file so that pruning really deletes the old blocks, checks that dogecoind alone can
no longer find the spent transactions, runs Flare's indexer image against each, and requires the two databases to be
identical row by row. `SEED=1 test/compat.sh` does the same with a light node seeded from the running full node.
`test/test_undo.py` checks the undo file reader. `test/compare_nodes.py` compares this node with a full one over real
mainnet blocks.

## Updating

- **A new dogecoind image**: change it in `docker-compose.yaml` and in `test/compat.sh`, then run `test/compat.sh`. The
  undo format belongs to Dogecoin Core 1.14; a release based on a newer Bitcoin Core changes it.
- **A new indexer version**: change the image in `test/compat.sh` and `scripts/check.sh`, and run the test before
  upgrading, in case it starts calling something else.
