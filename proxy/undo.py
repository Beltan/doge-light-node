"""Reads the outputs spent by a block from dogecoind's undo files (blocks/rev*.dat).

dogecoind writes one record per connected block, for its own use when a block is disconnected:
  4 bytes network magic, 4 bytes size, undo data, 32 bytes SHA256d(hash of the previous block + undo data)
The undo data lists, for every transaction but the coinbase and every input, the spent output (Dogecoin Core 1.14,
undo.h and compressor.h). The position of a block's record is only in dogecoind's locked database, so the files are
scanned and a record is recognised by its checksum, which covers the previous block's hash.
"""
import os
import re
import threading
from hashlib import sha256

P = 2**256 - 2**32 - 977  # secp256k1


class Reader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        chunk = self.data[self.pos:self.pos + n]
        if len(chunk) != n:
            raise ValueError("truncated undo data")
        self.pos += n
        return chunk

    def compact_size(self) -> int:
        n = self.take(1)[0]
        return n if n < 253 else int.from_bytes(self.take(1 << (n - 252)), "little")

    def varint(self) -> int:
        n = 0
        while True:
            byte = self.take(1)[0]
            n = n << 7 | byte & 0x7F
            if not byte & 0x80:
                return n
            n += 1


def amount(x: int) -> int:
    if x == 0:
        return 0
    x, e = divmod(x - 1, 10)
    if e < 9:
        x, d = divmod(x, 9)
        return (x * 10 + d + 1) * 10**e
    return (x + 1) * 10**9


def script(r: Reader) -> bytes:
    kind = r.varint()
    if kind == 0:
        return b"\x76\xa9\x14" + r.take(20) + b"\x88\xac"
    if kind == 1:
        return b"\xa9\x14" + r.take(20) + b"\x87"
    if kind in (2, 3):
        return bytes([33, kind]) + r.take(32) + b"\xac"
    if kind in (4, 5):  # an uncompressed public key stored as x and the parity of y
        x = r.take(32)
        y = pow(pow(int.from_bytes(x, "big"), 3, P) + 7, (P + 1) // 4, P)
        if y & 1 != kind & 1:
            y = P - y
        return b"\x41\x04" + x + y.to_bytes(32, "big") + b"\xac"
    return r.take(kind - 6)


def parse(data: bytes) -> list[list[tuple[int, bytes]]]:
    """(value in koinu, script) of every input, per non-coinbase transaction."""
    r = Reader(data)
    transactions = []
    for _ in range(r.compact_size()):
        spent = []
        for _ in range(r.compact_size()):
            if r.varint() > 1:  # height * 2 + coinbase, followed by the version if there is a height
                r.varint()
            value = amount(r.varint())
            spent.append((value, script(r)))
        transactions.append(spent)
    if r.pos != len(data):
        raise ValueError("trailing undo data")
    return transactions


class UndoFiles:
    def __init__(self, blocks_dir: str):
        self.dir = blocks_dir
        self.lock = threading.Lock()
        self.files: dict[str, list] = {}  # name -> [offset of the next record, (offset, size, tx count) of each, magic]
        self.last = ("", 0)

    def spent_outputs(self, previous_hash: str, tx_count: int) -> list[list[tuple[int, bytes]]]:
        """previous_hash: of the block's parent. tx_count: without the coinbase."""
        salt = bytes.fromhex(previous_hash)[::-1]
        with self.lock:
            self._scan()
            data = self._find(salt, tx_count)
            if data is None:
                # After a crash dogecoind writes again from an earlier position, over records already seen here.
                self.files.clear()
                self._scan()
                data = self._find(salt, tx_count)
        if data is None:
            raise LookupError(f"no undo data for the block after {previous_hash} (pruned?)")
        return parse(data)

    def _scan(self) -> None:
        names = sorted(n for n in os.listdir(self.dir) if re.fullmatch(r"rev\d+\.dat", n))
        for gone in self.files.keys() - set(names):
            del self.files[gone]
        for name in names:
            # Any file can still grow: blocks are connected in another order than they were downloaded.
            entry = self.files.setdefault(name, [0, [], b""])
            try:
                with open(os.path.join(self.dir, name), "rb") as f:
                    size = os.fstat(f.fileno()).st_size
                    while True:
                        f.seek(entry[0])
                        head = f.read(17)
                        if len(head) < 17:
                            break
                        if entry[0] == 0 and head[:4] != b"\0\0\0\0":
                            entry[2] = head[:4]
                        # After the last record come preallocated zeros, or leftovers of an earlier run.
                        if head[:4] != entry[2]:
                            break
                        length = int.from_bytes(head[4:8], "little")
                        if entry[0] + 8 + length + 32 > size:
                            break
                        entry[1].append((entry[0] + 8, length, Reader(head[8:]).compact_size()))
                        entry[0] += 8 + length + 32
            except FileNotFoundError:  # pruned meanwhile
                del self.files[name]

    def _find(self, salt: bytes, tx_count: int) -> bytes | None:
        # Blocks are asked for in order, so start at the record after the last hit.
        names = sorted(self.files)
        at = names.index(self.last[0]) if self.last[0] in self.files else 0
        for i, name in enumerate(names[at:] + names[:at]):
            records = self.files[name][1]
            start = self.last[1] + 1 if i == 0 and name == self.last[0] else 0
            try:
                with open(os.path.join(self.dir, name), "rb") as f:
                    for index in [*range(start, len(records)), *range(start)]:
                        offset, length, count = records[index]
                        if count != tx_count:
                            continue
                        f.seek(offset)
                        data, checksum = f.read(length), f.read(32)
                        if sha256(sha256(salt + data).digest()).digest() == checksum:
                            self.last = (name, index)
                            return data
            except FileNotFoundError:
                continue
        return None
