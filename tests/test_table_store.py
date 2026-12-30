"""applications/table_store: ordered tables in one file, against a model, after crashes and with hostile files."""
import copy
from pathlib import Path
import random
import re
import shutil
import struct
import subprocess
import sys
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import GIVEN, LIMIT, PROGRAM, STEPS, Store, oracle  # noqa: E402

PAGE = oracle.PAGE
LOCKED = "another table_store is writing to this file, or one was stopped; delete the .lock file if none is running"


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class TableStoreTests(Store, unittest.TestCase):
    """The native program. test_table_store_wasm.py and test_table_store_interpreter.py have the rest."""
    WAYS = ("native", "limited")

    # The commands

    def test_every_command_and_the_same_bytes(self): self.every_command("native")

    def test_scan_window_reuses_frames_and_checks_only_requested_leaves(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.scan_window(way)

    def test_scan_window_rejects_bad_widths_and_writes_before_open(self):
        for width, words in (("4", ("put", "t", "k", "v")), ("0", ("scan", "t")), ("5", ("scan", "t"))):
            status, out, said = self.run_store(*words, options=("--scan-window", width))
            self.assertEqual((status, out), (2, b""))
            self.assertIn("usage: table_store --scan-window", said)
            self.assertFalse(self.file.exists())

    def test_the_interpreter_as_a_command(self):
        for words, *expected in STEPS[:2]:
            status, output, said = self.run_store(*words, given=GIVEN.get(words[0], b""), way="interpreter")
            self.assertEqual([status, output.decode(), said], expected, words)

    def test_scan_across_compacted_leaves_and_pending_changes(self):
        rows = {b"k%04d" % n: b"x" * (5000 if n % 103 == 0 else 80) for n in range(1200)}
        self.right("batch", given=oracle.lines(("put", b"t", key, value) for key, value in rows.items()))
        self.right("compact")
        self.right("put", "other", "k", "elsewhere")
        for start, end, limit in (("k0029", "k1100", 0), ("k0029", "k1100", 210),
                                  ("k0099x", "k0207", 500), ("z", "zz", 1)):
            with self.subTest(start=start, end=end, limit=limit):
                self.assertEqual(self.right("scan", "t", "--from", start, "--to", end, "--limit", str(limit)),
                                 oracle.scan(rows, start.encode(), end.encode(), limit))
        self.assertEqual(self.right("scan", "t"), oracle.scan(rows))
        self.right("delete", "t", "k0103")
        del rows[b"k0103"]
        self.assertEqual(self.right("scan", "t"), oracle.scan(rows))
        self.right("drop", "t")
        self.assertEqual(self.right("scan", "t"), b"")
        self.right("put", "t", "only", "new")
        self.assertEqual(self.right("scan", "t"), b"only\tnew\n")

    def test_overlong_line_reports_its_number_and_undoes_the_whole_batch(self):
        self.right("put", "t", "k", "old")
        data = b"put\tt\tk\tnew\n" + b"x" * (2 << 20)
        self.assertEqual(self.run_store("batch", given=data), (
            2, b"", "line 2: a line is longer than any change can be\n"
                    "table_store: nothing of the batch was kept"))
        self.assertEqual(self.right("dump"), b"put\tt\tk\told\n")

    def test_a_wrong_line_undoes_the_whole_batch(self):
        self.right("put", "t", "k", "old")
        before = self.file.read_bytes()
        many = b"".join(b"put\tt\tkey%d\t%s\n" % (n, b"v" * 500) for n in range(4000))
        run = subprocess.run([self.folder / "native" / PROGRAM, "--memory", "1", "t.db", "batch"], cwd=self.root, input=many + b"put\tt\n", capture_output=True, timeout=300)
        self.assertEqual((run.returncode, run.stderr.decode().splitlines()), (2, [
            "table_store: line 4001: a line is put, delete or drop, then the table, the key and the value, with a tab between them",
            "table_store: nothing of the batch was kept"]))
        self.assertEqual(self.file.read_bytes(), before)

    def test_csv_crlf_and_escaped_quote_cross_read_boundaries(self):
        # A regular stdin file keeps the 64 KiB reads independent of pipe scheduling.
        block = 65536
        first = b"a" * (block - 5)
        second = b"b" * (block - 7)
        rows = b"one," + first + b'\r\ntwo,"' + second + b'""!"\nthree,'
        self.assertEqual(rows[block - 1:block + 1], b"\r\n")
        self.assertEqual(rows[2 * block - 1:2 * block + 1], b'""')
        source = self.root / "rows.csv"
        source.write_bytes(rows)
        with source.open("rb") as stream:
            run = subprocess.run(self.command("native", ["t.db", "import-csv", "t"]), cwd=self.root,
                                 stdin=stream, capture_output=True, timeout=30)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b"", b""))
        expected = {b"t": {b"one": first, b"two": second + b'"!', b"three": b""}}
        self.assertEqual(oracle.Reading(self.file.read_bytes()).tables, expected)
        self.assertEqual(self.right("dump"), oracle.dump(expected))

    def test_export_csv_merges_compacted_rows_and_pending_changes(self):
        self.right("batch", given=b"put\tt\ta\told\nput\tt\tb\tremove\nput\tt\td\tkept\n")
        self.right("compact")
        self.assertEqual(self.right("export-csv", "t"), b"a,old\r\nb,remove\r\nd,kept\r\n")
        self.right("batch", given=b'put\tt\ta\tnew,value\ndelete\tt\tb\nput\tt\tc\t"\0\xff\n')
        before = self.file.read_bytes()
        self.assertEqual(self.right("export-csv", "t"), b'a,"new,value"\r\nc,"""\0\xff"\r\nd,kept\r\n')
        self.assertEqual(self.file.read_bytes(), before)
        self.right("drop", "t")
        self.assertEqual(self.right("export-csv", "t"), b"")

    def test_bad_first_csv_import_leaves_no_rows(self):
        result = self.run_store("import-csv", "t", given=b"first,temporary\nwrong")
        self.assertEqual(result, (2, b"", "record 2, field 2: expected a CSV record with exactly two fields"))
        if self.file.exists():
            self.assertEqual(self.right("dump"), b"")
        self.right("import-csv", "t", given=b"second,kept")
        self.assertEqual(self.right("dump"), b"put\tt\tsecond\tkept\n")

    def test_late_csv_failure_undoes_flushed_pages_and_releases_lock(self):
        self.right("put", "t", "keep", "before")
        before = self.file.read_bytes()
        many = b"keep,after\n" + b"".join(b"key%d,%s\n" % (n, b"v" * 500) for n in range(4000))
        result = self.run_store("import-csv", "t", given=many + b'last,"unfinished', options=("--memory", "1"))
        self.assertEqual(result, (2, b"", "record 4002, field 2: unterminated quoted CSV field"))
        self.assertTrue(self.file.read_bytes() == before)
        self.assertEqual(self.right("dump"), b"put\tt\tkeep\tbefore\n")
        self.right("import-csv", "t", given=b"keep,retry")
        self.assertEqual(self.right("get", "t", "keep"), b"retry\n")

    def test_one_writer_at_a_time(self):
        self.right("put", "t", "k", "v")
        (self.root / "t.db.lock").touch()
        self.assertEqual(self.run_store("put", "t", "k", "w"), (2, b"", LOCKED))
        self.assertEqual(self.right("get", "t", "k"), b"v\n")

    def test_what_a_stopped_compact_left_is_in_nobodys_way(self):
        self.right("put", "t", "k", "v")
        (self.root / "t.db.new").write_bytes(b"left over" * 1000)
        self.right("compact")
        self.assertEqual(oracle.Reading(self.file.read_bytes()).tables, {b"t": {b"k": b"v"}})
        self.assertEqual([path.name for path in self.root.iterdir()], ["t.db"])

    # The model

    def test_random_changes_agree_with_the_model(self):
        for seed in range(6):
            with self.subTest(seed): self.random_run(seed)

    def test_what_did_not_change_is_not_written_again(self):
        self.right("batch", given=b"".join(b"put\tt\tk%05d\t%s\n" % (n, b"x" * 200) for n in range(20_000)))
        before = self.file.stat().st_size
        self.right("batch", given=b"".join(b"put\tt\tk%05d\t%s\n" % (n, b"y" * 600) for n in range(2000)))
        self.assertLess(self.file.stat().st_size - before, before // 2)

    # Crashes

    def assert_state(self, states, label):
        self.assertIn(self.right("dump"), [oracle.dump(state) for state in states], label)

    def test_a_crash_at_every_write_leaves_the_state_before_or_after(self):
        """The host may have written any part of what came after the last sync. A change syncs once at its end, and one that
        ends with a checkpoint also before that page."""
        chance, model = random.Random(3), {}
        for count, size in ((1, 5), (30, 200), (500, 200), (5000, 60), (40, 60), (1, 5000), (900, 300), (3, 3)):
            old, before = self.file.read_bytes() if model else b"", copy.deepcopy(model)
            self.batch(model, list(self.random_changes(chance, count, 3000, size)), options=("--memory", "1"))
            new = self.file.read_bytes()
            self.assertTrue(new.startswith(old))
            start = len(old) or PAGE
            steps = [start, len(new) - PAGE, len(new)] if new[len(new) - PAGE + 4] == oracle.CHECKPOINT else [start, len(new)]
            for a, b in zip(steps, steps[1:]):
                pages = range(a, b, PAGE)
                cuts = {a, a + 1, b - 1, *(chance.randrange(a, b) for _ in range(8)), *(chance.choice(pages) for _ in range(4))}
                for cut in cuts if a < b else ():
                    self.file.write_bytes(new[:cut])
                    self.assert_state([before], (count, "cut", cut))
                for round in range(8):
                    data = bytearray(new[:b])
                    for page in pages:
                        if chance.random() < (0.05 if round % 2 else 0.5):
                            lost = chance.choice([bytes(PAGE), chance.randbytes(PAGE), bytes(data[page:page + 512]).ljust(PAGE, b"\0")])
                            data[page:page + PAGE] = lost
                    self.file.write_bytes(data)
                    self.assert_state([before, model], (count, "lost", round))
                    # The next change cuts the rest off and goes on from there.
                    held = self.right("dump")
                    # No other table has a name so far back.
                    self.right("batch", given="put\t€\tnext\t1\n".encode())
                    self.assertEqual(self.right("dump"), held + "put\t€\tnext\t1\n".encode())
                    self.assertIn(b"unfinished change: 0", self.right("check"))
            self.file.write_bytes(new)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("strace"), "needs strace")
    def test_the_trees_are_on_the_disk_before_their_checkpoint(self):
        self.right("put", "t", "k", "v")
        trace = self.root / "trace"
        given = b"".join(b"put\tt\tkey%d\t%s\n" % (n, b"v" * 200) for n in range(8000))
        run = subprocess.run(["strace", "-e", "trace=openat,write,fsync,fdatasync", "-o", trace, self.folder / "native" / PROGRAM, "t.db", "batch"],
                             cwd=self.root, input=given, capture_output=True, timeout=300)
        if b"ptrace" in run.stderr.lower(): self.skipTest("strace may not trace here")
        self.assertEqual(run.returncode, 0, run.stderr)
        calls = trace.read_text()
        file = re.search(r'openat\(.*"t\.db", .*O_APPEND.*\) = (\d+)', calls)[1]
        did = re.findall(rf"^(write|fsync|fdatasync)\({file}\b.* = (\d+)$", calls, re.M)
        self.assertEqual([name.replace("fdata", "f") for name, _ in did][-3:], ["fsync", "write", "fsync"])
        self.assertEqual(int(did[-2][1]), PAGE)

    def test_damage_to_what_was_finished_is_told(self):
        for number in range(6): self.right("put", "t", f"k{number}", "v")
        whole = self.file.read_bytes()
        for page in range(1, 6):
            for at in (0, 5, 12, 40, PAGE - 1):
                data = bytearray(whole)
                data[page * PAGE + at] ^= 1
                self.file.write_bytes(data)
                for words in (("dump",), ("put", "t", "k", "v"), ("compact",), ("check",)):
                    self.assertEqual(self.run_store(*words), (2, b"", f"page {page} is damaged: a finished change is broken"))
                self.assertEqual(self.file.read_bytes(), data)

    def test_a_log_that_does_not_fit_together_is_told(self):
        for key in ("a", "b", "c"): self.right("put", "t", key, "v")
        whole = self.file.read_bytes()
        # Pages with a right checksum: of another checkpoint, of another change, without a start, and a start within a change.
        for blamed, changed in ((2, {2: ("<I", 12, 1)}), (2, {2: ("<Q", 16, 7)}), (1, {1: ("<B", 5, 2)}), (1, {1: ("<B", 5, 1), 2: ("<Q", 16, 1)})):
            data = bytearray(whole)
            for number, (form, at, value) in changed.items():
                struct.pack_into(form, data, number * PAGE + at, value)
                struct.pack_into("<I", data, number * PAGE, zlib.crc32(data[number * PAGE + 4:(number + 1) * PAGE]))
            self.file.write_bytes(data)
            for words in (("dump",), ("put", "t", "k", "v")):
                self.assertEqual(self.run_store(*words), (2, b"", f"page {blamed} is damaged: a finished change is broken"), changed)

    # Hostile files

    def test_wrong_pages_with_right_checksums_are_told(self):
        def store(*bodies, root, level=0, keys=1):
            """A file with a table t: the pages from page 1 on, the leaf that names the table, and the checkpoint."""
            pages = [oracle.checkpoint(0, 0, 0)]
            for kind, height, cells in bodies:
                body = cells if kind == oracle.VALUE else oracle.tree_body(cells)
                pages.append(oracle.seal(kind, len(pages), 0, 1, body, height, 0 if kind == oracle.VALUE else len(cells)))
            named = oracle.leaf_cell(b"t", struct.pack("<IIQ", root, level, keys))
            pages.append(oracle.seal(oracle.LEAF, len(pages), 0, 1, oracle.tree_body([named]), 0, 1))
            pages.append(oracle.checkpoint(len(pages), 0, 1, len(pages) - 1, 0, 1))
            return b"".join(pages)

        leaf, inner, value = (lambda *cells: (oracle.LEAF, 0, cells)), (lambda *cells: (oracle.INNER, 1, cells)), (lambda size: (oracle.VALUE, 0, b"v" * size))
        a, b = oracle.leaf_cell(b"a", b"1"), oracle.leaf_cell(b"b", b"2")
        far = lambda first, size=5000: leaf(oracle.far_cell(b"a", size, first))  # noqa: E731
        self.file.write_bytes(store(leaf(a), leaf(b), inner(oracle.inner_cell(1, b"a"), oracle.inner_cell(2, b"b")), root=3, level=1, keys=2))
        self.assertEqual(self.right("scan", "t"), b"a\t1\nb\t2\n")
        self.right("check")
        self.file.write_bytes(store(value(oracle.ROOM), value(5000 - oracle.ROOM), far(1), root=3))
        self.assertEqual(self.right("get", "t", "a"), b"v" * 5000 + b"\n")
        self.right("check")
        shape = "its cells are broken"
        for name, blamed, why, data in (
                ("an inner page that names itself", 2, shape, store(leaf(a), inner(oracle.inner_cell(2, b"a")), root=2, level=1)),
                ("an inner page that names page 0", 2, shape, store(leaf(a), inner(oracle.inner_cell(0, b"a")), root=2, level=1)),
                ("a value that starts at page 0", 3, shape, store(value(oracle.ROOM), value(5000 - oracle.ROOM), far(0), root=3)),
                ("a value that reaches its own leaf", 3, shape, store(value(oracle.ROOM), value(5000 - oracle.ROOM), far(2), root=3)),
                ("a far cell cut off at the end of the page", 1, shape,
                 store(leaf(*(oracle.leaf_cell(b"%04d" % n, b"x" * 990) for n in range(4)), oracle.far_cell(b"9" * 50, 5000, 1)[:46]), root=1, keys=5)),
                ("a value page of a wrong length", 2, "it is not the kind of page that belongs there", store(value(oracle.ROOM), value(10), far(1), root=3)),
                ("fewer keys than the root says", 1, "the number of keys is wrong", store(leaf(a), root=1, keys=2)),
                ("a key twice", 1, "its keys are not in order", store(leaf(a, a), root=1, keys=2)),
                ("a key before the key of its page", 1, "its keys are not in order", store(leaf(a), inner(oracle.inner_cell(1, b"b")), root=2, level=1)),
        ):
            with self.subTest(name):
                self.file.write_bytes(data)
                self.assertEqual(self.run_store("check"), (2, b"", f"page {blamed} is damaged: {why}"))
        # A scan does not know the bounds of a page, but it never goes back.
        self.file.write_bytes(store(leaf(b), leaf(a), inner(oracle.inner_cell(1, b"a"), oracle.inner_cell(2, b"b")), root=3, level=1, keys=2))
        self.assertEqual(self.run_store("scan", "t")[::2], (2, "page 2 is damaged: its keys are not in order"))

    def hostile_run(self, way, seed, count):
        chance = random.Random(seed)
        self.file.unlink(missing_ok=True)
        changes = [("put", b"t%d" % chance.randrange(3), b"k%d" % chance.randrange(3000), b"x" * chance.choice([3, 30, 30, 900, 9000])) for _ in range(1500)]
        self.right("batch", given=oracle.lines(changes), options=("--memory", "1"))
        self.right("batch", given=oracle.lines(changes[:200]))
        good = self.file.read_bytes()
        kinds = {}
        for number in range(len(good) // PAGE): kinds.setdefault(good[number * PAGE + 4], []).append(number)
        self.assertEqual(sorted(kinds), [oracle.CHECKPOINT, oracle.LEAF, oracle.INNER, oracle.VALUE, oracle.LOG])
        commands = (("check",), ("dump",), ("tables",), ("scan", "t1", "--from", "k2"), ("get", "t1", "k500"), ("count", "t0"), ("lookup", "t1"),
                    ("compact",), ("put", "t1", "k7", "w"), ("delete", "t0", "k1"), ("drop", "t2"), ("batch",))
        refused = 0
        for case in range(count):
            data = bytearray(good)
            number = chance.choice(kinds[chance.choice(sorted(kinds))])
            page = data[number * PAGE:(number + 1) * PAGE]
            for _ in range(chance.choice([1, 1, 2, 8])):
                at = chance.choice([chance.randrange(4, 32), chance.randrange(32, 80), chance.randrange(32, PAGE - 8)])
                form, value = chance.choice([("<B", chance.randrange(256)), ("<I", chance.choice([0, 1, number, len(good) // PAGE - 1, 2 ** 31, 2 ** 32 - 1])),
                                             ("<Q", chance.choice([0, 2 ** 62, 2 ** 64 - 1]))])
                struct.pack_into(form, page, at, value)
            struct.pack_into("<I", page, 0, zlib.crc32(page[4:]))
            data[number * PAGE:(number + 1) * PAGE] = page
            self.file.write_bytes(data)
            words = commands[case % len(commands)]
            given = {"batch": oracle.lines(changes[:300]), "lookup": b"k1\nk2\nk500\n"}.get(words[0], b"")
            status, _, said = self.run_store(*words, given=given, way=way)
            self.assertIn(status, (0, 1, 2), (case, words, said))
            self.assertEqual(status == 0, said == "" and status != 1, (case, words, said))
            refused += status == 2
            self.assertFalse((self.root / "t.db.lock").exists(), (case, words))
        # Most damage is in pages that a command does not read; this one says that some was met.
        self.assertGreater(refused, count // 10)

    def test_a_hostile_file_ends_in_an_error_and_never_in_a_trap(self):
        self.hostile_run("native", 1, 240)

    def test_files_that_are_not_ours(self):
        for data in (b"", b"x", bytes(PAGE), b"crank-kv 1\n" * 1000, bytes(random.Random(1).randbytes(3 * PAGE))):
            self.file.write_bytes(data)
            for words in (("tables",), ("put", "t", "k", "v"), ("compact",)):
                self.assertEqual(self.run_store(*words), (2, b"", "this is not a file of table_store"))
            self.assertEqual(self.file.read_bytes(), data)

    # Memory

    def test_a_file_larger_than_the_memory(self):
        count = 40_000
        given = b"".join(b"put\tt\tkey%06d\t%s\n" % (n, b"%06d" % n * 100) for n in range(count))
        for words in (("batch",), ("batch",), ("compact",)):
            self.right(*words, given=given if words == ("batch",) else b"", way="limited", options=("--memory", "1"))
            self.assertGreater(self.file.stat().st_size, 2 * LIMIT)
        self.assertEqual(self.right("dump", way="limited"), given)
        self.assertIn(b"keys in trees: %d\n" % count, self.right("check", way="limited"))
        self.assertEqual(self.right("count", "t", "--from", "key020000", way="limited"), b"20000\n")

    @unittest.skipUnless(sys.platform == "linux", "needs the sanitizers of clang on Linux")
    def test_the_sanitizers_find_nothing(self):
        folder = self.folder / "sanitized"
        folder.mkdir()
        subprocess.run(["clang", "-std=c11", "-O1", "-g", "-w", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        self.folder / "native/module.c", "-lm", "-o", folder / PROGRAM], check=True, capture_output=True, timeout=600)
        self.random_run(7, "sanitized", 4)
        self.hostile_run("sanitized", 2, 60)


if __name__ == "__main__":
    unittest.main()
