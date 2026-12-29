"""applications/gzip_tool agrees with Python's gzip and zlib in both directions."""
import filecmp
import gzip
from pathlib import Path
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_wasi import wasi_command  # noqa: E402
from stop_at_write import build_stopper, stopping  # noqa: E402

APPLICATION = ROOT / "applications/gzip_tool"
BACKENDS = ("clang", "direct")
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
PIECE, BLOCK = 65536, 65535
# What a damaged file ends in, always with the byte where it shows.
DAMAGE = re.compile(rb"gzip_tool: -: byte (\d+): (the data ends too early|not in gzip format|unknown compression method|"
                    rb"unknown flags in the header|the checksum of the header is wrong|unknown kind of block|"
                    rb"the two lengths of a stored block disagree|too many codes|the code lengths make no code|"
                    rb"a code that stands for nothing|a distance reaches before the start|"
                    rb"the checksum of the content is wrong|the size of the content is wrong|"
                    rb"the content is larger than the limit)\r?\n")


def crank(*arguments, cwd=ROOT):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=600)


def words(rng, size):
    known = [bytes(rng.choices(b"etaoinshrdlu", k=rng.randint(1, 9))) for _ in range(300)]
    out = bytearray()
    while len(out) < size: out += rng.choice(known) + b" "
    return bytes(out[:size])


def contents():
    rng = random.Random(1951)
    yield "empty", b""
    yield "one byte", b"x"
    yield "same", b"a" * 200_000
    yield "period 3", b"abc" * 50_000
    yield "far", (part := rng.randbytes(32_768)) + part + part[1:]
    yield "random", rng.randbytes(150_000)
    yield "words", words(rng, 300_000)
    yield "mixed", b"".join(f(rng) for _ in range(12) for f in (lambda r: r.randbytes(r.randint(0, 9000)), lambda r: words(r, r.randint(0, 20_000)),
                                                               lambda r: bytes(r.randint(0, 40_000))))
    yield "two symbols", bytes(rng.choices(b"ab", k=70_000))
    # Counts that grow like Fibonacci numbers want codes longer than 15 bits.
    counts = [1, 1]
    while len(counts) < 22: counts.append(counts[-1] + counts[-2])
    skewed = [symbol for symbol, count in enumerate(counts) for _ in range(count)]
    rng.shuffle(skewed)
    yield "skewed", bytes(skewed)
    for size in (PIECE - 1, PIECE, PIECE + 1, 2 * BLOCK - 1, 2 * BLOCK, 2 * BLOCK + 1): yield f"size {size}", words(rng, size)


