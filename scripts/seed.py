"""Takes over the data of a running dogecoind that has a transaction index (see seed-from-full-node.sh).

- The databases are captured as hard links to their table files plus copies of their logs, and taken again if one changed
  meanwhile. LevelDB never modifies a table file, so this equals the state after a power cut, which dogecoind recovers
  from. They are then really copied: a database must not be opened on files it shares with another one.
- The transaction index is left out and its flag cleared, because dogecoind refuses to prune with it.
- Old block files are finished and only ever deleted, so they stay hard links. The newest ones are copied.
"""
import os
import shutil
import sys
import time

import plyvel

SOURCE, TARGET, MBPS = sys.argv[1], sys.argv[2], int(sys.argv[3])
COPIED_BLOCK_FILES = 15
OWNER = 65532  # the user in Flare's image


def copy(source: str, target: str) -> None:
    """At most MBPS, to leave the disk usable for others."""
    with open(source, "rb") as a, open(target, "xb") as b:
        while chunk := a.read(16 << 20):
            started = time.monotonic()
            b.write(chunk)
            b.flush()
            os.fsync(b.fileno())
            time.sleep(max(0, len(chunk) / (MBPS * 1e6) - (time.monotonic() - started)))


def capture(database: str, stage: str) -> None:
    def state():
        with open(os.path.join(database, "CURRENT")) as f:
            manifest = f.read().strip()
        return manifest, os.stat(os.path.join(database, manifest)).st_size

    for _ in range(100):
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage)
        try:
            before = state()
            for name in os.listdir(database):
                if name.endswith((".ldb", ".sst")):
                    os.link(os.path.join(database, name), os.path.join(stage, name))
            for name in os.listdir(database):
                if name == "CURRENT" or name.startswith("MANIFEST-") or name.endswith(".log"):
                    shutil.copyfile(os.path.join(database, name), os.path.join(stage, name))
            if state() == before:
                return
        except FileNotFoundError:
            pass
        time.sleep(0.2)
    sys.exit(f"{database} never stood still")


def copy_database(stage: str, target: str) -> None:
    os.makedirs(target)
    for name in os.listdir(stage):
        copy(os.path.join(stage, name), os.path.join(target, name))
    shutil.rmtree(stage)


if os.path.exists(os.path.join(TARGET, "chainstate")):
    sys.exit("the light node already has data: remove its volume first (docker compose down -v)")
os.makedirs(os.path.join(TARGET, "blocks"), exist_ok=True)
at = lambda *path: os.path.join(TARGET, *path)

# In this order: dogecoind writes blocks, then the index, then the chainstate, so each step knows all the former ones.
capture(os.path.join(SOURCE, "chainstate"), at("stage-chainstate"))
capture(os.path.join(SOURCE, "blocks", "index"), at("stage-index"))
files = sorted(n for n in os.listdir(os.path.join(SOURCE, "blocks")) if n.startswith(("blk", "rev")) and n.endswith(".dat"))
first_copied = max(int(n[3:8]) for n in files) - COPIED_BLOCK_FILES + 1
for name in files:
    if int(name[3:8]) < first_copied:
        os.link(os.path.join(SOURCE, "blocks", name), at("blocks", name))
    else:
        copy(os.path.join(SOURCE, "blocks", name), at("blocks", name))
print(f"block files: {len(files)}")

copy_database(at("stage-chainstate"), at("chainstate.partial"))
print("UTXO set copied")
copy_database(at("stage-index"), at("index-with-transactions"))
print("block index copied, removing the transaction index")

# No compression: dogecoind is built without it.
old = plyvel.DB(at("index-with-transactions"), compression=None)
new = plyvel.DB(at("blocks", "index"), create_if_missing=True, compression=None, bloom_filter_bits=10)
count = 0
for part in (old.iterator(stop=b"t"), old.iterator(start=b"u")):  # b"t" + txid are the transactions
    batch = new.write_batch()
    for key, value in part:
        batch.put(key, value)
        count += 1
        if count % 20_000 == 0:
            batch.write()
            batch = new.write_batch()
    batch.write()
new.put(b"F\x07txindex", b"0", sync=True)
new.close()
old.close()
shutil.rmtree(at("index-with-transactions"))
for folder, _, names in os.walk(TARGET):
    os.chown(folder, OWNER, OWNER)
    for name in names:  # hard links already have this owner; changing it would change the old node's file too
        if os.stat(path := os.path.join(folder, name)).st_uid != OWNER:
            os.chown(path, OWNER, OWNER)
        if not name.endswith(".dat"):
            os.chmod(path, 0o600)
os.rename(at("chainstate.partial"), at("chainstate"))
print(f"done: {count} index entries kept")
