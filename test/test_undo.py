"""python3 test/test_undo.py: the undo file reader against files written as dogecoind writes them."""
import os
import sys
import tempfile
from hashlib import sha256

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "proxy"))
from undo import UndoFiles, amount

MAGIC = b"\xc0\xc0\xc0\xc0"


def record(previous: str, transactions: int, filler: int) -> bytes:
    spent = b"\x01" + b"\x00" + b"\x09" + b"\x00" + bytes([filler]) * 20  # one input: 1 coin to a public key hash
    data = bytes([transactions]) + spent * transactions
    return MAGIC + len(data).to_bytes(4, "little") + data + sha256(sha256(bytes.fromhex(previous)[::-1] + data).digest()).digest()


def block(n: int) -> str:
    return f"{n:064x}"


with tempfile.TemporaryDirectory() as folder:
    path = os.path.join(folder, "rev00000.dat")
    content = b"".join(record(block(i), 1 + i % 3, i) for i in range(10))
    with open(path, "wb") as f:
        f.write(content + bytes(5000))
    undo = UndoFiles(folder)
    for i in [*range(10), 3, 9, 0]:
        result = undo.spent_outputs(block(i), 1 + i % 3)
        assert result == [[(amount(9), b"\x76\xa9\x14" + bytes([i]) * 20 + b"\x88\xac")]] * (1 + i % 3), i

    # A new record is found in a file already read.
    with open(path, "r+b") as f:
        f.seek(len(content))
        f.write(record(block(10), 2, 10))
    assert len(undo.spent_outputs(block(10), 2)) == 2

    # After a crash dogecoind continues from record 5 with other blocks; what follows them is misaligned leftovers.
    start = sum(len(record(block(i), 1 + i % 3, i)) for i in range(5))
    with open(path, "r+b") as f:
        f.seek(start)
        f.write(record(block(20), 7, 20) + record(block(21), 1, 21))
    for reader in (undo, UndoFiles(folder)):
        assert len(reader.spent_outputs(block(20), 7)) == 7
        assert len(reader.spent_outputs(block(21), 1)) == 1
        assert len(reader.spent_outputs(block(4), 2)) == 2
    with open(path, "r+b") as f:
        f.seek(start + len(record(block(20), 7, 20)) + len(record(block(21), 1, 21)))
        f.write(record(block(22), 4, 22))
    for reader in (undo, UndoFiles(folder)):
        assert len(reader.spent_outputs(block(22), 4)) == 4
    try:
        undo.spent_outputs(block(99), 1)
        raise AssertionError("found a block that does not exist")
    except LookupError:
        pass
print("undo reader ok")
