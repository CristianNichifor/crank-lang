"""applications/kv: a key-value store in one file that survives a cut at every byte."""
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from applications.kv import oracle  # noqa: E402
from check_wasi import wasi_command, wasmtime_package  # noqa: E402
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.interpreter import os_dirs
from crank_lang.ir.ir import lower  # noqa: E402
from tests.program_runs import Interpreted, WasiRuns  # noqa: E402

APPLICATION = ROOT / "applications/kv"
BACKENDS = ("clang", "direct")
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
MAGIC = b"crank-kv 1\n"
DROPPED = "kv: dropped an unfinished write at the end of the store\n"
DAMAGED = "kv: the store is damaged; nothing was changed\n"
LOCKED = "kv: another kv is writing to this store, or one was stopped; delete the .lock file if none is running\n"
CALLS = {"fd_write", "fd_read", "fd_pread", "path_open", "path_filestat_get", "fd_filestat_get", "fd_filestat_set_size", "fd_prestat_get",
         "fd_prestat_dir_name", "fd_close", "fd_sync", "path_rename", "path_unlink_file", "args_get", "args_sizes_get", "proc_exit"}


def record(key, value=b"", deleted=False):
    """One record of the format, made without the program."""
    body = key + value
    head = struct.pack("<III", len(key) | (deleted << 31), len(value), zlib.crc32(body))
    return struct.pack("<I", zlib.crc32(head)) + head + body


