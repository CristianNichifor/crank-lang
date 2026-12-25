"""Counts the instructions of table_store and of compare.c for the same work, on Linux with perf and clang.

    python3 applications/table_store/bench/measure.py FOLDER [KEYS]

FOLDER is made and filled; it takes about 100 bytes for each of the KEYS (1,000,000)."""

import random
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def count(command, given, out):
    """The user-space instructions of a command, and what it wrote."""
    figures = out.with_suffix(".perf")
    with open(given, "rb") as source, open(out, "wb") as sink:
        subprocess.run(["perf", "stat", "-e", "instructions:u", "-x", ",", "-o", figures, *command], stdin=source, stdout=sink, check=True, cwd=out.parent)
    line = next(line for line in figures.read_text(encoding="utf-8").splitlines() if "instructions" in line)
    return int(line.split(",")[0]), out.read_bytes()


def main():
    folder = Path(sys.argv[1]).resolve()
    keys = int(sys.argv[2]) if len(sys.argv) > 2 else 1_000_000
    folder.mkdir(parents=True)
    names = [b"key%012d" % n for n in random.Random(1).sample(range(10 ** 12), keys)]
    puts, asked = folder / "puts", folder / "asked"
    puts.write_bytes(b"".join(b"put\titems\t%s\tvalue-%d\n" % (name, n) for n, name in enumerate(names)))
    random.Random(2).shuffle(names)
    asked.write_bytes(b"".join(name + b"\n" for name in names))
    subprocess.run([sys.executable, ROOT / "crank", "build", HERE.parent / "main.crk", "--release", "--target", "native", "-o", folder / "crank"], check=True)
    subprocess.run(["clang", "-O2", HERE / "compare.c", "-o", folder / "compare"], check=True)
    for memory in ("32", "8", "1"):
        stores = folder / "ours.db", folder / "c.db"  # beneath the working directory of both
        for store in stores: store.unlink(missing_ok=True)
        for words, given in ((["batch"], puts), (["lookup", "items"], asked), (["scan", "items"], asked)):
            ours, said = count([folder / "crank/program", "--memory", memory, stores[0].name, *words], given, folder / "ours.out")
            plain, wanted = count([folder / "compare", memory, stores[1].name, *words], given, folder / "c.out")
            if said != wanted: sys.exit(f"{words[0]}: the outputs differ")
            print(f"{words[0]:7} {memory:>2} MiB {ours:15,} {plain:15,} {ours / plain:5.2f}", flush=True)
        if stores[0].read_bytes() != stores[1].read_bytes(): sys.exit("the files differ")


if __name__ == "__main__":
    main()
