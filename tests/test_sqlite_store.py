"""The optional SQLite CLI against table_store, a byte-dict model and SQLite failures."""

from contextlib import closing
import csv
import io
import json
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import macos_sdk
from tests.sqlite_host import CLANG, PROGRAM, WINDOWS, sqlite_link_file, verify_sqlite_link

ROOT = Path(__file__).resolve().parents[1]
SQLITE = ROOT / "applications/sqlite_store"
TABLE = ROOT / "applications/table_store"

# Windows argv reaches Crank through UTF-16. Keep arbitrary bytes in the
# stream tests and use valid UTF-8 for keys passed on its command line.
LOW_KEY, HIGH_KEY = ("é".encode(), "界".encode()) if WINDOWS else (b"\x80", b"\xff")

BAD_CSV = b"expected a CSV record with exactly two fields"
BAD_KEY = b"a key is 1 to 512 bytes without control characters"
BAD_VALUE = b"a value is at most 1048576 bytes without a line end"

SCHEMA = """CREATE TABLE entries (
    name BLOB NOT NULL, key BLOB NOT NULL, value BLOB NOT NULL, PRIMARY KEY(name,key)
) STRICT, WITHOUT ROWID"""


def csv_bytes(rows):
    # Latin-1 maps each byte to one character for the standard CSV writer.
    text = io.StringIO(newline="")
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerows((key.decode("latin1"), value.decode("latin1")) for key, value in rows)
    return text.getvalue().encode("latin1")


def crank(*args):
    return subprocess.run(
        [sys.executable, ROOT / "crank", *args], cwd=ROOT, capture_output=True, timeout=300
    )


