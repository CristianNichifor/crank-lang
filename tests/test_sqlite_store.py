"""The optional SQLite CLI against table_store, a byte-dict model and SQLite failures."""

from contextlib import closing
from pathlib import Path
import platform
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SQLITE = ROOT / "applications/sqlite_store"
TABLE = ROOT / "applications/table_store"
NATIVE = sys.platform == "linux" and platform.machine() in ("x86_64", "aarch64")


def crank(*args):
    return subprocess.run(
        [sys.executable, ROOT / "crank", *args], cwd=ROOT, capture_output=True, timeout=300
    )


@unittest.skipUnless(NATIVE, "needs a native Linux x86-64 or ARM64 host")
class SqliteStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clang = shutil.which("clang")
        if not cls.clang:
            raise unittest.SkipTest("needs clang")
        probe = subprocess.run(
            [cls.clang, "-print-file-name=libsqlite3.so"], capture_output=True, text=True, timeout=30
        )
        cls.library = Path(probe.stdout.strip())
        if probe.returncode or not cls.library.is_absolute() or not cls.library.is_file():
            raise unittest.SkipTest("needs the SQLite development library (libsqlite3.so)")
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.builds = Path(scratch.name)
        for app in (SQLITE, TABLE):
            result = crank(
                "build", app / "main.crk", "--target", "native", "--release",
                "--strict-unsafe", "-o", cls.builds / app.name
            )
            if result.returncode:
                raise AssertionError(result.stderr.decode())

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)

    def invoke(self, name, *args, data=b""):
        return subprocess.run(
            [self.builds / name / "program", name + ".db", *args],
            cwd=self.directory, input=data, capture_output=True, timeout=30,
        )

    def agree(self, args, expected=b"", status=0, data=b""):
        for app in (SQLITE, TABLE):
            result = self.invoke(app.name, *args, data=data)
            self.assertEqual((result.returncode, result.stdout), (status, expected), (app.name, args, result.stderr))
            if status == 0:
                self.assertEqual(result.stderr, b"", (app.name, args))

    def test_commands_match_table_store_and_a_byte_dict(self):
        self.agree(("get", "fruit", "missing"), status=2)
        self.agree(("put", "fruit", "key", "first"))
        self.agree(("put", "fruit", "key", "second"))
        self.agree(("get", "fruit", "key"), b"second\n")
        self.agree(("delete", "fruit", "key"))
        self.agree(("delete", "fruit", "key"), status=1)
        self.agree(("drop", "fruit"), status=1)

        rng = random.Random(371)
        names = [b"a", b"b'--", "árbol".encode()]
        keys = [b"a", b"aa", b"b", b"b'", b"zzz", b"\x80", b"\xff"]
        values = [b"", b"\0\xff\t", b"\t\t", b";--", b"large" * 14000]
        model = {name: {} for name in names}
        for turn in range(10):
            records = []
            for _ in range(35):
                name, key = rng.choice(names), rng.choice(keys)
                which = rng.randrange(6)
                if which == 0:
                    records.append(b"drop\t" + name)
                    model[name].clear()
                elif which == 1:
                    records.append(b"delete\t" + name + b"\t" + key)
                    model[name].pop(key, None)
                else:
                    value = rng.choice(values)
                    records.append(b"\t".join((b"put", name, key, value)))
                    model[name][key] = value
            ending = b"\n" if turn % 2 else b""
            self.agree(("batch",), data=b"\n".join(records) + ending)
            dump = b"".join(
                b"\t".join((b"put", name, key, value)) + b"\n"
                for name, entries in sorted(model.items()) for key, value in sorted(entries.items())
            )
            self.agree(("dump",), dump)
            tables = b"".join(b"%s\t%d\n" % (name, len(entries)) for name, entries in sorted(model.items()) if entries)
            self.agree(("tables",), tables)
            for name, entries in model.items():
                rows = [(key, value) for key, value in sorted(entries.items()) if b"aa" <= key < b"\xff"][:3]
                limits = ("--to", b"\xff", "--from", "aa", "--limit", "3")
                self.agree(("scan", name, *limits), b"".join(key + b"\t" + value + b"\n" for key, value in rows))
                self.agree(("count", name, *limits), b"%d\n" % len(rows))
                self.agree(("count", name, "--limit", "0"), b"0\n")
                looked = [key for key in keys if key in entries]
                lookup = b"".join(key + b"\t" + entries[key] + b"\n" for key in looked)
                self.agree(("lookup", name), lookup, int(looked != keys), data=b"\n".join(keys))
                for key in (keys[turn % len(keys)], b"never-present"):
                    if key in entries:
                        self.agree(("get", name, key), entries[key] + b"\n")
                    else:
                        self.agree(("get", name, key), status=1)

    def test_malformed_batch_leaves_no_changes(self):
        self.agree(("put", "fruit", "key", "before"))
        self.agree(("batch",), status=2, data=b"put\tfruit\tkey\tafter\nput\tfruit\n")
        self.agree(("get", "fruit", "key"), b"before\n")

    def test_batch_size_boundary_matches_table_store(self):
        table = ("é" * 32).encode()
        key = b"k" * 512
        value = b"\0\xff\t" * ((1 << 20) // 3) + b"x"
        prefix = b"\t".join((b"put", table, key, b""))
        self.agree(("batch",), data=prefix + value)
        self.agree(("get", table, key), value + b"\n")
        self.agree(("batch",), status=2, data=prefix + b"changed\n" + prefix + value + b"!")
        self.agree(("get", table, key), value + b"\n")

    def test_overlong_first_batch_rolls_back_schema_and_data(self):
        valid = b"put\tfruit\tkey\tbefore\n"
        bad = self.invoke(SQLITE.name, "batch", data=valid + b"x" * (2 << 20))
        self.assertEqual((bad.returncode, bad.stdout), (2, b""))
        self.assertEqual(bad.stderr.splitlines(), [
            b"sqlite_store: line 2: a line is longer than any change can be",
            b"sqlite_store: nothing of the batch was kept",
        ])
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema WHERE name = 'entries'").fetchall(), [])

        saved = self.invoke(SQLITE.name, "batch", data=valid)
        self.assertEqual((saved.returncode, saved.stderr), (0, b""))
        actual = self.invoke(SQLITE.name, "dump")
        self.assertEqual((actual.returncode, actual.stdout), (0, valid))

    def test_failed_sqlite_write_rolls_back_preceding_changes(self):
        saved = self.invoke(SQLITE.name, "put", "fruit", "key", "before")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            db.execute("""
                CREATE TRIGGER reject_insert BEFORE INSERT ON entries
                WHEN NEW.key = x'626c6f636b6564'
                BEGIN SELECT RAISE(ABORT, 'rejected'); END
            """)
        bad = self.invoke(SQLITE.name, "batch", data=b"put\tfruit\tkey\tafter\nput\tfruit\tblocked\tvalue\n")
        self.assertEqual((bad.returncode, bad.stdout), (2, b""))
        self.assertIn(b"line 2: SQLite operation failed (code 19)", bad.stderr)
        actual = self.invoke(SQLITE.name, "dump")
        self.assertEqual((actual.returncode, actual.stdout), (0, b"put\tfruit\tkey\tbefore\n"))

    def test_busy_writer_and_busy_commit_leave_no_changes(self):
        saved = self.invoke(SQLITE.name, "put", "fruit", "key", "before")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            db.execute("BEGIN IMMEDIATE")
            blocked = self.invoke(SQLITE.name, "put", "fruit", "key", "blocked")
            self.assertEqual((blocked.returncode, blocked.stdout), (2, b""))
            self.assertIn(b"SQLite database is busy", blocked.stderr)
            db.rollback()

            db.execute("BEGIN")
            db.execute("SELECT value FROM entries").fetchall()
            commit = self.invoke(SQLITE.name, "batch", data=b"put\tfruit\tkey\tafter\n")
            self.assertEqual((commit.returncode, commit.stdout), (2, b""))
            self.assertEqual(commit.stderr, b"sqlite_store: SQLite database is busy\n")
            db.rollback()
        actual = self.invoke(SQLITE.name, "get", "fruit", "key")
        self.assertEqual((actual.returncode, actual.stdout), (0, b"before\n"))

    def test_failed_native_calls_release_allocations(self):
        checked = crank("test", SQLITE / "checks.crk", "--backend", "native", "--strict-unsafe")
        self.assertEqual(checked.returncode, 0, checked.stdout.decode() + checked.stderr.decode())

    def test_native_sanitizers_on_binary_batch_and_rollback(self):
        sanitized = self.builds / "sanitized"
        sanitized.mkdir()
        checked = subprocess.run(
            [self.clang, "-std=c11", "-O1", "-g", "-w", "-fsanitize=address,undefined",
             "-fno-sanitize-recover=all", self.builds / SQLITE.name / "module.c",
             self.library, "-lm", "-o", sanitized / "program"],
            cwd=ROOT, capture_output=True, timeout=300,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr.decode())
        written = self.invoke("sanitized", "batch", data=b"put\ta\tb\t\0\xff\nput\ta\tc\t\n")
        self.assertEqual((written.returncode, written.stderr), (0, b""))
        rejected = self.invoke("sanitized", "batch", data=b"put\ta\tb\twrong\ninvalid\n")
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertEqual(rejected.stderr.splitlines()[-1], b"sqlite_store: nothing of the batch was kept")
        actual = self.invoke("sanitized", "scan", "a")
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr), (0, b"b\t\0\xff\nc\t\n", b""))
