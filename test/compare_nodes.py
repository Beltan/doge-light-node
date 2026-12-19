"""Compares this light node with a full node that has a transaction index, over real blocks, with the indexer's own calls.

    python3 test/compare_nodes.py <full node host:port> <light node host:port> [newest blocks] [older blocks]   < login

The login, user:password on stdin, has to work on both. Every block and every output it spends must be the same.
"""
import base64
import http.client
import json
import random
import sys
import time

full, light = sys.argv[1:3]
newest, older = (int(a) for a in (sys.argv[3:] + ["300", "300"][len(sys.argv) - 3:]))
login = "Basic " + base64.b64encode(sys.stdin.read().strip().encode()).decode()
connections = {}


def rpc(node, method, *params):
    body = json.dumps({"id": 0, "method": method, "params": params})
    for attempt in (1, 2):
        try:
            c = connections.setdefault(node, http.client.HTTPConnection(node, timeout=120))
            c.request("POST", "/", body, {"Authorization": login, "Content-Type": "application/json"})
            response = c.getresponse()
            data = response.read()
            break
        except (OSError, http.client.HTTPException):
            connections.pop(node).close()
            if attempt == 2:
                raise
    if response.status == 401:
        sys.exit(f"{node} refused the login")
    answer = json.loads(data, parse_float=str)  # the digits as sent: the indexer stores them as text
    if answer["error"]:
        raise RuntimeError(f"{node} {method}: {answer['error']}")
    return answer["result"]


tip = min(rpc(full, "getblockcount"), rpc(light, "getblockcount")) - 5
info = rpc(light, "getblockchaininfo")
print(f"full {rpc(full, 'getblockcount')}, light {rpc(light, 'getblockcount')}, kept from block {info.get('pruneheight')}", flush=True)
first = max(info.get("pruneheight") or 1, tip - 100_000) + 1
heights = list(range(max(first, tip - newest + 1), tip + 1))
heights += sorted(random.sample(range(first, heights[0]), min(older, heights[0] - first)))
transactions = inputs = different = 0
slowest = 0.0
for height in heights:
    block_hash = rpc(full, "getblockhash", height)
    assert block_hash == rpc(light, "getblockhash", height), f"other chain at {height}"
    started = time.monotonic()
    b = rpc(light, "getblock", block_hash, 2)
    slowest = max(slowest, time.monotonic() - started)
    a = rpc(full, "getblock", block_hash, 2)
    for block in (a, b):
        block.pop("confirmations", None)
        block.pop("nextblockhash", None)
    different += a != b
    transactions += len(a["tx"])
    for tx in a["tx"][1:]:
        for vin in tx["vin"]:
            n = vin["vout"]
            old, new = (rpc(node, "getrawtransaction", vin["txid"], True)["vout"][n] for node in (full, light))
            inputs += 1
            if old != new:
                different += 1
                print(f"different: block {height}, {vin['txid']}:{n}\n  {old}\n  {new}")
print(f"{len(heights)} blocks from {min(heights)} to {max(heights)}, {transactions} transactions, {inputs} spent outputs: "
      f"{different} differences; slowest getblock {slowest:.2f} s")
sys.exit(different > 0)