def crank(*arguments, cwd=ROOT):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=300)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class StoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        wasm = {backend: ("--target", "wasm", "--wasm-backend", backend) for backend in BACKENDS}
        for name, options in (("native", ("--target", "native")), *((b, wasm[b]) for b in BACKENDS),
                              *((f"{b}-wasi", (*wasm[b], "--wasi")) for b in BACKENDS)):
            built = crank("build", APPLICATION / "main.crk", "--release", *options, "-o", cls.folder / name)
            assert built.returncode == 0, built.stderr
        # Each of these compiles the program once for all of its runs.
        cls.compiled = {"interpreter": Interpreted(APPLICATION / "main.crk", 20_000_000)}
        if wasmtime_package():
            cls.compiled |= {f"{b}-wasi": WasiRuns(cls.folder / f"{b}-wasi/module.wasm") for b in BACKENDS}

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = self.root / "s.kv"

    ALL = ("interpreter", "native", *BACKENDS, *(f"{b}-wasi" for b in BACKENDS))

    def command(self, way, words):
        if way == "native": return [self.folder / "native" / PROGRAM, *words]
        if way == "interpreter":
            return [sys.executable, ROOT / "crank", "run", "--steps", "20000000", APPLICATION / "main.crk", "--", *words]
        if way.endswith("-wasi"): return wasi_command(self.folder / way / "module.wasm", list(words), folder=self.root)
        return ["node", ROOT / "runtime/js/wasm-call.mjs", self.folder / way, "__run", *words]

    def kv(self, way, *words, given=b""):
        """Status, output and what the program says about it."""
        if way in self.compiled:
            status, output, said = self.compiled[way].run(("s.kv", *map(str, words)), given, self.root)
            return status, output.decode(), said.decode()
        return self.started(way, *words, given=given)

    def started(self, way, *words, given=b""):
        """The same from a command of its own."""
        run = subprocess.run([str(word) for word in self.command(way, ("s.kv", *words))], cwd=self.root, input=given,
                             capture_output=True, timeout=120)
        # Node warns about node:wasi.
        said = [line for line in run.stderr.decode().splitlines(True) if line.startswith("kv: ")]
        return run.returncode, run.stdout.decode(), "".join(said)

    def test_every_command_and_the_same_bytes_on_every_backend(self):
        missing = (2, "", "kv: no such file or directory\n")
        for way in ("interpreter", *(f"{b}-wasi" for b in BACKENDS)): self.assertEqual(self.started(way, "list"), missing, way)
        for way in self.ALL:
            with self.subTest(way):
                self.store.unlink(missing_ok=True)
                self.assertEqual(self.kv(way, "list"), missing)
                for words, *expected in (
                        (("set", "tulip", "red"), 0, "", ""), (("set", "rose", "white, or not"), 0, "", ""),
                        (("set", "tulip", "yellow"), 0, "", ""), (("get", "tulip"), 0, "yellow\n", ""),
                        (("list",), 0, "rose\ntulip\n", ""), (("delete", "rose"), 0, "", ""),
                        (("get", "rose"), 1, "", "kv: no such key\n"), (("delete", "rose"), 1, "", "kv: no such key\n")):
                    self.assertEqual(self.kv(way, *words), tuple(expected), words)
                self.assertEqual(self.store.read_bytes(), MAGIC + record(b"tulip", b"red") + record(b"rose", b"white, or not")
                                 + record(b"tulip", b"yellow") + record(b"rose", deleted=True))
                lines = b"set a 1\nget a\nget tulip\ndelete tulip\nget none\nset e \nset b two words"
                self.assertEqual(self.kv(way, "batch", given=lines), (1, "1\nyellow\n", "kv: line 5: no such key\n"))
                self.assertEqual(self.kv(way, "compact"), (0, "", ""))
                self.assertEqual(self.store.read_bytes(), MAGIC + record(b"a", b"1") + record(b"b", b"two words") + record(b"e"))
                # Repair must release its reader before replacing the store, too.
                compacted = self.store.read_bytes()
                self.store.write_bytes(compacted + record(b"cut", b"off")[:-1])
                self.assertEqual(self.kv(way, "set", "next", "ok"), (0, "", DROPPED))
                self.assertEqual(self.store.read_bytes(), compacted + record(b"next", b"ok"))
                self.assertEqual([path.name for path in self.root.iterdir()], ["s.kv"])

        # Run the boundary corpus in this same all-backend probe so the
        # Windows and macOS Node runs receive the directory addon too.
        self.check_batch_keys_at_word_and_utf8_boundaries()
        self.check_batch_preserves_old_reads_across_a_split_record()
        for way in BACKENDS:
            with self.subTest(way, case="flush reuse"):
                self.assert_key_batch(way, self.flush_script())

    def assert_key_batch(self, way, script, error=""):
        # The independent model checks bytes with a regex and Python UTF-8
        # decoding, then encodes each completed mutation including tombstones.
        initial = oracle.store({b"keep": b"before"})
        status, output, image = oracle.effects(initial, script, "batch")
        self.assertEqual(status, 2 if error else 0)
        self.store.write_bytes(initial)
        self.assertEqual(self.kv(way, "batch", given=script), (status, output.decode(), error))
        self.assertEqual(self.store.read_bytes(), image)
        self.assertEqual(list(self.root.iterdir()), [self.store])

    def check_batch_keys_at_word_and_utf8_boundaries(self):
        keys = [b"!" + b"x" * (length - 2) + b"~" for length in (3, 4, 5, 7, 8, 9, 252, 253, 254, 255)]
        # A multibyte character crosses the first word, or ends at byte 255.
        for scalar in ("é", "€", "😀"):
            encoded = scalar.encode()
            keys += [b"abc" + encoded + b"!", b"x" * (255 - len(encoded)) + encoded]
        script = bytearray()
        for i, key in enumerate(keys):
            # Vary the start of the set key independently of its length.
            script.extend(b"set pad ")
            script.extend(b"." * ((i - len(script) - 1) % 4) + b"\n")
            self.assertEqual((len(script) + len(b"set ")) % 4, i % 4)
            script.extend(b"set " + key + b" found\nget " + key + b"\ndelete " + key + b"\n")
        for way in self.ALL:
            with self.subTest(way=way):
                self.assert_key_batch(way, bytes(script))

    def test_invalid_key_stops_after_prior_output_and_mutations(self):
        error = ("kv: line 3: a key is 1 to 255 bytes of UTF-8 without spaces and control characters\n"
                 "kv: the batch stopped there; what came before that line is kept\n")
        prefix = b"set keep after\nget keep\n"
        # Delete starts its key at an unaligned offset. Include every byte
        # of the last overlapping word. LF itself delimits batch commands.
        for at in range(11):
            for bad in (0, 9, 13, 31, 32, 127):
                key = b"!" * at + bytes([bad]) + b"~" * (10 - at)
                with self.subTest(offset=at, byte=bad):
                    self.assert_key_batch("native", prefix + b"delete " + key + b"\nset keep ignored", error)
        for scalar in ("é", "€", "😀"):
            encoded = scalar.encode()
            for cut in range(1, len(encoded)):
                with self.subTest(scalar=scalar, cut=cut):
                    self.assert_key_batch("native", prefix + b"get abc" + encoded[:cut], error)
            with self.subTest(scalar=scalar, length=256):
                key = b"x" * (256 - len(encoded)) + encoded
                self.assert_key_batch("native", prefix + b"set " + key + b" ignored", error)
        for bad in (b"abc\x80tail", b"abc\xc0\x80", b"abc\xed\xa0\x80", b"abc\xf4\x90\x80\x80",
                    b"abc\xc3\xa9tail\x7f", b"abc\xc3\xa9tail\xff"):
            with self.subTest(key=bad):
                self.assert_key_batch("native", prefix + b"get " + bad, error)

    def test_a_cut_at_every_byte_of_the_last_record_loses_that_record_alone(self):
        kept = MAGIC + record(b"tulip", b"red") + record(b"rose", b"white")
        last = record(b"tulip", b"yellow")
        for way in self.ALL:
            # The others get a cut in each part of the record.
            cuts = range(len(last)) if way in ("native", "direct-wasi") else (0, 1, 15, 16, 20, 21, len(last) - 1)
            for cut in cuts:
                with self.subTest(way, cut=cut):
                    self.store.write_bytes(kept + last[:cut])
                    self.assertEqual(self.kv(way, "get", "tulip"), (0, "red\n", ""))
                    self.assertEqual(self.store.stat().st_size, len(kept) + cut)
                    self.assertEqual(self.kv(way, "set", "new", "1"), (0, "", DROPPED if cut else ""))
                    self.assertEqual(self.store.read_bytes(), kept + record(b"new", b"1"))

    def test_zeros_at_the_end_are_an_unfinished_write(self):
        kept = MAGIC + record(b"tulip", b"red")
        for way in self.ALL:
            for zeros in (1, 16, 5000) if way != "native" else (1, 15, 16, 17, 4096, 3_000_000):
                with self.subTest(way, zeros=zeros):
                    self.store.write_bytes(kept + bytes(zeros))
                    self.assertEqual(self.kv(way, "list"), (0, "tulip\n", ""))
                    self.assertEqual(self.kv(way, "delete", "tulip"), (0, "", DROPPED))
                    self.assertEqual(self.store.read_bytes(), kept + record(b"tulip", deleted=True))

    def test_every_changed_byte_is_damage_and_nothing_is_written(self):
        first, rest = record(b"tulip", b"red"), record(b"rose", b"white")
        whole = MAGIC + first + rest
        for way in self.ALL:
            places = range(len(MAGIC), len(whole)) if way == "native" else (len(MAGIC) + 5, len(whole) - 1)
            for at in places:
                for changed in (whole[at] ^ 1, whole[at] ^ 0x80) if way == "native" else (whole[at] ^ 1,):
                    bytes_ = whole[:at] + bytes([changed]) + whole[at + 1:]
                    with self.subTest(way, at=at, changed=changed):
                        self.store.write_bytes(bytes_)
                        for words in (("get", "rose"), ("set", "new", "1"), ("compact",)):
                            self.assertEqual(self.kv(way, *words), (2, "", DAMAGED))
                        self.assertEqual(self.store.read_bytes(), bytes_)
        self.store.write_bytes(b"hello")
        self.assertEqual(self.kv("native", "set", "a", "1"), (2, "", "kv: this file is not a store\n"))
        self.assertEqual(self.store.read_bytes(), b"hello")

    def test_one_writer_at_a_time_and_readers_at_any(self):
        self.assertEqual(self.kv("native", "set", "a", "1"), (0, "", ""))
        (self.root / "s.kv.lock").touch()
        for way in self.ALL:
            with self.subTest(way):
                for words in (("set", "a", "2"), ("delete", "a"), ("compact",), ("batch",)):
                    self.assertEqual(self.kv(way, *words), (2, "", LOCKED))
                self.assertEqual(self.kv(way, "get", "a"), (0, "1\n", ""))
        (self.root / "s.kv.lock").unlink()

    @unittest.skipUnless(sys.platform == "win32", "requires Windows pending deletion")
    def test_pending_lock_deletion_keeps_the_name_busy(self):
        from crank_lang.interpreter import os_dirs as fs
        root = fs.open_path(str(self.root).encode(), True)
        self.assertGreaterEqual(root, 0)
        self.addCleanup(os.close, root)
        name = b"s.kv.lock"
        fd = fs.create(root, name, fs.ONLY_NEW)
        self.assertGreaterEqual(fd, 0)
        try:
            self.assertEqual(fs.change(root, name, 1), 0)
            self.assertEqual(self.kv("native", "set", "a", "1"), (2, "", LOCKED))
            self.assertFalse(self.store.exists())
        finally:
            os.close(fd)
        self.assertEqual(self.kv("native", "set", "a", "1"), (0, "", ""))

    def test_writers_at_the_same_time_lose_nothing_that_was_answered(self):
        runs = [(number, subprocess.Popen([str(word) for word in self.command("native", ("s.kv", "set", f"k{number:03d}", "v" * number))],
                                          cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
                for number in range(1, 60)]
        done = []
        for number, run in runs:
            said = run.communicate(timeout=60)[1].decode()
            self.assertIn((run.returncode, said), ((0, ""), (2, LOCKED)))
            if run.returncode == 0: done.append(f"k{number:03d}\n")
        self.assertTrue(done)
        self.assertEqual(self.kv("native", "list"), (0, "".join(done), ""))

    def test_writer_holds_lock_across_repair_and_reopen(self):
        kept = (MAGIC + record(b"b", b"old") + record(b"a", b"1") + record(b"b", b"2")
                + record(b"gone", b"x") + record(b"gone", deleted=True))
        self.store.write_bytes(kept + record(b"b", deleted=True)[:-1])
        lock = self.root / "s.kv.lock"

        # batch repairs before reading stdin. Keep the pipe open so the writer
        # cannot finish while the reader and competing writers run.
        command = self.command("native", ("s.kv", "batch"))
        with tempfile.TemporaryFile() as diagnostic, subprocess.Popen(
                command, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostic) as writer:
            try:
                deadline = time.monotonic() + 30
                while os.fstat(diagnostic.fileno()).st_size < len(DROPPED):
                    self.assertIsNone(writer.poll(), "writer exited before repairing the log")
                    self.assertLess(time.monotonic(), deadline, "timed out waiting for repair")
                    time.sleep(0.01)
                self.assertEqual(self.kv("native", "get", "b"), (0, "2\n", ""))
                for words in (("compact",), ("set", "b", "lost")):
                    self.assertEqual(self.kv("native", *words), (2, "", LOCKED))
                    self.assertTrue(lock.exists())
                self.assertEqual(self.store.read_bytes(), kept)
                self.assertIsNone(writer.poll())
            finally:
                writer.kill()
                output, _ = writer.communicate(timeout=30)
            diagnostic.seek(0)
            self.assertEqual((output, diagnostic.read().decode().splitlines()), (b"", DROPPED.splitlines()))

        # A stale marker is indistinguishable from a live one until the
        # operator verifies the writer has exited and removes the marker.
        self.assertEqual(self.kv("native", "compact"), (2, "", LOCKED))
        lock.unlink()
        self.assertEqual(self.kv("native", "compact"), (0, "", ""))
        compacted = MAGIC + record(b"a", b"1") + record(b"b", b"2")
        self.assertEqual(self.store.read_bytes(), compacted)
        self.assertEqual(self.kv("native", "list"), (0, "a\nb\n", ""))
        self.assertEqual(self.kv("native", "get", "b"), (0, "2\n", ""))
        self.assertEqual(self.kv("native", "set", "b", "3"), (0, "", ""))
        self.assertEqual(self.store.read_bytes(), compacted + record(b"b", b"3"))
        self.assertEqual(list(self.root.iterdir()), [self.store])

    def test_a_killed_writer_leaves_a_store_that_opens(self):
        """Killed in the middle of a batch, what is there is the start of what it would have written."""
        lines = "".join(f"set k{number % 900} {'x' * (number % 97)}\n" for number in range(60_000)).encode()
        self.assertEqual(self.kv("native", "batch", given=lines)[0], 0)
        whole = self.store.read_bytes()
        sizes = set()
        for _ in range(8):
            self.store.write_bytes(MAGIC)
            command = [str(word) for word in self.command("native", ("s.kv", "batch"))]
            with tempfile.TemporaryFile() as given:
                given.write(lines)
                given.seek(0)
                run = subprocess.Popen(command, cwd=self.root, stdin=given, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 30
                    while run.poll() is None and self.store.stat().st_size < len(MAGIC) + 65536 * (len(sizes) + 1):
                        self.assertLess(time.monotonic(), deadline, "timed out waiting for a batch write")
                finally:
                    run.kill()
                    run.wait(timeout=30)
            left = self.store.read_bytes()
            self.assertTrue(whole.startswith(left))
            sizes.add(len(left))
            (self.root / "s.kv.lock").unlink(missing_ok=True)
            self.assertEqual(self.kv("native", "set", "after", "1")[0], 0)
            self.assertEqual(self.kv("native", "get", "after"), (0, "1\n", ""))

    def test_batch_reopens_the_repaired_log_before_reading_and_replacing_a_key(self):
        kept = MAGIC + record(b"k", b"first") + record(b"k", b"latest")
        partial = kept + record(b"k", b"unfinished")[:-1]
        script = b"get k\ndelete k\nget k\nset k \nget k\nbad\nset k ignored\n"
        status, output, image = oracle.effects(kept, script, "batch")
        errors = (DROPPED + "kv: line 3: no such key\n"
                  "kv: line 6: a line is: get KEY, set KEY VALUE or delete KEY\n"
                  "kv: the batch stopped there; what came before that line is kept\n")
        for way in ("interpreter", "native"):
            with self.subTest(way=way):
                self.store.write_bytes(partial)
                # A standalone reader ignores a torn tail and leaves it for the writer.
                self.assertEqual(self.kv(way, "get", "k"), (0, "latest\n", ""))
                self.assertEqual(self.store.read_bytes(), partial)
                self.assertEqual(self.kv(way, "batch", given=script), (status, output.decode(), errors))
                self.assertEqual(self.store.read_bytes(), image)
                self.assertEqual(self.kv(way, "get", "k"), (0, "\n", ""))
                self.assertEqual(list(self.root.iterdir()), [self.store])

    def test_batch_uses_checked_window_until_replacement(self):
        script = b"get keep\nset keep after\nget keep\ndelete keep\nset keep restored\nget keep\n"
        with patch.object(os_dirs, "read_at", side_effect=AssertionError("resident value read again")):
            self.assert_key_batch("interpreter", script)

    def test_batch_index_grows_beyond_the_initial_scan_estimate(self):
        initial = oracle.store({b"k%d" % i: b"x" * 46 for i in range(72)})
        script = (b"get k1\ndelete k1\n" +
                  b"".join(b"set k%d value\n" % i for i in range(65, 144)) +
                  b"set k1 again\nget k1\nget k64\nget k65\nget k143\n")
        status, output, image = oracle.effects(initial, script, "batch")
        self.store.write_bytes(initial)
        self.assertEqual(self.kv("interpreter", "batch", given=script), (status, output.decode(), ""))
        self.assertEqual(self.store.read_bytes(), image)

    def check_batch_preserves_old_reads_across_a_split_record(self):
        # The final record crosses the 1152 KiB scan window. Its prefix must
        # slide to the front, while the first key needs a positional read.
        initial = oracle.store({b"early": b"old", b"one": b"x" * (1 << 20), b"two": b"y" * 130950,
                                b"late": b"z" * 256})
        self.assertLess(len(initial) - 256, 1152 * 1024)
        self.assertGreater(len(initial), 1152 * 1024)
        script = (b"get late\nget early\nset pad " + b"p" * 65536 +
                  b"\nget late\nget early\nset early new\nget early\nget late\n")
        status, output, image = oracle.effects(initial, script, "batch")
        for way in ("native", *BACKENDS):
            with self.subTest(way=way):
                self.store.write_bytes(initial)
                self.assertEqual(self.kv(way, "batch", given=script), (status, output.decode(), ""))
                self.assertEqual(self.store.read_bytes(), image)

    def test_compaction_reads_adjacent_live_records_together(self):
        # Sorted order has a backwards jump, then a gap over two dead records.
        middle = record(b"c", b"3") + record(b"d")
        dead = record(b"a", b"old") + record(b"x", deleted=True)
        last = record(b"e", b"5") + record(b"f", b"6")
        first = record(b"a", b"1") + record(b"b", b"2")
        original = MAGIC + middle + dead + last + first
        self.store.write_bytes(original)
        expected = MAGIC + first + middle + last
        # An early EOF inside a run must leave the original log intact.
        with patch.object(os_dirs, "read_at", side_effect=[first[:7], b""]):
            self.assertEqual(self.kv("interpreter", "compact"), (2, "", "kv: input read failed\n"))
        self.assertEqual(self.store.read_bytes(), original)
        read_at = os_dirs.read_at
        reads = []

        def partial(handle, capacity, position):
            reads.append((position, capacity))
            # Force a retry inside a record, not on a record boundary.
            return read_at(handle, 7 if len(reads) == 1 else capacity, position)

        with patch.object(os_dirs, "read_at", partial):
            self.assertEqual(self.kv("interpreter", "compact"), (0, "", ""))
        self.assertEqual(self.store.read_bytes(), expected)
        start = len(MAGIC + middle + dead + last)
        self.assertEqual(reads, [(start, len(first)), (start + 7, len(first) - 7),
                                 (len(MAGIC), len(middle)), (len(MAGIC + middle + dead), len(last))])

        # An already compacted store takes just one positional read.
        with patch.object(os_dirs, "read_at", wraps=read_at) as read:
            self.assertEqual(self.kv("interpreter", "compact"), (0, "", ""))
        self.assertEqual(self.store.read_bytes(), expected)
        self.assertEqual([call.args[1:] for call in read.call_args_list], [(len(expected) - len(MAGIC), len(MAGIC))])

    @unittest.skipIf(sys.platform == "win32", "requires POSIX directory and file mode bits")
    def test_a_compaction_that_stops_changes_nothing(self):
        self.assertEqual(self.kv("native", "batch", given=b"set b 1\nset a 2\nset b 3\n")[0], 0)
        before = self.store.read_bytes()
        (self.root / ".crank-00000000.tmp").write_bytes(b"left by a crash")
        self.root.chmod(0o500)
        try:
            status, _, said = self.kv("native", "compact")
        finally: self.root.chmod(0o700)
        if status == 0: self.skipTest("root may write everywhere")
        self.assertEqual((status, said, self.store.read_bytes()), (2, "kv: permission denied\n", before))
        self.store.chmod(0o600)
        self.assertEqual(self.kv("native", "compact"), (0, "", ""))
        self.assertEqual(self.store.read_bytes(), MAGIC + record(b"a", b"2") + record(b"b", b"3"))
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)

    @staticmethod
    def flush_script():
        # Differently sized records cross both 64 KiB thresholds. The
        # oversized value forces both buffers to release excess capacity.
        script = bytearray()
        for size in (32751, 32751, 19, 65536, 140000, 65519, 1, 0):
            value = bytes([65 + size % 26]) * size
            script += b"set k " + value + b"\nget k\ndelete k\n"
        script += b"set k last\nget k\ndelete k\n"
        return bytes(script)

    def test_flush_reuses_storage_without_replaying_old_bytes(self):
        self.assert_key_batch("native", self.flush_script())

    def test_limits(self):
        # A Windows command line cannot hold 100,000 bytes. Keep the same
        # key and payload and feed that record through the batch reader.
        if sys.platform == "win32":
            line = b"set " + b"k" * 255 + b" " + b"x" * 100_000 + b"\n"
            self.assertEqual(self.kv("native", "batch", given=line), (0, "", ""))
        else:
            self.assertEqual(self.kv("native", "set", "k" * 255, "x" * 100_000), (0, "", ""))
        self.assertEqual(self.kv("native", "get", "k" * 255), (0, "x" * 100_000 + "\n", ""))
        bad = "kv: a key is 1 to 255 bytes of UTF-8 without spaces and control characters\n"
        for key in ("k" * 256, "", "a b", "a\nb"): self.assertEqual(self.kv("native", "set", key, "1"), (2, "", bad))
        longest = b"set v " + b"x" * 1048576
        self.assertEqual(self.kv("native", "batch", given=longest), (0, "", ""))
        self.assertEqual(self.kv("native", "batch", given=longest + b"x"), (
            2, "", "kv: line 1: a value is at most 1048576 bytes\nkv: the batch stopped there; what came before that line is kept\n"))
        self.assertEqual(self.kv("native", "batch", given=b"\n".join([longest] * 35)), (0, "", ""))
        self.assertEqual(self.kv("native", "batch", given=b"\n".join([longest] * 35)), (
            2, "", "kv: line 28: a store has at most 64 MiB; compact it or delete some keys\n"
                   "kv: the batch stopped there; what came before that line is kept\n"))
        # Fill the last bytes with a temporary key and its tombstone.
        # A miss still needs no log space. Failing to append the next
        # tombstone must leave v intact and sync what came before it.
        left = oracle.MAX_STORE - self.store.stat().st_size
        filler = b"." * (left - 2 * len(record(b"z")))
        lines = b"set z " + filler + b"\ndelete z\ndelete absent\ndelete v\nget v\n"
        self.assertEqual(self.kv("native", "batch", given=lines), (
            2, "", "kv: line 3: no such key\nkv: line 4: a store has at most 64 MiB; compact it or delete some keys\n"
                   "kv: the batch stopped there; what came before that line is kept\n"))
        self.assertEqual(self.store.stat().st_size, oracle.MAX_STORE)
        self.assertEqual(self.kv("native", "compact"), (0, "", ""))
        self.assertEqual(self.store.read_bytes(), MAGIC + record(b"k" * 255, b"x" * 100_000) + record(b"v", b"x" * 1048576))
        # The output buffer can hold the longest value, once and line after line.
        self.assertEqual(self.kv("native", "get", "v"), (0, "x" * 1048576 + "\n", ""))
        self.assertEqual(self.kv("native", "batch", given=b"get v\nget v\nget v\n"), (0, ("x" * 1048576 + "\n") * 3, ""))

    def test_the_module_asks_only_for_what_it_uses(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                imports = wasm_imports((self.folder / f"{backend}-wasi/module.wasm").read_bytes())
                # Clang drops what a constant argument rules out.
                unused = {"path_create_directory", "path_remove_directory"} if backend == "direct" else set()
                self.assertEqual(sorted(imports), sorted((WASI_MODULE, name) for name in CALLS | unused))

    def test_unit_tests_pass_on_every_backend(self):
        for name in ("checks.crk", "main.crk", "store.crk"):
            with self.subTest(name):
                run = crank("test", "--backend", "all", APPLICATION / name, cwd=self.root)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


class PermissionTests(unittest.TestCase):
    def test_the_table_allows_the_program_and_no_more(self):
        rights = ("files", "input", "output", "args")
        line = 'project = ["files", "input", "output", "args"]'
        for left_out in (None, *rights):
            with tempfile.TemporaryDirectory() as folder:
                copy = shutil.copytree(APPLICATION, Path(folder) / "kv")
                text = (copy / "crank.toml").read_text()
                self.assertEqual(text.count(line), 1)
                fewer = ", ".join(f'"{right}"' for right in rights if right != left_out)
                (copy / "crank.toml").write_text(text.replace(line, f"project = [{fewer}]"))
                _, checker, diagnostics, _ = compile_path(copy / "main.crk")
                self.assertEqual([found.message for found in diagnostics], [])
                try: lower(checker)
                except Fault as fault: self.assertEqual((left_out is not None, fault.diagnostic.code), (True, "E410"))
                else: self.assertIsNone(left_out)


if __name__ == "__main__":
    unittest.main()
