"""The optional doc-site index persists page metadata across processes."""

import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing

from applications.doc_site import oracle
from crank_lang.frontend.lockfile import bytes_digest, read_lock
from tests.sqlite_host import CLANG, NATIVE, PROGRAM, WINDOWS, sqlite_link_file, verify_sqlite_link

ROOT = Path(__file__).resolve().parents[1]
DOC_SITE = ROOT / "applications/doc_site"
INDEX = DOC_SITE / "index"
SQLITE = ROOT / "libraries/sqlite"


def crank(*args, env=None):
    return subprocess.run([sys.executable, ROOT / "crank", *map(str, args)], cwd=ROOT, capture_output=True,
                          text=True, env=env, timeout=300)


def model(pages):
    """Derive the index with the independent Markdown parser used by the site tests."""
    records = []
    for path, raw in sorted(pages.items()):
        text, _ = oracle.clean(raw)
        headings = oracle.headings_in(oracle.blocks(text))
        words = [oracle.words_of(heading.text) for heading in headings]
        title = next((word for heading, word in zip(headings, words) if heading.data == 1), path)
        detail = [dict(level=heading.data, id=anchor, text=word)
                  for heading, word, anchor in zip(headings, words, oracle.names_of(words))]
        records.append(dict(path=path, title=title, headings=detail))
    return records


class DocSiteIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        library = sqlite_link_file()
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        output = Path(scratch.name) / "out"
        result = crank("build", INDEX / "main.crk", "--target", "native", "--release", "-o", output)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.program = output / PROGRAM
        verify_sqlite_link(output, library)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        # SQLite opens with NOFOLLOW. macOS may spell the temporary root via /var.
        self.folder = Path(scratch.name).resolve(strict=True)
        self.source = self.folder / "source"
        self.source.mkdir()
        self.db = self.folder / "index.sqlite"

    def write(self, name, content):
        file = self.source / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)

    def run_index(self, *args, code=0):
        result = subprocess.run([self.program, *map(str, args)], cwd=self.folder, capture_output=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def refresh(self, db=None, code=0):
        return self.run_index("refresh", self.source, db or self.db, code=code)

    def listed(self, db=None):
        return self.run_index("list", db or self.db).stdout

    def contents(self, db=None):
        with closing(sqlite3.connect(db or self.db)) as connection:
            return connection.execute("SELECT path, source, metadata FROM pages ORDER BY path").fetchall()

    def assert_matches(self, pages):
        expected = model(pages)
        self.assertEqual([json.loads(line) for line in self.listed().splitlines()], expected)
        self.assertEqual([(path, source) for path, source, _ in self.contents()],
                         [(path.encode(), raw) for path, raw in sorted(pages.items())])

    def test_refresh_matches_rebuild_after_edits_moves_and_deletions(self):
        # Windows filenames cannot contain a double quote.
        moved = "deep/space é.md" if WINDOWS else 'deep/quote"é.md'
        pages = {
            "a.md": b"# A *title*\n## Repeat\n## Repeat\n",
            "empty.md": b"",
            "deep/b.md": b"\xef\xbb\xbfSetext\r\n======\r\n## \xff x\0\n",
            moved: b"> ## Quoted\n",
        }
        for name, content in pages.items():
            self.write(name, content)
        self.write(".hidden.md", b"# Hidden\n")
        self.write(".secret/hidden.md", b"# Hidden folder\n")
        self.write("asset.txt", b"# Asset\n")
        if not WINDOWS:  # Symlink creation can require a privilege on Windows.
            (self.source / "link.md").symlink_to(self.source / "a.md")
        self.refresh()
        self.assert_matches(pages)
        # Fail if the refresh attempts to overwrite any unchanged page.
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("""
                CREATE TRIGGER preserve_unchanged BEFORE UPDATE ON pages WHEN OLD.source = NEW.source
                BEGIN SELECT RAISE(ABORT, 'rewrote an unchanged page'); END
            """)
        self.refresh()
        self.assert_matches(pages)

        original = (self.source / "a.md").stat()
        pages["a.md"] = pages["a.md"].replace(b"A *title*", b"B *title*")
        self.write("a.md", pages["a.md"])
        os.utime(self.source / "a.md", ns=(original.st_atime_ns, original.st_mtime_ns))
        (self.source / "empty.md").unlink()
        del pages["empty.md"]
        (self.source / moved).rename(self.source / "moved.md")
        pages["moved.md"] = pages.pop(moved)
        self.write("new.md", b"# New\n")
        pages["new.md"] = b"# New\n"
        self.refresh()
        self.assert_matches(pages)
        fresh = self.folder / "fresh.sqlite"
        self.refresh(fresh)
        self.assertEqual(self.listed(), self.listed(fresh))
        self.assertEqual(self.contents(), self.contents(fresh))
        for name in pages:
            (self.source / name).unlink()
        self.refresh()
        self.assert_matches({})

    def test_list_folder_returns_only_descendants_in_path_order_from_the_snapshot(self):
        pages = {name: b"# Heading" for name in (
            "guide.md", "guide0/near.md", "guide-old/old.md", "guide/z.md",
            "guide/ref%_/one.md", "guide/refXX/two.md", "guide/ref%_/sub/three.md",
        )}
        for name, content in pages.items():
            self.write(name, content)
        self.refresh()
        before = self.db.read_bytes()
        shutil.rmtree(self.source)
        for folder in ("guide", "guide/ref%_", "Guide", "missing", "guide/z.md"):
            with self.subTest(folder=folder):
                result = self.run_index("list", self.db, folder)
                expected = model({k: v for k, v in pages.items() if k.startswith(folder + "/")})
                self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], expected)
                self.assertEqual(result.stderr, "")
        self.assert_matches(pages)
        self.assertEqual(self.db.read_bytes(), before)

    def test_list_rejects_malformed_folders_and_extra_arguments(self):
        self.refresh()
        for args in (("",), (".",), ("../docs",), ("/docs",), ("a//b",), ("docs/",), ("docs", "extra")):
            with self.subTest(args=args):
                result = self.run_index("list", self.db, *args, code=2)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.startswith("doc_site_index: "))

    def test_check_reports_byte_changes_in_path_order_without_refreshing(self):
        self.write("a.md", b"# A\nold body")
        self.write("b.md", b"# B")
        self.write("same.md", b"")
        self.refresh()
        before = self.db.read_bytes()
        self.assertEqual(self.run_index("check", self.source, self.db).stdout, "")
        # These edits leave the title, headings, file size and timestamp unchanged.
        original = (self.source / "a.md").stat()
        self.write("a.md", b"# A\nnew body")
        os.utime(self.source / "a.md", ns=(original.st_atime_ns, original.st_mtime_ns))
        (self.source / "b.md").unlink()
        added = "nested/é.md" if WINDOWS else 'nested/"é.md'
        self.write(added, b"")
        self.write(".hidden.md", b"")
        self.write("asset.txt", b"")
        result = self.run_index("check", self.source, self.db, code=1)
        self.assertEqual(result.stderr, "")
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"path": "a.md", "status": "changed"},
            {"path": "b.md", "status": "removed"},
            {"path": added, "status": "added"},
        ])
        self.assertEqual(self.db.read_bytes(), before)
        self.refresh()
        self.assertEqual(self.run_index("check", self.source, self.db).stdout, "")

    def test_refresh_repairs_unreadable_metadata_without_rewriting_healthy_pages(self):
        pages = {"a.md": b"", "b.md": b"# B", "c.md": b"# C"}
        for path, source in pages.items():
            self.write(path, source)
        self.refresh()
        healthy = self.contents()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE pages SET metadata = ? WHERE path = ?", (b"", b"a.md"))
            db.execute("UPDATE pages SET metadata = CAST(metadata AS TEXT) WHERE path = ?", (b"b.md",))
            db.execute("""
                CREATE TRIGGER preserve_healthy BEFORE UPDATE ON pages WHEN OLD.path = CAST('c.md' AS BLOB)
                BEGIN SELECT RAISE(ABORT, 'rewrote a healthy page'); END
            """)
            db.commit()
        damaged = self.contents()
        listed = self.run_index("list", self.db, code=2)
        self.assertEqual(listed.stdout, "")
        self.assertIn("run refresh", listed.stderr)
        result = self.run_index("check", self.source, self.db, code=1)
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"path": "a.md", "status": "changed"},
            {"path": "b.md", "status": "changed"},
        ])
        self.assertEqual(self.contents(), damaged)
        self.refresh()
        self.assertEqual(self.contents(), healthy)
        self.assert_matches(pages)
        self.assertEqual(self.run_index("check", self.source, self.db).stdout, "")

    def test_check_does_not_create_a_missing_index(self):
        result = self.run_index("check", self.source, self.db, code=2)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.db.exists())

    def test_failed_refresh_leaves_the_previous_index_readable(self):
        self.write("a.md", b"# Before\n")
        self.write("old.md", b"# Kept\n")
        self.refresh()
        before = self.contents()
        (self.source / "old.md").unlink()
        self.write("a.md", b"# Changed\n")
        if WINDOWS:
            # Control bytes are illegal in Windows filenames. A byte-range
            # lock denies reads while leaving the source visible to the walk.
            import msvcrt
            invalid = "z-locked.md"
            self.write(invalid, b"# Locked page\n")
            with (self.source / invalid).open("r+b") as locked:
                msvcrt.locking(locked.fileno(), msvcrt.LK_NBLCK, 1)
                checked = self.run_index("check", self.source, self.db, code=2)
                self.assertTrue(self.refresh(code=2).stderr.startswith("doc_site_index: z-locked.md: "))
        else:
            invalid = "z\ninvalid.md"
            self.write(invalid, b"# Invalid path segment\n")
            checked = self.run_index("check", self.source, self.db, code=2)
            self.assertEqual(self.refresh(code=2).stderr, "doc_site_index: z?invalid.md: invalid path segment\n")
        self.assertEqual(checked.stdout, "")
        self.assertTrue(checked.stderr.startswith("doc_site_index: z"))
        self.assertEqual(self.contents(), before)
        (self.source / invalid).unlink()
        self.refresh()
        self.assert_matches({"a.md": b"# Changed\n"})

    def test_busy_commit_rolls_back_refresh_and_allows_retry(self):
        self.write("a.md", b"# Before\n")
        self.write("old.md", b"# Kept\n")
        self.refresh()
        before = self.contents()
        self.write("a.md", b"# After\n")
        (self.source / "old.md").unlink()

        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
            reader.execute("BEGIN")
            reader.execute("SELECT metadata FROM pages").fetchall()
            self.assertEqual(self.refresh(code=2).stderr, "doc_site_index: SQLite database is busy\n")
            self.assertEqual(self.contents(), before)
            reader.rollback()

        self.refresh()
        self.assert_matches({"a.md": b"# After\n"})

    def test_database_argument_is_a_filesystem_path(self):
        self.write("a.md", b"# Persistent\n")
        names = ["relative file.sqlite", str(self.folder / "absolute é.sqlite")]
        if not WINDOWS:  # Windows forbids colons and question marks in filenames.
            names.extend((":memory:", "file:memory?mode=memory"))
        for name in names:
            with self.subTest(name=name):
                self.refresh(name)
                self.assertTrue((self.folder / name).is_file())
                self.assertEqual([json.loads(line) for line in self.listed(name).splitlines()],
                                 model({"a.md": b"# Persistent\n"}))

    def test_refresh_uses_named_columns_after_an_external_table_rebuild(self):
        self.write("old.md", b"# Old")
        self.refresh()
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                ALTER TABLE pages RENAME TO previous;
                CREATE TABLE pages (metadata BLOB NOT NULL, path BLOB PRIMARY KEY, source BLOB NOT NULL) WITHOUT ROWID;
                INSERT INTO pages SELECT metadata, path, source FROM previous;
                DROP TABLE previous;
            """)
        pages = {"old.md": b"# Changed", "added.md": b"# Added"}
        for path, source in pages.items():
            self.write(path, source)
        self.refresh()
        self.assert_matches(pages)
        self.assertEqual(self.run_index("check", self.source, self.db).stdout, "")

    def test_matching_header_cannot_hide_an_incompatible_pages_table(self):
        self.write("a.md", b"# Original")
        self.refresh()
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                ALTER TABLE pages RENAME TO previous;
                CREATE TABLE pages (path BLOB PRIMARY KEY, body BLOB NOT NULL, metadata BLOB NOT NULL) WITHOUT ROWID;
                INSERT INTO pages SELECT path, source, metadata FROM previous;
                DROP TABLE previous;
            """)
        (self.source / "a.md").unlink()
        before = self.db.read_bytes()
        for args in (("list", self.db), ("check", self.source, self.db), ("refresh", self.source, self.db)):
            with self.subTest(command=args[0]):
                result = self.run_index(*args, code=2)
                self.assertEqual(result.stdout, "")
                self.assertIn("database is not a doc_site index", result.stderr)
                self.assertEqual(self.db.read_bytes(), before)

    def test_refuses_a_foreign_database_and_leaves_it_intact(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        before = self.db.read_bytes()
        self.assertIn("database is not a doc_site index", self.refresh(code=2).stderr)
        self.assertIn("database is not a doc_site index", self.run_index("list", self.db, code=2).stderr)
        self.assertIn("database is not a doc_site index", self.run_index("check", self.source, self.db, code=2).stderr)
        self.assertEqual(self.db.read_bytes(), before)


class DocSiteIndexDependencyTests(unittest.TestCase):
    def test_index_pins_its_wrapper_and_c_input_manifest(self):
        locked = read_lock(INDEX / "crank.lock")["sqlite"]
        self.assertEqual(locked["files"]["api.crk"], bytes_digest((SQLITE / "api.crk").read_bytes()))
        self.assertEqual(locked["inputs"]["c-inputs.toml"], bytes_digest((SQLITE / "c-inputs.toml").read_bytes()))
        if not NATIVE:
            return
        with tempfile.TemporaryDirectory() as scratch:
            app = Path(scratch) / "applications/doc_site"
            lib = Path(scratch) / "libraries/sqlite"
            shutil.copytree(DOC_SITE, app)
            shutil.copytree(SQLITE, lib)
            with (lib / "c-inputs.toml").open("a") as manifest:
                manifest.write("\n# Changed after locking.\n")
            result = crank("check", app / "index/main.crk", "--target", "native", "--unlocked")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("E802", result.stderr)
            self.assertIn("sqlite:c-inputs.toml", result.stderr)

    @unittest.skipUnless(NATIVE, "needs a supported native host and Clang")
    def test_missing_sqlite_stops_the_index_build_but_not_the_site(self):
        with tempfile.TemporaryDirectory() as scratch:
            area = Path(scratch)
            if WINDOWS:
                # Python enumerates Windows environment keys in uppercase.
                env = {**os.environ, "WINDOWSSDKDIR": str(area)}
            elif sys.platform == "darwin":
                # Only the index resolution sees the empty SDK. Building the
                # independent site still needs the actual SDK for libc.
                env = {**os.environ, "SDKROOT": str(area)}
            else:
                clang = area / "clang"
                clang.write_text('#!/bin/sh\nif [ "$1" = "-print-file-name=libsqlite3.so" ]; then\n'
                                 '    echo libsqlite3.so\n    exit 0\nfi\n'
                                 f'exec {shlex.quote(CLANG)} "$@"\n')
                clang.chmod(0o755)
                env = {**os.environ, "PATH": f"{scratch}{os.pathsep}{os.environ['PATH']}"}
            result = crank("build", INDEX / "main.crk", "--target", "native", "-o", area / "index", env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("E824", result.stderr)
            if WINDOWS or sys.platform == "darwin":
                self.assertIn("winsqlite3.lib" if WINDOWS else "libsqlite3.tbd", result.stderr)
                env = None
            else:
                self.assertIn("libsqlite3.so", result.stderr)
                self.assertIn("libsqlite3-dev", result.stderr)
            output = area / "site"
            result = crank("build", DOC_SITE / "main.crk", "--target", "native", "--release", "-o", output, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            build = json.loads((output / "build.json").read_text())
            self.assertFalse(any(entry["name"] == "sqlite3" for entry in build.get("c_inputs", [])))
