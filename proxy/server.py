"""A JSON-RPC proxy that lets a pruned dogecoind without a transaction index serve Flare's DOGE indexer.

The indexer reads a block with `getblock <hash> 2`, then asks `getrawtransaction <txid> true` for the transactions whose
outputs the block spends. Those can be years old, so dogecoind needs its whole history to answer. But it also keeps the
spent outputs themselves next to each block. This proxy forwards every call unchanged, remembers the outputs spent by
the blocks that pass through, and answers getrawtransaction from them.
"""
import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import sys
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from undo import UndoFiles

NODE = os.environ.get("NODE_ADDRESS", "node:22555")
LISTEN = int(os.environ.get("LISTEN_PORT", "22555"))
KEEP_BLOCKS = 100  # blocks whose spent outputs are remembered
MAX_BODY = 1_000_000  # bytes; the indexer's calls have ~150
MAX_CONNECTIONS = 64
# Who may connect: private addresses (docker, LAN) and the ones in ALLOW_FROM, e.g. "203.0.113.7,198.51.100.0/24".
ALLOWED = [ipaddress.ip_network(n.strip()) for n in
           ("127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16," + os.environ.get("ALLOW_FROM", "")).split(",") if n.strip()]

log = logging.getLogger("proxy")


class NodeError(Exception):
    def __init__(self, status: int, body: bytes):
        self.status, self.body = status, body