class StatementOwnershipTests(unittest.TestCase):
    def test_returned_statement_cannot_outlive_its_database(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = root / "applications/sqlite_store"
            project.mkdir(parents=True)
            for name in ("crank.toml", "crank.lock"):
                shutil.copyfile(SQLITE / name, project / name)
            for package in ("libraries/sqlite", "applications/store_cli"):
                shutil.copytree(ROOT / package, root / package)
            source = project / "main.crk"
            source.write_text('''import "sqlite:api"

fn escape() -> api.Error!api.Statement {
    mut heap = system_allocator()
    let db = try api.open(mut heap, ":memory:", true)
    return api.prepare(db, "SELECT ?1")
}

fn main() {}
''', encoding="utf-8")
            checked = crank("check", source, "--strict-unsafe", "--target", "native", "--json")
            self.assertEqual(checked.returncode, 1, checked.stderr)
            issues = json.loads(checked.stdout)["issues"]
            self.assertEqual([(issue["code"], issue["line"]) for issue in issues], [("E713", 6)])
            self.assertEqual(issues[0]["notes"][0]["line"], 5)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class SqliteParserTests(unittest.TestCase):
    def test_portable_commands_on_every_backend(self):
        checked = crank("test", SQLITE / "portable_checks.crk", "--backend", "all")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(checked.stdout.count(b"tests passed"), 4, checked.stdout)


class SqliteStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.library = sqlite_link_file()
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
        verify_sqlite_link(cls.builds / SQLITE.name, cls.library)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)

    def invoke(self, name, *args, data=b""):
        if WINDOWS:
            args = tuple(arg.decode("utf-8") if isinstance(arg, bytes) else arg for arg in args)
        return subprocess.run(
            [self.builds / name / PROGRAM, name + ".db", *args],
            cwd=self.directory, input=data, capture_output=True, timeout=30,
        )

    def agree(self, args, expected=b"", status=0, data=b""):
        for app in (SQLITE, TABLE):
            result = self.invoke(app.name, *args, data=data)
            self.assertEqual((result.returncode, result.stdout), (status, expected), (app.name, args, result.stderr))
            if status == 0:
                self.assertEqual(result.stderr, b"", (app.name, args))

    def check_store(self, *, error=None, name=SQLITE.name):
        """Check reads the existing store without creating or changing files."""
        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.directory.iterdir()}

        before = snapshot()
        result = self.invoke(name, "check")
        self.assertEqual(snapshot(), before)
        if error is None:
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"ok\n", b""))
        else:
            self.assertEqual((result.returncode, result.stdout), (2, b""), result.stderr)
            self.assertTrue(result.stderr.startswith(b"sqlite_store: "), result.stderr)
            self.assertIn(error, result.stderr)

    def test_check_does_not_initialize_missing_empty_or_unrelated_files(self):
        path = self.directory / "sqlite_store.db"
        self.check_store(error=b"SQLite")
        self.assertFalse(path.exists())
        path.touch()
        self.check_store(error=b"schema")
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE unrelated (n INTEGER)")
        self.check_store(error=b"schema")
        path.write_bytes(b"not a SQLite database" * 30)
        self.check_store(error=b"SQLite")

    def test_check_schema_even_when_sqlite_integrity_is_ok(self):
        path = self.directory / "sqlite_store.db"
        for ddl in (
            SCHEMA.replace("key BLOB", "key TEXT"),
            SCHEMA.replace("value BLOB NOT NULL", "value BLOB"),
            SCHEMA.replace("PRIMARY KEY(name,key)", "PRIMARY KEY(key,name)"),
            SCHEMA.replace("STRICT, ", ""),
            SCHEMA.replace(", WITHOUT ROWID", ""),
            SCHEMA.replace("value BLOB NOT NULL", "value BLOB NOT NULL, extra BLOB"),
        ):
            with self.subTest(ddl=ddl):
                with closing(sqlite3.connect(path)) as db:
                    db.execute("DROP TABLE IF EXISTS entries")
                    db.execute(ddl)
                    if "key TEXT" in ddl:
                        db.execute("INSERT INTO entries VALUES (x'61','key',x'62')")
                        db.commit()
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.check_store(error=b"schema")

    def test_check_validates_records_after_sqlite_integrity(self):
        path = self.directory / "sqlite_store.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute(SCHEMA)
            self.check_store()
            db.executemany("INSERT INTO entries VALUES (?,?,?)", [
                (b"a", b"first", b""),
                (("é" * 32).encode(), b"\xff" * 512, b"\0\xff\t\r" * (1 << 18)),
            ])
            db.commit()
            self.check_store()
            for field, invalid, diagnostic in (
                (0, [b"", b"bad\x7f", b"\xff", b"t" * 65], b"table"),
                (1, [b"", b"bad\t", b"k" * 513], b"key"),
                (2, [b"bad\n", b"v" * ((1 << 20) + 1)], b"value"),
            ):
                for bad in invalid:
                    with self.subTest(field=field, length=len(bad)):
                        row = [b"z", b"key", b"value"]
                        row[field] = bad
                        db.execute("INSERT INTO entries VALUES (?,?,?)", row)
                        db.commit()
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                        self.check_store(error=diagnostic)
                        db.execute("DELETE FROM entries WHERE name=? AND key=?", row[:2])
                        db.commit()
        self.check_store()

    def test_dump_rejects_non_replayable_rows_then_recovers_after_repair(self):
        path = self.directory / "sqlite_store.db"
        first = b"x" * 65536
        prefix = b"put\ta\tfirst\t" + first + b"\n"
        with closing(sqlite3.connect(path)) as db:
            db.execute(SCHEMA)
            db.execute("INSERT INTO entries VALUES (?,?,?)", (b"a", b"first", first))
            for row, diagnostic in (
                ((b"z\xff", b"k", b"v"), b"a table has a name of 1 to 64 bytes of UTF-8 without control characters"),
                ((b"z", b"k\t", b"v"), BAD_KEY),
                ((b"z", b"k", b"one\ntwo"), BAD_VALUE),
                ((b"z", b"k", b"x" * ((1 << 20) + 1)), BAD_VALUE),
            ):
                with self.subTest(diagnostic=diagnostic, length=len(row[2])):
                    db.execute("INSERT INTO entries VALUES (?,?,?)", row)
                    db.commit()
                    bad = self.invoke(SQLITE.name, "dump")
                    self.assertEqual((bad.returncode, bad.stderr), (2, b"sqlite_store: " + diagnostic + b"\n"))
                    self.assertEqual(bad.stdout, prefix)
                    db.execute("DELETE FROM entries WHERE name=? AND key=?", row[:2])
            db.execute("INSERT INTO entries VALUES (?,?,?)", (b"z", b"k", b"\0\t\xff"))
            db.commit()
        retry = self.invoke(SQLITE.name, "dump")
        self.assertEqual((retry.returncode, retry.stderr), (0, b""))
        self.assertEqual(retry.stdout, prefix + b"put\tz\tk\t\0\t\xff\n")
        replay = self.invoke(TABLE.name, "batch", data=retry.stdout)
        self.assertEqual((replay.returncode, replay.stderr), (0, b""))
        self.agree(("dump",), retry.stdout)

    def test_check_reports_integrity_failure_even_with_valid_entries(self):
        path = self.directory / "sqlite_store.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute(SCHEMA)
            # Build an index in reverse order. A fresh reader uses the
            # standard collation and can detect the inconsistent index.
            db.execute("CREATE TABLE other (word TEXT)")
            db.create_collation("NOCASE", lambda a, b: (a < b) - (a > b))
            db.execute("CREATE INDEX bad_order ON other(word COLLATE NOCASE)")
            db.execute("INSERT INTO other VALUES ('a'), ('b'), ('c')")
            db.commit()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertNotEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.check_store(error=b"integrity")

    def test_check_reads_committed_rows_and_reports_exclusive_lock(self):
        saved = self.invoke(SQLITE.name, "put", "fruit", "key", "before")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        path = self.directory / "sqlite_store.db"
        with closing(sqlite3.connect(path, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE entries SET value=x'0a'")
            # Closing another descriptor in this process could release the
            # SQLite lock. Avoid opening the database for a snapshot here.
            read = self.invoke(SQLITE.name, "check")
            self.assertEqual((read.returncode, read.stdout, read.stderr), (0, b"ok\n", b""))
            db.rollback()
            db.execute("BEGIN EXCLUSIVE")
            blocked = self.invoke(SQLITE.name, "check")
            self.assertEqual((blocked.returncode, blocked.stdout), (2, b""))
            self.assertIn(b"SQLite database is busy", blocked.stderr)
            db.rollback()
        self.check_store()
        with closing(sqlite3.connect(path, timeout=0)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(db.execute("SELECT value FROM entries").fetchall(), [(b"before",)])
            db.rollback()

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
        keys = [b"a", b"aa", b"b", b"b'", b"zzz", LOW_KEY, HIGH_KEY]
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
                rows = [(key, value) for key, value in sorted(entries.items()) if b"aa" <= key < HIGH_KEY][:3]
                limits = ("--to", HIGH_KEY, "--from", "aa", "--limit", "3")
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

    def test_import_csv_matches_python_rows_and_replays_across_stores(self):
        self.agree(("batch",), data=b"put\tt\tkeep\told\nput\tt\tdup\told\nput\tother\tdup\tuntouched\n")
        rows = [(b"key", b"value"), (b"dup", b"first"), (b"empty", b""),
                (b'key,"quoted"', b'comma, quote " and CR\r'), (b"\x80\xff", b"\0\xff\t"),
                (b"dup", b"last"), (b" spaced ", b"  ")]
        data = csv_bytes(rows).removesuffix(b"\r\n")
        self.agree(("import-csv", "t"), data=data)
        self.agree(("import-csv", "t"), data=b"")
        model = {(b"other", b"dup"): b"untouched", (b"t", b"keep"): b"old", (b"t", b"dup"): b"old"}
        for key, value in rows:
            model[b"t", key] = value
        expected = [(name, key, value) for (name, key), value in sorted(model.items())]
        dump = b"".join(b"put\t" + b"\t".join(row) + b"\n" for row in expected)
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            self.assertEqual(db.execute("SELECT name,key,value FROM entries ORDER BY name,key").fetchall(), expected)
        saved = {}
        for app in (SQLITE, TABLE):
            run = self.invoke(app.name, "dump")
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, dump, b""))
            saved[app.name] = run.stdout
        self.agree(("batch",), data=b"drop\tt\ndrop\tother\n")
        self.agree(("dump",))
        for source, target in ((SQLITE, TABLE), (TABLE, SQLITE)):
            run = self.invoke(target.name, "batch", data=saved[source.name])
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b"", b""))
        self.agree(("dump",), dump)

    def test_export_csv_matches_python_writer_and_round_trips_between_stores(self):
        rows = {b"\xff": b"\0\xff\t", b"key": b"value", b" spaced ": b"  ", b"empty": b"",
                b'a,"b"': b'quotes " and commas,', b"a": b"\r", b"aa": b"ends in CR\r",
                b"\x80": b"x" * 65535 + b',"', b"z": b"plain"}
        # Seed via batch so an error shared with the CSV importer cannot hide a mismatch.
        batch = b"".join(b"put\tt\t" + key + b"\t" + value + b"\n" for key, value in rows.items())
        self.agree(("batch",), data=batch + b"put\tother\tkey\tkeep\n")
        expected = csv_bytes(sorted(rows.items()))
        for source, target in ((TABLE, SQLITE), (SQLITE, TABLE)):
            with self.subTest(source=source.name):
                result = self.invoke(source.name, "export-csv", "t")
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                self.assertEqual(result.stdout, expected)
                copied = self.invoke(target.name, "import-csv", "copy", data=result.stdout)
                self.assertEqual((copied.returncode, copied.stdout, copied.stderr), (0, b"", b""))
        scan = b"".join(key + b"\t" + value + b"\n" for key, value in sorted(rows.items()))
        self.agree(("scan", "copy"), scan)
        self.agree(("export-csv", "other"), b"key,keep\r\n")
        self.agree(("export-csv", "absent"))

    def test_export_csv_ranges_match_byte_order_and_scan_after_changes(self):
        rows = {b"key%03d" % i: b"value,%d" % i for i in range(500)}
        rows.update({b"a": b"", b"a,b": b'"', b"aa": b"old", b"b": b"deleted",
                     LOW_KEY: b"\0\xff\t", HIGH_KEY: b"last"})
        batch = b"".join(b"put\tt\t" + key + b"\t" + value + b"\n" for key, value in reversed(rows.items()))
        self.agree(("batch",), data=batch + b"put\tother\taa\tuntouched\n")
        # Range selection must merge pending inserts, replacements and deletes with stored leaves.
        compact = self.invoke(TABLE.name, "compact")
        self.assertEqual((compact.returncode, compact.stdout, compact.stderr), (0, b"", b""))
        del rows[b"b"]
        rows[b"aa"] = b'after, "change"\r'
        rows[b"ab"] = b"x" * 65536 + b","
        changes = b"delete\tt\tb\nput\tt\taa\t" + rows[b"aa"] + b"\nput\tt\tab\t" + rows[b"ab"] + b"\n"
        self.agree(("batch",), data=changes)
        ordered = sorted(rows.items())
        for start, end, limit in (
            (b"", b"", 0), (b"", b"", (1 << 64) - 1), (b"a", b"aa", 9),
            (b"aa", b"key001", 2), (b"ab", b"ab", 1), (b"b", b"a", 10),
            (b"b", b"key001", 1), (b"key019!", b"key303", 400), (b"key097", b"key299", 12),
            (LOW_KEY, HIGH_KEY, 2), (HIGH_KEY, b"", 1), (HIGH_KEY + b"!", b"", 2),
        ):
            with self.subTest(start=start, end=end, limit=limit):
                selected = [(k, v) for k, v in ordered if k >= start and (not end or k < end)][:limit]
                flags = ("--to", end, "--limit", str(limit), "--from", start)
                self.agree(("export-csv", "t", *flags), csv_bytes(selected))
                self.agree(("scan", "t", *flags), b"".join(k + b"\t" + v + b"\n" for k, v in selected))
        self.agree(("export-csv", "t", "--limit", "2"), csv_bytes(ordered[:2]))
        self.agree(("export-csv", "t", "--from", "aa", "--from", LOW_KEY), csv_bytes(ordered[-2:]))
        self.agree(("export-csv", "missing", "--to", "z"))

    def test_export_csv_validates_only_selected_sqlite_rows(self):
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            db.execute(SCHEMA)
            db.executemany("INSERT INTO entries VALUES (?,?,?)", [
                (b"t", b"a" * 513, b"too long a key"),
                (b"t", b"b", b"valid"),
                (b"t", b"c", b"x" * ((1 << 20) + 1)),
            ])
            db.commit()
        for flags, expected in ((("--limit", "0"), b""),
                                (("--from", "b", "--to", "c"), b"b,valid\r\n"),
                                (("--from", "b", "--limit", "1"), b"b,valid\r\n")):
            result = self.invoke(SQLITE.name, "export-csv", "t", *flags)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, b""), flags)
        for start, reason in (("a", BAD_KEY), ("c", BAD_VALUE)):
            result = self.invoke(SQLITE.name, "export-csv", "t", "--from", start, "--limit", "1")
            self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b"", b"sqlite_store: " + reason + b"\n"))

    def test_export_csv_refuses_missing_store_and_bad_arguments_without_creating_files(self):
        for app in (SQLITE, TABLE):
            with self.subTest(app=app.name):
                missing = self.invoke(app.name, "export-csv", "t")
                self.assertEqual((missing.returncode, missing.stdout), (2, b""))
                self.assertTrue(missing.stderr.startswith(app.name.encode() + b": "), missing.stderr)
                for args in ((), ("t", "extra"), ("t", "--limit", "-1"), ("t", "--from"),
                             ("t", "--limit", str(1 << 64)), ("t", "--unknown", "a")):
                    usage = self.invoke(app.name, "export-csv", *args)
                    self.assertEqual((usage.returncode, usage.stdout), (2, b""))
                    self.assertIn(b"(scan | count | export-csv) TABLE [--from KEY] [--to KEY] [--limit N]", usage.stderr)
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_export_csv_reports_failure_during_a_flush_and_at_the_end(self):
        for size in (1, 65536):
            value = b"x" * size
            self.agree(("batch",), data=b"put\tt\tk\t" + value + b"\n")
            for app in (SQLITE, TABLE):
                # Use an ordinary file so Windows NUL cannot swallow the write.
                sink = self.directory / "readonly"
                sink.touch()
                with self.subTest(app=app.name, size=size), sink.open("rb") as readonly:
                    result = subprocess.run(
                        [self.builds / app.name / PROGRAM, app.name + ".db", "export-csv", "t"],
                        cwd=self.directory, stdin=subprocess.DEVNULL, stdout=readonly, stderr=subprocess.PIPE, timeout=30,
                    )
                    self.assertEqual((result.returncode, result.stderr),
                                     (2, app.name.encode() + b": output write failed\n"))
            self.agree(("export-csv", "t"), b"k," + value + b"\r\n")

    def test_export_csv_refuses_non_importable_rows_from_external_sqlite(self):
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            db.execute(SCHEMA)
            for key, value, reason in ((b"bad\tkey", b"v", b"a key is"), (b"k", b"bad\nvalue", b"a value is")):
                db.execute("INSERT INTO entries VALUES (?,?,?)", (b"t", key, value))
                db.commit()
                result = self.invoke(SQLITE.name, "export-csv", "t")
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(reason, result.stderr)
                db.execute("DELETE FROM entries")
                db.commit()

    def assert_csv_error(self, run, app, record, field, reason):
        prefix = f"{app.name}: record {record}, field {field}: ".encode()
        self.assertEqual((run.returncode, run.stdout, run.stderr), (2, b"", prefix + reason + b"\n"))

    def test_import_csv_limits_apply_to_decoded_bytes(self):
        name = "é" * 32
        key = b'"' * 512
        value = b'"' * (1 << 20)
        # Escaped quotes make the physical field twice the stored size.
        encoded = b'"' + key * 2 + b'","' + value * 2 + b'"'
        self.agree(("import-csv", name), data=encoded)
        self.agree(("export-csv", name), encoded + b"\r\n")
        self.agree(("get", name, key), value + b"\n")
        for field, reason, bad in ((1, BAD_KEY, b"k" * 513 + b",v"), (2, BAD_VALUE, b"k," + b"v" * ((1 << 20) + 1))):
            for app in (SQLITE, TABLE):
                with self.subTest(app=app.name, field=field):
                    run = self.invoke(app.name, "import-csv", name, data=b"new,temporary\n" + bad)
                    self.assert_csv_error(run, app, 2, field, reason)
            self.agree(("get", name, "new"), status=1)
        self.agree(("get", name, key), value + b"\n")

    def test_import_csv_rejects_malformed_rows_and_rolls_back(self):
        original = b"put\tt\tkey\tbefore\n"
        self.agree(("batch",), data=original)
        for app in (SQLITE, TABLE):
            run = self.invoke(app.name, "import-csv", "t", data=b',bad\nkey,ignored\n')
            self.assert_csv_error(run, app, 1, 1, BAD_KEY)
        self.agree(("dump",), original)
        for field, reason, cases in (
            (1, b"unterminated quoted CSV field", (b'"unfinished',)),
            (2, b"unterminated quoted CSV field", (b'a,"unfinished', b'a,"b\r\nunfinished')),
            (1, b"unexpected byte after a closing CSV quote", (b'"a"x,v',)),
            (2, b"unexpected byte after a closing CSV quote", (b'a,"b"x',)),
            (1, b"quote inside an unquoted CSV field", (b'a"b,v',)),
            (2, b"quote inside an unquoted CSV field", (b'a,b"c',)),
            (1, b"expected LF after CSV record CR", (b"a\r",)),
            (2, b"expected LF after CSV record CR", (b"a,b\r", b"a,b\rx")),
            (2, BAD_CSV, (b"\n", b"one", b'""\r\n')),
            (3, BAD_CSV, (b"a,b,c\n", b"a,b,", b'"a,b","c""d",e', b'a,"b\nc",extra')),
            (1, BAD_KEY, (b",v", b"bad\0key,v", b"x\x7f,v", b'"a\tb",v', b'"a\r\nb",v')),
            (2, BAD_VALUE, (b'a,"b\nc"', b'a,"b\r\nc"\r\n')),
        ):
            for bad in cases:
                for app in (SQLITE, TABLE):
                    with self.subTest(app=app.name, bad=bad):
                        run = self.invoke(app.name, "import-csv", "t", data=b"key,after\nnew,v\r\n" + bad)
                        self.assert_csv_error(run, app, 3, field, reason)
                        saved = self.invoke(app.name, "dump")
                        self.assertEqual((saved.returncode, saved.stdout, saved.stderr), (0, original, b""))

    def test_import_csv_record_positions_survive_split_crlf(self):
        # The first CRLF ends a record. The second is part of a quoted
        # value. Each pair spans two reads from a regular stdin file.
        original = b"put\tt\tkey\tbefore\n"
        self.agree(("batch",), data=original)
        block = 65536
        first = csv_bytes([(b"key", b"x" * (block - 5))])
        second = csv_bytes([(b"new", b"y" * (block - 7) + b'\r\n"more')])
        wire = first + second
        for split in (block, 2 * block):
            self.assertEqual(wire[split - 1:split + 1], b"\r\n")
        source = self.directory / "split.csv"
        for field, reason, data in ((2, BAD_VALUE, wire), (3, BAD_CSV, wire[:-2] + b",extra\r\n")):
            source.write_bytes(data)
            for app in (SQLITE, TABLE):
                with self.subTest(app=app.name, field=field), source.open("rb") as stream:
                    run = subprocess.run([self.builds / app.name / PROGRAM, app.name + ".db", "import-csv", "t"],
                                         cwd=self.directory, stdin=stream, capture_output=True, timeout=30)
                    self.assert_csv_error(run, app, 2, field, reason)
                    saved = self.invoke(app.name, "dump")
                    self.assertEqual((saved.returncode, saved.stdout, saved.stderr), (0, original, b""))
        self.agree(("import-csv", "t"), data=b"key,retry\r\n")
        self.agree(("get", "t", "key"), b"retry\n")

    def test_import_csv_rolls_back_sqlite_schema_and_failed_writes(self):
        many = b"".join(b"key%d,%s\n" % (n, b"v" * 500) for n in range(2500))
        bad = self.invoke(SQLITE.name, "import-csv", "t", data=many + b"wrong")
        self.assert_csv_error(bad, SQLITE, 2501, 2, BAD_CSV)
        with closing(sqlite3.connect(self.directory / "sqlite_store.db")) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema WHERE name='entries'").fetchall(), [])
            db.execute(SCHEMA)
            db.execute("""
                CREATE TRIGGER reject_csv BEFORE INSERT ON entries WHEN NEW.key = x'626164'
                BEGIN SELECT RAISE(ABORT, 'rejected'); END
            """)
        bad = self.invoke(SQLITE.name, "import-csv", "t", data=b"key,first\nbad,last")
        self.assertEqual((bad.returncode, bad.stdout), (2, b""))
        # A storage fault must not become a CSV syntax diagnostic.
        self.assertEqual(bad.stderr, b"sqlite_store: SQLite operation failed (code 19)\n")
        saved = self.invoke(SQLITE.name, "dump")
        self.assertEqual((saved.returncode, saved.stdout, saved.stderr), (0, b"", b""))
        self.check_store()

    def test_import_preserves_the_constraint_error_when_sqlite_already_rolled_back(self):
        path = self.directory / "sqlite_store.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute(SCHEMA)
            db.execute("""
                CREATE TRIGGER undo_csv BEFORE INSERT ON entries WHEN NEW.key = x'626164'
                BEGIN SELECT RAISE(ROLLBACK, 'rejected'); END
            """)
        before = self.invoke(SQLITE.name, "import-csv", "fruit", data=b"key,before\n")
        self.assertEqual((before.returncode, before.stdout, before.stderr), (0, b"", b""))
        # SQLite ends this transaction itself. A second ROLLBACK would mask code 19.
        bad = self.invoke(SQLITE.name, "import-csv", "fruit", data=b"key,after\nnew,value\nbad,last\n")
        self.assertEqual((bad.returncode, bad.stdout, bad.stderr),
                         (2, b"", b"sqlite_store: SQLite operation failed (code 19)\n"))
        saved = self.invoke(SQLITE.name, "dump")
        self.assertEqual((saved.returncode, saved.stdout, saved.stderr), (0, b"put\tfruit\tkey\tbefore\n", b""))
        retry = self.invoke(SQLITE.name, "import-csv", "fruit", data=b"key,retry\n")
        self.assertEqual((retry.returncode, retry.stdout, retry.stderr), (0, b"", b""))
        actual = self.invoke(SQLITE.name, "get", "fruit", "key")
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr), (0, b"retry\n", b""))
        self.check_store()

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

    @unittest.skipIf(WINDOWS, "requires the POSIX Clang sanitizer toolchain")
    def test_native_sanitizers_on_binary_batch_and_rollback(self):
        sanitized = self.builds / "sanitized"
        sanitized.mkdir()
        sdk = ["-isysroot", macos_sdk()] if sys.platform == "darwin" else []
        checked = subprocess.run(
            [CLANG, *sdk, "-std=c11", "-O1", "-g", "-w", "-fsanitize=address,undefined",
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
        self.check_store(name="sanitized")
        actual = self.invoke("sanitized", "scan", "a")
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr), (0, b"b\t\0\xff\nc\t\n", b""))

        with closing(sqlite3.connect(self.directory / "sanitized.db")) as db:
            db.execute("UPDATE entries SET value=x'0a'")
            db.commit()
        self.check_store(name="sanitized", error=b"value")
