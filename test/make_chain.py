"""Builds the test chain on the full node and waits for the light node to follow it (standard library only)."""
import json
import os
import subprocess
import sys
import time
from base64 import b64encode
from hashlib import sha256
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

FULL, LIGHT, FIRST = sys.argv[1], sys.argv[2], int(sys.argv[3])


def rpc(url, method, *params):
    u = urlsplit(url)
    login = b64encode(f"{u.username}:{u.password}".encode()).decode()
    body = json.dumps({"id": 1, "method": method, "params": params}).encode()
    try:
        with urlopen(Request(f"http://{u.hostname}:{u.port}", body, {"Authorization": f"Basic {login}"}), timeout=120) as r:
            return json.load(r)["result"]
    except HTTPError as e:
        raise RuntimeError(f"{method}: {e.code} {e.read().decode()[:300]}") from None


def wait(what, ready, seconds=240):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if ready():
                return
        except (OSError, RuntimeError):
            pass
        time.sleep(0.5)
    sys.exit(f"FAIL: timed out waiting for {what}")


# Public regtest keys (private keys 1 and 2).
def wif(key, compressed):
    data = bytes([239]) + key.to_bytes(32, "big") + (b"\x01" if compressed else b"")
    data += sha256(sha256(data).digest()).digest()[:4]
    number, text = int.from_bytes(data, "big"), ""
    while number:
        number, i = divmod(number, 58)
        text = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"[i] + text
    return text


X1 = "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
Y1 = "483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8"
P1, P2, U1 = "02" + X1, "02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5", "04" + X1 + Y1
KEYS = [wif(1, True), wif(2, True), wif(1, False)]
H1 = "751e76e8199196d454941c45d1b3a323f1433bd6"
ADDRESS = "mrCDrCybB6J1vRfbwM5hemdJz73FwDBC8r"
COIN = 10**8
REFERENCE = "6a20" + "464250526641000100000000000000000000000000000000000000000000abcd"  # a Flare payment reference


def size(n):
    return bytes([n]) if n < 253 else b"\xfd" + n.to_bytes(2, "little") if n < 65536 else b"\xfe" + n.to_bytes(4, "little")


def send(coins, outputs):
    """coins: (txid, n, script, redeem script); outputs: (koinu, script). Signs, sends and returns the txid."""
    raw = (1).to_bytes(4, "little") + size(len(coins))
    for txid, n, script, _ in coins:
        unlock = b"\x51" if script == "" else b""  # an empty script needs any true value
        raw += bytes.fromhex(txid)[::-1] + n.to_bytes(4, "little") + size(len(unlock)) + unlock + b"\xff\xff\xff\xff"
    raw += size(len(outputs))
    for value, script in outputs:
        script = bytes.fromhex(script)
        raw += value.to_bytes(8, "little") + size(len(script)) + script
    raw += bytes(4)
    previous = [{"txid": t, "vout": n, "scriptPubKey": s, **({"redeemScript": r} if r else {})}
                for t, n, s, r in coins if s]  # an empty script is not accepted here, the node looks it up
    signed = rpc(FULL, "signrawtransaction", raw.hex(), previous, KEYS)
    return rpc(FULL, "sendrawtransaction", signed["hex"], True)


def mine(n=1):
    return rpc(FULL, "generatetoaddress", n, ADDRESS)


wait("the full node", lambda: rpc(FULL, "getblockcount") == 0)
SEED = os.environ.get("SEED_CMD")  # starts the light node from the full node's data, instead of syncing from zero
if not SEED:
    wait("the light node", lambda: rpc(LIGHT, "getblockcount") == 0)

rewards = []
for start in (0, 100):
    rewards += [rpc(FULL, "getblock", h, 2)["tx"][0] for h in mine(100)]
mine(61)
rewards = [(t["txid"], 0, t["vout"][0]["scriptPubKey"]["hex"], None, round(t["vout"][0]["value"] * COIN)) for t in rewards]


def reward():
    *coin, value = rewards.pop(0)
    return tuple(coin), value