def member(content, level=6, strategy=zlib.Z_DEFAULT_STRATEGY, flags=0, extra=b"", name=b"", comment=b"", flush=0):
    """A gzip member with all that its header may have; flush puts an empty block after that many bytes."""
    head = struct.pack("<BBBBIBB", 31, 139, 8, flags, 12345, 0, 3)
    if flags & 4: head += struct.pack("<H", len(extra)) + extra
    if flags & 8: head += name + b"\0"
    if flags & 16: head += comment + b"\0"
    if flags & 2: head += struct.pack("<H", zlib.crc32(head) & 0xFFFF)
    packer = zlib.compressobj(level, zlib.DEFLATED, -15, 9, strategy)
    if flush: body = b"".join(packer.compress(content[at:at + flush]) + packer.flush(zlib.Z_SYNC_FLUSH) for at in range(0, len(content), flush))
    else: body = packer.compress(content)
    return head + body + packer.flush() + struct.pack("<II", zlib.crc32(content), len(content) & 0xFFFFFFFF)


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class GzipToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        built = crank("build", APPLICATION / "main.crk", "--release", "--target", "native", "-o", cls.folder / "native")
        assert built.returncode == 0, built.stderr

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def tool(self, *arguments, given=b""):
        run = subprocess.run([str(self.folder / "native" / PROGRAM), *map(str, arguments)], input=given, cwd=self.root,
                             capture_output=True, timeout=120)
        return run.returncode, run.stdout, run.stderr

    def refused(self, data, *options):
        """The place where the tool finds data damaged."""
        status, out, errors = self.tool("expand", *options, given=data)
        found = DAMAGE.fullmatch(errors)
        self.assertTrue(status == 1 and found, (status, errors))
        self.assertLessEqual(int(found[1]), len(data))
        return int(found[1]), found[2].decode(), out

    def test_python_expands_what_the_tool_packs(self):
        for name, content in contents():
            sizes = []
            for level in range(4):
                with self.subTest(name, level=level):
                    status, packed, errors = self.tool("compress", "--level", level, given=content)
                    self.assertEqual((status, errors), (0, b""))
                    # Not assertEqual: its report of two large values takes minutes.
                    self.assertTrue(gzip.decompress(packed) == content)
                    self.assertTrue(self.tool("expand", given=packed) == (0, content, b""))
                    sizes.append(len(packed))
            # Stored: 5 bytes for each block, 18 around them. Full blocks are never the last. No level may be larger.
            self.assertEqual(sizes[0], len(content) + 5 * (len(content) // BLOCK + 1) + 18, name)
            self.assertLessEqual(max(sizes), sizes[0], name)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("prlimit"), "needs Linux prlimit")
    def test_file_round_trip_under_one_address_space_limit(self):
        # The larger source and stored gzip both exceed the process address space.
        chunk = bytes(range(256)) * 4096
        command = ["prlimit", "--as=25165824:25165824", "--", self.folder / "native" / PROGRAM]
        for size_mib in (4, 40):
            with self.subTest(size_mib=size_mib):
                source = self.root / "source"
                with source.open("wb") as stream:
                    for _ in range(size_mib):
                        stream.write(chunk)
                for args in (("compress", "--level", "0", "source", "packed.gz"),
                             ("expand", "packed.gz", "restored")):
                    run = subprocess.run([*command, *args], cwd=self.root, capture_output=True, timeout=120)
                    self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b"", b""))
                self.assertTrue(filecmp.cmp(source, self.root / "restored", shallow=False))

    def test_the_tool_expands_what_python_packs(self):
        for name, content in contents():
            for options in ({"level": 0}, {"level": 1}, {"level": 9}, {"strategy": zlib.Z_FIXED}, {"strategy": zlib.Z_HUFFMAN_ONLY},
                            {"strategy": zlib.Z_RLE}, {"flush": 5000}):
                with self.subTest(name, **options):
                    self.assertTrue(self.tool("expand", given=member(content, **options)) == (0, content, b""))

    def test_headers_members_and_padding(self):
        for flags in range(32):
            with self.subTest(flags=flags):
                file = member(b"red", flags=flags, extra=bytes(300), name=b"n" * 400, comment=b"c")
                self.assertEqual(self.tool("expand", given=file), (0, b"red", b""))
        self.assertEqual(self.tool("expand", given=member(b"red", flags=4)), (0, b"red", b""))
        file = b"".join(member(bytes([65 + at]) * at) for at in range(20))
        self.assertEqual(self.tool("expand", given=file + bytes(70_000)), (0, gzip.decompress(file), b""))
        place, why, out = self.refused(file + b"\0junk")
        self.assertEqual((place, why, out), (len(file) + 1, "not in gzip format", gzip.decompress(file)))
        self.assertEqual(self.refused(b"")[:2], (0, "the data ends too early"))

    def test_every_cut_ends_where_the_data_ends(self):
        file = member(words(random.Random(3), 2000), flags=30, extra=b"ab", name=b"a", comment=b"b")
        for size in range(len(file)): self.assertEqual(self.refused(file[:size])[:2], (size, "the data ends too early"))

    def test_changed_files_never_stop_the_program(self):
        rng = random.Random(1952)
        content = words(rng, 3000) + rng.randbytes(300) + bytes(500)
        files = [member(content, strategy=strategy, flags=30, extra=b"abc", name=b"name", comment=b"c")
                 for strategy in (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FIXED)] + [member(content, 0), member(content, flush=700)]
        for turn in range(1200):
            file = bytearray(rng.choice(files))
            for _ in range(rng.choice((1, 1, 1, 2, 8))):
                # The start holds the header and the lengths of the codes.
                at = rng.randrange(min(len(file), rng.choice((60, 200, 10**9))))
                kind = rng.randrange(4)
                if kind == 0: file[at] ^= 1 << rng.randrange(8)
                elif kind == 1: file[at] = rng.randrange(256)
                elif kind == 2: del file[at:at + rng.randint(1, 5)]
                else: file[at:at] = rng.randbytes(rng.randint(1, 5))
            with self.subTest(turn=turn):
                status, out, errors = self.tool("expand", "--limit", "1M", given=bytes(file))
                try: wanted = gzip.decompress(bytes(file))
                except (EOFError, OSError, zlib.error): wanted = None
                if status == 0:
                    # Python does not check the checksum of a header.
                    self.assertTrue(errors == b"" and out == wanted)
                else:
                    self.assertTrue(status == 1 and DAMAGE.fullmatch(errors), (status, errors))
                    if wanted is not None: self.assertRegex(errors, b"checksum of the header|unknown flags|larger than the limit")

    def test_named_damage(self):
        head = member(b"")[:10]
        # The bits of a block, the lowest first.
        def block(bits): return head + int(bits[::-1], 2).to_bytes((len(bits) + 7) // 8, "little") + bytes(20)
        for data, place, why in ((block("111"), 10, "unknown kind of block"),
                                 (block("100" + "0" * 5 + "1" + "0" * 31), 11, "the two lengths of a stored block disagree"),
                                 (block("101" + "01111" + "00000" + "0000"), 10, "too many codes"),
                                 (block("101" + "00000" + "00000" + "0000" + "100" * 4), 11, "the code lengths make no code"),
                                 # Fixed codes: length 3 at distance 1 at the start; then the unused symbol 286.
                                 (block("110" + "0000001" + "00000"), 10, "a distance reaches before the start"),
                                 (block("110" + "11000110"), 10, "a code that stands for nothing")):
            with self.subTest(why):
                found = self.refused(data)
                self.assertEqual(found[1], why)
                self.assertLessEqual(abs(found[0] - place), 3)
        good = member(b"tulip")
        self.assertEqual(self.refused(good[:-8] + bytes(4) + good[-4:])[:2], (len(good) - 8, "the checksum of the content is wrong"))
        self.assertEqual(self.refused(good[:-4] + bytes(4))[:2], (len(good) - 4, "the size of the content is wrong"))

    def test_the_limit_holds_for_all_members_together(self):
        file = gzip.compress(bytes(3000)) * 2
        self.assertEqual(self.tool("test", "--limit", "6000", "-", given=file), (0, b"", b""))
        self.assertEqual(self.refused(file, "--limit", "5999")[1], "the content is larger than the limit")
        bomb = gzip.compress(bytes(30_000_000))
        _, why, out = self.refused(bomb, "--limit", "1M")
        self.assertEqual(why, "the content is larger than the limit")
        self.assertLessEqual(len(out), 1 << 20)

    def test_files_test_and_list(self):
        content = words(random.Random(5), 100_000)
        (self.root / "in put").write_bytes(content)
        self.assertEqual(self.tool("compress", "in put", "a.gz"), (0, b"", b""))
        self.assertEqual(self.tool("expand", "a.gz", "back"), (0, b"", b""))
        self.assertTrue((self.root / "back").read_bytes() == content)
        packed = (self.root / "a.gz").read_bytes()
        two = member(b"red", flags=8, name=b"x\x1b[2J") + member(b"blue")
        (self.root / "two.gz").write_bytes(two)
        first = len(member(b"red", flags=8, name=b"x\x1b[2J"))
        self.assertEqual(self.tool("list", "a.gz", "two.gz")[0], 0)
        lines = self.tool("list", "a.gz", "two.gz")[1].decode().split("\n")
        self.assertEqual(lines[0].split(), [str(len(packed)), "100000", f"{zlib.crc32(content):08x}", "a.gz"])
        self.assertEqual(lines[1].split(), [str(first), "3", f"{zlib.crc32(b'red'):08x}", "two.gz", "(x?[2J)"])
        self.assertEqual(lines[2].split(), [str(len(two) - first), "4", f"{zlib.crc32(b'blue'):08x}", "two.gz"])
        # One damaged file does not keep the others from being tested.
        (self.root / "bad.gz").write_bytes(packed[:-1])
        status, out, errors = self.tool("test", "bad.gz", "gone.gz", "a.gz")
        self.assertEqual((status, out), (2, b""))
        self.assertEqual(errors.decode().splitlines(), [f"gzip_tool: bad.gz: byte {len(packed) - 1}: the data ends too early",
                                                        "gzip_tool: gone.gz: no such file or directory"])
        self.assertEqual(self.tool("test", "bad.gz", "a.gz")[0], 1)

    def test_list_continues_after_input_errors_while_stdout_is_usable(self):
        status, out, errors = self.tool("list", "gone.gz", "-", given=member(b"later"))
        self.assertEqual((status, errors), (2, b"gzip_tool: gone.gz: no such file or directory\n"))
        self.assertEqual(out.split()[1:], [b"5", f"{zlib.crc32(b'later'):08x}".encode(), b"-"])

    def test_missing_input_cannot_become_its_own_output_stage(self):
        out = self.root / "out"
        out.write_bytes(b"old")
        for args in (("compress", "--level", "0", "out.part"), ("expand", "./out.part")):
            with self.subTest(args=args):
                self.assertEqual(self.tool(*args, "out"),
                                 (2, b"", f"gzip_tool: {args[-1]}: no such file or directory\n".encode()))
                self.assertEqual(out.read_bytes(), b"old")
                self.assertFalse((self.root / "out.part").exists())

    def test_a_failure_leaves_the_old_file(self):
        (self.root / "out").write_bytes(b"old")
        (self.root / "bad.gz").write_bytes(gzip.compress(words(random.Random(6), 300_000))[:-1])
        self.assertEqual(self.tool("expand", "bad.gz", "out")[0], 1)
        self.assertEqual(self.tool("expand", "gone.gz", "out")[0], 2)
        self.assertEqual((self.root / "out").read_bytes(), b"old")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["bad.gz", "out"])
        # A file with the name of the unfinished one belongs to somebody else.
        (self.root / "out.part").write_bytes(b"mine")
        for source in ("bad.gz", "-"):
            with self.subTest(source=source):
                self.assertEqual(self.tool("compress", source, "out"),
                                 (2, b"", b"gzip_tool: out.part: file already exists\n"))
                self.assertEqual((self.root / "out").read_bytes(), b"old")
        self.assertEqual((self.root / "out.part").read_bytes(), b"mine")

    def test_a_folder_is_refused_before_any_work(self):
        (self.root / "dd").mkdir()
        (self.root / "o").write_bytes(b"content")
        for _ in range(2):
            self.assertEqual(self.tool("compress", "o", "dd"), (2, b"", b"gzip_tool: dd: path is a directory\n"))
            self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["dd", "o"])

    def test_a_name_that_cannot_be_given_leaves_nothing(self):
        with subprocess.Popen([self.folder / "native" / PROGRAM, "compress", "-", "late"], cwd=self.root, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as run:
            limit = time.monotonic() + 60
            while not (self.root / "late.part").exists() and time.monotonic() < limit: time.sleep(0.01)
            (self.root / "late").mkdir()
            (self.root / "late/file").touch()
            _, errors = run.communicate(b"content", timeout=60)
        self.assertTrue(errors.startswith(b"gzip_tool: late: "), errors)
        self.assertEqual(run.returncode, 2)
        self.assertEqual([path.name for path in self.root.iterdir()], ["late"])

    @unittest.skipUnless(sys.platform == "linux", "needs LD_PRELOAD")
    def test_a_failing_disk_leaves_the_old_file(self):
        stopper = build_stopper(self.folder)
        content = random.Random(8).randbytes(300_000)
        (self.root / "in").write_bytes(content)
        (self.root / "out").write_bytes(b"old")

        def run(stop):
            return subprocess.run([self.folder / "native" / PROGRAM, "compress", "in", "out"], cwd=self.root, capture_output=True,
                                  env=stopping(stopper, stop), timeout=120)

        calls = run("count:1").stderr.count(b"call\n")
        packed = (self.root / "out").read_bytes()
        self.assertEqual(gzip.decompress(packed), content)
        for how in ("error", "full", "broken"):
            previous = 0
            for number in range(1, calls + 1):
                (self.root / "out").write_bytes(b"old")
                result = run(f"{how}:{number}")
                status = result.returncode
                # The last call is the sync, which a full disk does not stop.
                self.assertEqual(status, 0 if how == "full" and number == calls else 2, (how, number))
                if status:
                    if number == calls:
                        self.assertEqual(result.stderr, b"gzip_tool: out: file sync failed\n")
                    elif number == 1:
                        self.assertEqual(result.stderr, b"gzip_tool: out: file write failed\n")
                    else:
                        progress = re.fullmatch(rb"gzip_tool: out: (\d+) bytes confirmed: file write failed\n", result.stderr)
                        self.assertIsNotNone(progress, result.stderr)
                        confirmed = int(progress[1])
                        self.assertGreater(confirmed, previous)
                        if number == 2: self.assertEqual(confirmed, 10)  # Only the gzip header.
                        if number == calls - 1: self.assertEqual(confirmed, len(packed) - 8)  # Missing trailer.
                        previous = confirmed
                    self.assertEqual((self.root / "out").read_bytes(), b"old")
                self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["in", "out"], (how, number))

    def test_usage(self):
        for arguments in ((), ("pack",), ("compress", "--level", "4"), ("compress", "--limit", "1"), ("expand", "--level", "1"), ("test",),
                          ("list",), ("expand", "--limit", "1X"), ("expand", "--limit", ""), ("expand", "a", "b", "c"),
                          ("test", "--limit", "99999999999T", "a")):
            status, out, errors = self.tool(*arguments)
            self.assertTrue(status == 2 and out == b"" and errors.startswith(b"gzip_tool: usage: "), (arguments, errors))

    @unittest.skipUnless(Path("/dev/full").exists(), "needs a failing output device")
    def test_standard_output_failure_stops_before_later_damage(self):
        content = bytes(range(256)) * 512
        packed = member(content) + b"bad member"
        self.assertEqual(self.tool("expand", given=packed)[0], 1)
        for args, data in ((("compress",), content), (("expand",), packed), (("list", "-"), packed),
                           (("list", "-", "gone.gz"), member(b"complete"))):
            with self.subTest(args=args), open("/dev/full", "wb") as full:
                run = subprocess.run([self.folder / "native" / PROGRAM, *args], input=data, cwd=self.root,
                                     stdout=full, stderr=subprocess.PIPE, timeout=30)
                self.assertEqual((run.returncode, run.stderr), (2, b"gzip_tool: -: output write failed\n"))

    @unittest.skipUnless(Path("/dev/full").exists(), "needs a failing output device")
    def test_failed_error_stream_keeps_status_two_and_stdout_clean(self):
        for args in (("bad-command",), ("list", "gone.gz", "-")):
            with self.subTest(args=args), open("/dev/full", "wb") as full:
                run = subprocess.run([self.folder / "native" / PROGRAM, *args], input=member(b"later"),
                                     cwd=self.root, stdout=subprocess.PIPE, stderr=full, timeout=30)
                self.assertEqual((run.returncode, run.stdout), (2, b""))

    @unittest.skipUnless(sys.platform == "linux", "needs LD_PRELOAD")
    def test_expand_retries_a_short_write_and_cleans_up_on_failure(self):
        stopper = build_stopper(self.folder)
        content = random.Random(0).randbytes(150_000)
        (self.root / "input.gz").write_bytes(gzip.compress(content, compresslevel=0))
        output = self.root / "output"
        command = [self.folder / "native" / PROGRAM, "expand", "input.gz", output.name]
        for mode, status, expected in (("short:1", 0, content), ("full:1", 2, b"old")):
            with self.subTest(mode=mode):
                output.write_bytes(b"old")
                run = subprocess.run(command, cwd=self.root, capture_output=True, env=stopping(stopper, mode), timeout=120)
                diagnostic = b"gzip_tool: output: file write failed\n" if status else b""
                self.assertEqual((run.returncode, run.stdout, run.stderr), (status, b"", diagnostic))
                self.assertTrue(output.read_bytes() == expected)
                self.assertFalse((self.root / "output.part").exists())

    def test_the_same_bytes_on_every_backend(self):
        if not shutil.which("node"): self.skipTest("needs node")
        rng = random.Random(7)
        content = words(rng, 140_000) + rng.randbytes(20_000) + bytes(50_000)
        cases = [(("compress", "--level", str(level)), content) for level in range(4)]
        cases += [(("expand",), member(content, **options)) for options in ({}, {"level": 0}, {"strategy": zlib.Z_FIXED})]
        cases += [(("expand",), member(content)[:-9]), (("expand", "--limit", "1K"), member(content)), (("list", "-"), member(content))]
        for backend in BACKENDS:
            for kind, options in (("node", ()), ("wasi", ("--wasi",))):
                target = self.folder / f"{backend}-{kind}"
                built = crank("build", APPLICATION / "main.crk", "--release", "--target", "wasm", "--wasm-backend", backend, *options, "-o", target)
                self.assertEqual(built.returncode, 0, built.stderr)
                if kind == "node" and sys.platform == "linux":
                    with tempfile.TemporaryDirectory() as work:
                        (Path(work) / "input.gz").write_bytes(gzip.compress(b"published bytes"))
                        (Path(work) / "output").write_bytes(b"old")
                        subprocess.run(["node", ROOT / "tests/support/publication.mjs", target, "gzip_tool"],
                                       cwd=work, check=True, timeout=60)
                for arguments, given in cases:
                    with self.subTest(backend, kind=kind, arguments=arguments):
                        command = (wasi_command(target / "module.wasm", list(arguments)) if options
                                   else ["node", ROOT / "runtime/js/wasm-call.mjs", target, "__run", *arguments])
                        run = subprocess.run([str(word) for word in command], input=given, capture_output=True, timeout=120)
                        # Node warns about node:wasi.
                        said = b"".join(line for line in run.stderr.splitlines(True) if line.startswith(b"gzip_tool: "))
                        self.assertTrue((run.returncode, run.stdout, said) == self.tool(*arguments, given=given), (run.returncode, run.stderr))

    def test_the_interpreter_agrees_on_a_small_file(self):
        content = b"tulip, tulip and rose. " * 4
        for arguments, given in ((("compress",), content), (("expand",), member(content)), (("expand",), member(content)[:-9])):
            with self.subTest(arguments):
                run = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--steps", "20000000", str(APPLICATION / "main.crk"), "--",
                                      *arguments], input=given, capture_output=True, timeout=300)
                said = b"".join(line for line in run.stderr.splitlines(True) if line.startswith(b"gzip_tool: "))
                self.assertEqual((run.returncode, run.stdout, said), self.tool(*arguments, given=given))

    def test_unit_tests_pass_on_every_backend(self):
        for backend in ("native", "wasm", "direct-wasm"):
            for name in ("checks.crk", "options.crk"):
                with self.subTest(backend, name=name):
                    if backend != "native" and not shutil.which("node"): self.skipTest("needs node")
                    run = crank("test", "--backend", backend, APPLICATION / name, cwd=self.root)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        run = crank("test", "--backend", "interpreter", APPLICATION / "main.crk", cwd=self.root)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # All of checks.crk takes the interpreter nine minutes.
        run = crank("test", "--steps", "20000000", "--filter", "damage is named", APPLICATION / "checks.crk", cwd=self.root)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
