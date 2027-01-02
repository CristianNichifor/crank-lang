"""What the tests of applications/table_store share: the builds, the commands and a run of random changes."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import io
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from applications.table_store import oracle  # noqa: E402
from check_wasi import wasi_command  # noqa: E402
from test_dir_entries import NODE_OPENS_FOLDERS  # noqa: E402

APPLICATION = ROOT / "applications/table_store"
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
STEP_LIMIT = 200_000_000
# The memory of the program in the test of large files, in all.
LIMIT = 8 << 20
WASM = {backend: ("--target", "wasm", "--wasm-backend", backend) for backend in ("clang", "direct")}
BUILDS = {"native": ("--target", "native"), "limited": ("--target", "native", "--memory-limit", LIMIT),
          **WASM, **{f"{backend}-wasi": (*options, "--wasi") for backend, options in WASM.items()}}

# Each command with its status, its output and what it says about it.
LONG = "long " * 1000  # more than one page of a value
STEPS = (
    (("tables",), 2, "", "no such file or directory"),
    (("put", "fruit", "pear", "green"), 0, "", ""),
    (("put", "fruit", "apple", "red, sour"), 0, "", ""),
    (("put", "tree", "oak", LONG), 0, "", ""),
    (("get", "fruit", "apple"), 0, "red, sour\n", ""),
    (("get", "fruit", "plum"), 1, "", "no such key"),
    (("get", "stone", "plum"), 1, "", "no such key"),
    (("scan", "fruit"), 0, "apple\tred, sour\npear\tgreen\n", ""),
    (("batch",), 0, "", ""),
    (("scan", "fruit", "--from", "b", "--to", "d"), 0, "banana\t\ncherry\ta\tb\n", ""),
    (("scan", "fruit", "--limit", "1"), 0, "apple\tred, sour\n", ""),
    (("count", "fruit", "--from", "b"), 0, "3\n", ""),
    (("lookup", "fruit"), 1, "pear\tgreen\n", ""),
    (("tables",), 0, "fruit\t4\ntree\t1\n", ""),
    (("compact",), 0, "", ""),
    (("scan", "fruit"), 0, "apple\tred, sour\nbanana\t\ncherry\ta\tb\npear\tgreen\n", ""),
    (("get", "tree", "oak"), 0, LONG + "\n", ""),
    (("delete", "fruit", "pear"), 0, "", ""),
    (("delete", "fruit", "pear"), 1, "", "no such key"),
    (("drop", "tree"), 0, "", ""),
    (("drop", "tree"), 1, "", "no such table"),
    (("dump",), 0, "put\tfruit\tapple\tred, sour\nput\tfruit\tbanana\t\nput\tfruit\tcherry\ta\tb\n", ""),
    (("check",), 0, "tables in trees: 2\nkeys in trees: 5\nchanges in the log: 1\npages: 9\npages in trees: 5\n"
                    "pages of an unfinished change: 0\n", ""),
)
GIVEN = {"batch": b"put\tfruit\tbanana\t\nput\tfruit\tcherry\ta\tb", "lookup": b"pear\nplum\n"}
# The SHA-256 of the file that these commands leave. It changes only with the format of the file.
FILE = "a6c288bae460ffd069fd877a7dfae8b173b88b44774ccd3a5827a06168b57570"


def crank(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=ROOT, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=600)


class Interpreted:
    """The program in this process: `crank run` compiles it again for each command, which takes seconds."""

    def __init__(self):
        from crank_lang.frontend.modules import compile_path
        from crank_lang.ir.ir import lower_with_native_evidence
        _, checker, diagnostics, _ = compile_path(APPLICATION / "main.crk")
        assert not diagnostics, diagnostics
        checker.program_only = True  # as the command does
        self.program = lower_with_native_evidence(checker)

    def run(self, words, given, folder, *, stream_reader=None):
        from crank_lang.interpreter.runtime import Interpreter
        program, evidence = self.program
        output, said, source = [], io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.BytesIO(given)
        machine = Interpreter(program, lambda line: output.append(line.encode() + b"\n"), STEP_LIMIT, source.read, output.append, evidence)
        machine.stream_reader = stream_reader or source.read1
        machine.program_args = [str(word).encode() for word in words]
        with contextlib.chdir(folder), patch.object(sys, "stderr", said): result = machine.run()
        assert result.error is None, result
        return result.value, b"".join(output), said.buffer.getvalue()


class Store:
    """A test case with builds of the program and a folder for its file.

    A module takes one part of the ways to run the program, so that CI can run the parts on different shards."""
    WAYS = ()

    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        with ThreadPoolExecutor(2) as pool:
            for built in pool.map(lambda way: crank("build", APPLICATION / "main.crk", "--release", *BUILDS[way], "-o", cls.folder / way), cls.WAYS):
                assert built.returncode == 0, built.stderr

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.file = self.root / "t.db"

    def command(self, way, words):
        if way in ("native", "limited", "sanitized"): return [self.folder / way / PROGRAM, *words]
        if way == "interpreter": return [sys.executable, ROOT / "crank", "run", "--steps", STEP_LIMIT, APPLICATION / "main.crk", "--", *words]
        if way.endswith("-wasi"): return wasi_command(self.folder / way / "module.wasm", list(words), folder=self.root)
        return ["node", ROOT / "runtime/js/wasm-call.mjs", self.folder / way, "__run", *words]

    def run_store(self, *words, given=b"", way="native", options=()):
        """Status, output and what the program says about it."""
        run = subprocess.run([str(word) for word in self.command(way, (*options, "t.db", *words))], cwd=self.root, input=given,
                             capture_output=True, timeout=300)
        said = run.stderr.decode()
        # Node warns about node:wasi.
        if way not in ("native", "limited", "sanitized"):
            said = "".join(line for line in said.splitlines(True) if line.startswith("table_store: "))
        return run.returncode, run.stdout, said.removeprefix("table_store: ").rstrip("\n")

    @staticmethod
    def window_fixture():
        """A five-leaf tree that visits page 3 before page 2."""
        pages = [oracle.checkpoint(0, 0, 0)]
        for number, key in enumerate((b"a", b"c", b"b", b"d", b"e"), 1):
            body = oracle.tree_body([oracle.leaf_cell(key, b"v")])
            pages.append(oracle.seal(oracle.LEAF, number, 0, 1, body, count=1))
        children = [oracle.inner_cell(number, key)
                    for number, key in zip((1, 3, 2, 4, 5), (b"a", b"b", b"c", b"d", b"e"))]
        pages.append(oracle.seal(oracle.INNER, 6, 0, 1, oracle.tree_body(children), level=1, count=5))
        table = oracle.leaf_cell(b"t", struct.pack("<IIQ", 6, 1, 5))
        pages.append(oracle.seal(oracle.LEAF, 7, 0, 1, oracle.tree_body([table]), count=1))
        pages.append(oracle.checkpoint(8, 0, 1, 7, 0, 1))
        return pages

    def scan_window(self, way):
        pages = self.window_fixture()
        original = b"".join(pages)
        self.file.write_bytes(original)

        def scan(width, *bounds):
            return self.run_store("scan", "t", *bounds, way=way, options=("--scan-window", width))

        rows = oracle.scan(oracle.Reading(original).tables[b"t"])
        self.assertEqual(self.run_store("scan", "t", way=way), (0, rows, ""))
        self.assertEqual(scan("1"), (0, rows, "leaf window fills=5 fetched=5 used=5 wasted=0 retries=0"))
        self.assertEqual(scan("auto"), (0, rows, "leaf window fills=4 fetched=5 used=5 wasted=0 retries=0"))
        self.assertEqual(scan("4"), (0, rows, "leaf window fills=2 fetched=8 used=5 wasted=3 retries=0"))
        self.assertEqual(self.file.read_bytes(), original)
        pages[2] = bytes(oracle.PAGE)
        damaged = b"".join(pages)
        self.file.write_bytes(damaged)
        self.assertEqual(scan("4", "--limit", "2"),
                         (0, b"a\tv\nb\tv\n", "leaf window fills=1 fetched=4 used=2 wasted=2 retries=0"))
        failure = (2, b"", "page 2 is damaged: its checksum is wrong")
        self.assertEqual(scan("auto"), failure)
        self.assertEqual(scan("4"), failure)
        # Finding the exclusive upper bound still requests the leaf containing c.
        self.assertEqual(self.run_store("scan", "t", "--to", "c", way=way), failure)
        self.assertEqual(scan("4", "--to", "c"), failure)
        self.assertEqual(self.file.read_bytes(), damaged)

    def right(self, *words, **options):
        """The output of a command that has nothing to complain about."""
        status, output, said = self.run_store(*words, **options)
        self.assertEqual((status, said), (0, ""), words)
        return output

    def batch(self, model, changes, **options):
        self.right("batch", given=oracle.lines(changes), **options)
        for change in changes: oracle.apply(model, *change)

    def random_changes(self, random, count, keys, size=30):
        for _ in range(count):
            table, key = random.choice([b"a", b"ab", "é".encode()]), b"k%d" % random.randrange(keys)
            kind = random.random()
            if kind < 0.001: yield "drop", table
            elif kind < 0.4: yield "delete", table, key
            else: yield "put", table, key * random.choice([1, 1, 40]), random.randbytes(random.randrange(size)).hex().encode()

    def random_run(self, seed, way="native", rounds=8):
        chance, model = random.Random(seed), {}
        self.file.unlink(missing_ok=True)
        for _ in range(rounds):
            count = chance.choice([1, 40, 2000, 8000])
            self.batch(model, list(self.random_changes(chance, count, chance.choice([30, 3000]), chance.choice([10, 60, 1500 if count < 8000 else 60]))),
                       options=chance.choice([(), ("--memory", "1")]), way=way)
            if chance.random() < 0.2: self.right("compact", way=way)
            table = chance.choice([b"a", b"ab"])
            rows, start, end = model.get(table, {}), b"k%d" % chance.randrange(3000), b"k%d" % chance.randrange(3000)
            limit = chance.choice([1, 100, 10 ** 6])
            bounds = ("--from", start.decode(), "--to", end.decode(), "--limit", str(limit))
            self.assertEqual(self.right("scan", table.decode(), *bounds, way=way), oracle.scan(rows, start, end, limit))
            self.assertEqual(self.right("count", table.decode(), *bounds, way=way), b"%d\n" % len(oracle.between(rows, start, end, limit)))
            held = oracle.between(rows, limit=200)
            self.assertEqual(self.right("lookup", table.decode(), given=b"\n".join(held), way=way), oracle.scan(rows, b"", b"", 200))
            self.assertEqual(self.right("dump", way=way), oracle.dump(model))
        self.assertEqual(self.right("tables", way=way), b"".join(b"%s\t%d\n" % (name, len(model[name])) for name in sorted(model)))
        report = dict(line.split(": ") for line in self.right("check", way=way).decode().splitlines())
        reading = oracle.Reading(self.file.read_bytes())
        self.assertEqual(reading.tables, model)
        self.assertEqual((int(report["pages"]), int(report["pages in trees"])), (reading.end, reading.live))

    def every_command(self, *ways):
        """Each way gives the right answers, and a file of the same bytes, also between the modules."""
        interpreted = Interpreted() if "interpreter" in ways else None
        for way in ways:
            with self.subTest(way):
                if way in WASM and not NODE_OPENS_FOLDERS:
                    self.skipTest("descriptor-relative directory operations need the opt-in Node addon")
                self.file.unlink(missing_ok=True)
                for words, *expected in STEPS:
                    given = GIVEN.get(words[0], b"")
                    if way == "interpreter":
                        status, output, said = interpreted.run(("t.db", *words), given, self.root)
                        said = said.decode().removeprefix("table_store: ").rstrip("\n")
                    else: status, output, said = self.run_store(*words, given=given, way=way)
                    self.assertEqual([status, output.decode(), said], expected, words)
                self.assertEqual([path.name for path in self.root.iterdir()], ["t.db"])
                self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(), FILE)