two_of_two = f"5221{P1}21{P2}52ae"
redeem_address = rpc(FULL, "decodescript", two_of_two)["p2sh"]
p2sh = rpc(FULL, "validateaddress", redeem_address)["scriptPubKey"]
KINDS = {"pubkeyhash": (f"76a914{H1}88ac", None), "scripthash": (p2sh, two_of_two), "pubkey": (f"21{P1}ac", None),
         "uncompressed pubkey": (f"41{U1}ac", None), "multisig": (f"5121{P1}21{P2}52ae", None), "op_true": ("51", None),
         "empty": ("", None)}

# Old outputs of every type, each in its own transaction, plus one transaction of which only output 2 gets spent.
old = []
for _ in range(2):
    for script, redeem in KINDS.values():
        coin, value = reward()
        value -= COIN
        old.append(((send([coin], [(value, script)]), 0, script, redeem), value))
coin, value = reward()
share = (value - COIN) // 4
partly = (send([coin], [(share, KINDS["pubkeyhash"][0])] * 4), 2, KINDS["pubkeyhash"][0], None)
mine()

# Block files hold 128 MiB and are pruned as a whole: fill one.
junk = [(0, "6a4d" + (9000).to_bytes(2, "little").hex() + os.urandom(9000).hex()) for _ in range(100)]
for _ in range(150):
    coin, value = reward()
    send([coin], [(value - 100 * COIN, KINDS["pubkeyhash"][0]), *junk])
    mine()
filled = rpc(FULL, "getblockcount")
for start in range(filled, FIRST, 200):
    mine(min(200, FIRST - start))

pay = KINDS["pubkeyhash"][0]
count = len(KINDS)
for i, (coin, value) in enumerate(old[:count]):  # one transaction per type, with a payment reference
    send([coin], [(value - 3 * COIN - 12345678 - i, pay), (0, REFERENCE), (COIN, p2sh)])
mine()
send([c for c, _ in old[count:]], [(sum(v for _, v in old[count:]) - 5 * COIN, pay), (0, REFERENCE)])  # all types at once
send([partly], [(share - COIN, p2sh)])
mine()
coin, value = reward()  # an output created and spent in the same block
parent = send([coin], [(value - COIN, pay), (1, pay)])
send([(parent, 0, pay, None)], [(value - 2 * COIN, KINDS["pubkey"][0])])
mine()
assert rpc(FULL, "getmempoolinfo")["size"] == 0
if SEED:
    # dogecoind writes its index hourly and at shutdown; a restart makes it write the chain built so far.
    subprocess.run("docker restart -t 60 dogelt-flare >/dev/null", shell=True, check=True)
    wait("the full node after its restart", lambda: rpc(FULL, "getblockcount") > FIRST)
    output = subprocess.run(SEED, shell=True, check=True, stdout=subprocess.PIPE, text=True).stdout
    kept = int(output.split("done: ")[1].split()[0])
    if kept <= FIRST:
        sys.exit(f"FAIL: only {kept} index entries were taken over")
    print(f"  seeding took over {kept} index entries")
    wait("the seeded light node", lambda: rpc(LIGHT, "getblockcount") >= FIRST)
    print(f"  seeded light node started at block {rpc(LIGHT, 'getblockcount')} of {rpc(FULL, 'getblockcount')}")
mine(65)

tip = rpc(FULL, "getbestblockhash")
wait("the light node to sync", lambda: rpc(LIGHT, "getbestblockhash") == tip)
rpc(LIGHT, "pruneblockchain", filled + 100)
try:
    rpc(LIGHT, "getblock", rpc(LIGHT, "getblockhash", 1), 2)
    sys.exit("FAIL: block 1 was not pruned")
except RuntimeError as e:
    assert "pruned data" in str(e), e
print(f"  chain of {rpc(FULL, 'getblockcount')} blocks; the light node deleted the old block file (blocks up to ~{filled})")
print(f"  spent transaction: {old[0][0][0]}")