class Proxy:
    def __init__(self, undo: UndoFiles):
        self.undo = undo
        self.lock = threading.Lock()
        self.blocks: OrderedDict[str, dict] = OrderedDict()  # block hash -> {txid: {n: (value, script hex)}}
        self.scripts: OrderedDict[str, dict] = OrderedDict()  # script hex -> scriptPubKey as dogecoind prints it
        self.accepted: set[bytes] = set()  # hashes of logins the node has accepted
        self.local = threading.local()

    def forward(self, body: bytes, login: str | None) -> tuple[int, bytes]:
        headers = {"Content-Type": "application/json"}
        if login:
            headers["Authorization"] = login
        for attempt in (1, 2):  # dogecoind closes idle connections
            connection = getattr(self.local, "connection", None)
            fresh = connection is None
            if fresh:
                connection = self.local.connection = http.client.HTTPConnection(NODE, timeout=120)
            try:
                connection.request("POST", "/", body, headers)
                response = connection.getresponse()
                answer = response.read()
                break
            except (OSError, http.client.HTTPException):
                connection.close()
                self.local.connection = None
                if fresh or attempt == 2:
                    raise
        if response.status not in (401, 403) and login:
            self.accepted.add(hashlib.sha256(login.encode()).digest())
        return response.status, answer

    def call_many(self, calls: list[tuple[str, list]], login: str | None) -> list:
        if not calls:
            return []
        body = json.dumps([{"id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
        status, answer = self.forward(body, login)
        if status != 200:
            raise NodeError(status, answer)
        results = {r["id"]: r for r in json.loads(answer)}
        for r in results.values():
            if r["error"]:
                raise NodeError(500, json.dumps(r).encode())
        return [results[i]["result"] for i in range(len(calls))]

    def handle(self, body: bytes, login: str | None) -> tuple[int, bytes]:
        try:
            request = json.loads(body)
            method, params = request.get("method"), request.get("params") or []
        except (ValueError, AttributeError):  # malformed or a batch: the node's business
            return self.forward(body, login)

        if method == "getrawtransaction" and len(params) > 1 and params[1] and isinstance(params[0], str):
            if login is None or hashlib.sha256(login.encode()).digest() not in self.accepted:
                status, answer = self.forward(b'{"id":0,"method":"getblockcount","params":[]}', login)
                if status != 200:
                    return status, answer
            if result := self.transaction(params[0].lower()):
                return 200, b'{"result":%s,"error":null,"id":%s}\n' % (result, json.dumps(request.get("id")).encode())
            return self.forward(body, login)

        status, answer = self.forward(body, login)
        if status == 200 and method == "getblock" and len(params) > 1 and params[1] == 2 and params[1] is not True:
            self.remember(json.loads(answer)["result"], login)
        return status, answer

    def remember(self, block: dict, login: str | None) -> None:
        with self.lock:
            if block["hash"] in self.blocks:
                self.blocks.move_to_end(block["hash"])
                return
        spending = block["tx"][1:]
        outputs: dict[str, dict] = {}
        if spending:
            spent = self.undo.spent_outputs(block["previousblockhash"], len(spending))
            for tx, values in zip(spending, spent, strict=True):
                for vin, (value, script) in zip(tx["vin"], values, strict=True):
                    outputs.setdefault(vin["txid"], {})[vin["vout"]] = (value, script.hex())
            # dogecoind itself describes the scripts, so type, asm and addresses are exactly what it would have sent.
            scripts = {script for out in outputs.values() for _, script in out.values()}
            unknown = [s for s in scripts if s not in self.scripts]
            for start in range(0, len(unknown), 500):
                part = unknown[start:start + 500]
                for script, decoded in zip(part, self.call_many([("decodescript", [s]) for s in part], login)):
                    decoded.pop("p2sh", None)
                    self.scripts[script] = {"hex": script, **decoded}
        with self.lock:
            self.blocks[block["hash"]] = outputs
            while len(self.blocks) > KEEP_BLOCKS:
                self.blocks.popitem(last=False)
            if len(self.scripts) > 200_000:
                used = {s for b in self.blocks.values() for out in b.values() for _, s in out.values()}
                self.scripts = OrderedDict((s, d) for s, d in self.scripts.items() if s in used)

    def transaction(self, txid: str) -> bytes | None:
        with self.lock:
            known: dict[int, tuple[int, str]] = {}
            for outputs in self.blocks.values():
                known.update(outputs.get(txid, {}))
            if not known:
                return None
            vout = []
            for n in range(max(known) + 1):
                if n in known:
                    value, script = known[n]
                    # Written by hand: dogecoind prints 8 decimals and the indexer stores the digits as text.
                    number, spk = f"{value // 10**8}.{value % 10**8:08d}", self.scripts[script]
                else:
                    # An output nobody asked about. The null value makes the indexer's database refuse it if it
                    # were ever used, instead of storing something wrong.
                    number, spk = "null", {"asm": "", "hex": "", "type": "unknown-to-light-node"}
                vout.append(f'{{"value":{number},"n":{n},"scriptPubKey":{json.dumps(spk)}}}')
        return f'{{"txid":"{txid}","vin":[],"vout":[{",".join(vout)}]}}'.encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120  # seconds a connection may stay silent
    disable_nagle_algorithm = True  # otherwise every answer waits 40 ms for an acknowledgement of its headers
    proxy: Proxy

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > MAX_BODY:
            self.close_connection = True
            self.send_error(413)
            return
        body = self.rfile.read(int(length))
        try:
            status, answer = self.proxy.handle(body, self.headers.get("Authorization"))
        except NodeError as e:
            status, answer = e.status, e.body
        except (OSError, http.client.HTTPException) as e:
            status, answer = 502, self.error(f"dogecoind does not answer: {type(e).__name__}")
        except Exception as e:
            log.exception("request failed")
            status, answer = 500, self.error(f"light node proxy: {e}")
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="jsonrpc"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    @staticmethod
    def error(message: str) -> bytes:
        return json.dumps({"result": None, "error": {"code": -1, "message": message}, "id": None}).encode()

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def verify_request(self, request, client_address):
        address = ipaddress.ip_address(client_address[0])
        return any(address in network for network in ALLOWED)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        log.debug("connection from %s failed", client_address, exc_info=True)  # clients that hang up


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if sys.argv[1:] == ["health"]:  # container health check: the node answers through the proxy
        login = base64.b64encode(f"{os.environ['RPC_USER']}:{os.environ['RPC_PASSWORD']}".encode()).decode()
        c = http.client.HTTPConnection("127.0.0.1", LISTEN, timeout=20)
        c.request("POST", "/", '{"id":0,"method":"getblockcount","params":[]}', {"Authorization": f"Basic {login}"})
        sys.exit(c.getresponse().status != 200)
    Handler.proxy = Proxy(UndoFiles(os.environ.get("BLOCKS_DIR", "/node/blocks")))
    log.info("listening on %s, forwarding to %s", LISTEN, NODE)
    Server(("0.0.0.0", LISTEN), Handler).serve_forever()
