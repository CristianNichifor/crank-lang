"""A native watch round reads each tool, object and header by content, and a header only once."""
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.backends.c import native_build
from crank_lang.backends.shared import build_files


def digest(data): return sha256(data).hexdigest()


class FolderTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()

    def replace(self, path, data):
        """Put another file in place of path, with the same size and time."""
        before = path.stat()
        self.assertEqual(len(data), before.st_size)
        temporary = self.root / "replacement"
        temporary.write_bytes(data)
        os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
        temporary.replace(path)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)


class DigestTests(FolderTests):
    def test_sizes_around_the_buffer_limits(self):
        path = self.root / "file"
        for size in (0, 1, 4095, 4096, 4097, (1 << 18) - 1, 1 << 18, (1 << 18) + 1, (1 << 20) + 3):
            with self.subTest(size=size):
                data = (bytes(range(251)) * (size // 251 + 1))[:size]
                path.write_bytes(data)
                self.assertEqual(build_files.digest_file(path), digest(data))
                self.assertEqual(build_files.digest_file(str(path)), digest(data))

    def test_the_reported_size_does_not_limit_what_is_read(self):
        # A file can grow after it was asked for its size, and some file systems report none.
        path, data = self.root / "file", b"abc" * 5000
        path.write_bytes(data)
        for size in (0, 1, 1 << 30):
            with self.subTest(size=size), mock.patch.object(build_files.os, "fstat", return_value=SimpleNamespace(st_size=size)):
                self.assertEqual(build_files.digest_file(path), digest(data))

    def test_same_stamp_replacement_and_rollback_are_seen(self):
        tool = self.root / "clang"
        tool.write_bytes(b"compiler one")
        first = build_files.digest_file(tool)
        self.replace(tool, b"compiler two")
        self.assertEqual(build_files.digest_file(tool), digest(b"compiler two"))
        self.replace(tool, b"compiler one")
        self.assertEqual(build_files.digest_file(tool), first)

    def test_a_missing_file_is_an_error(self):
        with self.assertRaises(FileNotFoundError): build_files.digest_file(self.root / "none")


class CachedObjectTests(FolderTests):
    def setUp(self):
        super().setUp()
        self.object, self.receipt = self.root / "key.o", self.root / "key.json"
        self.header, self.local = self.root / "system.h", self.root / "local.h"
        self.object.write_bytes(b"object")
        self.header.write_bytes(b"header one")
        self.local.write_bytes(b"local one")
        self.write_receipt([(str(self.header), digest(b"header one")), ("local.h", digest(b"local one"))])

    def write_receipt(self, includes):
        self.receipt.write_text(json.dumps({"format": native_build.FORMAT, "key": "key", "object": digest(b"object"),
                                            "includes": includes}))

    def check(self, known=None):
        """(whether the object is valid, the names of the files that were read for it)."""
        read = []
        def record(path):
            read.append(Path(path).name)
            return build_files.digest_file(path)
        with mock.patch.object(native_build, "digest_file", side_effect=record):
            return native_build.cached_object_valid(self.object, self.receipt, "key", "runtime", known), read

    def test_a_header_of_this_build_is_not_read_again(self):
        self.assertEqual(self.check(), (True, ["key.o", "system.h", "local.h"]))
        self.assertEqual(self.check({str(self.header): digest(b"header one")}), (True, ["key.o", "local.h"]))

    def test_unknown_and_relative_headers_are_read(self):
        # The scan may have run in another folder, where the same relative name is another file.
        known = {"/elsewhere.h": digest(b"header one"), "local.h": digest(b"another file")}
        self.assertEqual(self.check(known), (True, ["key.o", "system.h", "local.h"]))

    def test_a_replaced_header_is_refused_and_its_rollback_accepted(self):
        def fresh(): return {str(self.header): build_files.digest_file(self.header)}
        self.assertTrue(self.check(fresh())[0])
        self.replace(self.header, b"header two")
        self.assertFalse(self.check(fresh())[0])
        self.assertFalse(self.check()[0])
        self.replace(self.header, b"header one")
        self.assertTrue(self.check(fresh())[0])

    def test_a_replaced_object_is_refused_and_its_rollback_accepted(self):
        known = {str(self.header): digest(b"header one")}
        self.replace(self.object, b"damage")
        self.assertFalse(self.check(known)[0])
        self.replace(self.object, b"object")
        self.assertTrue(self.check(known)[0])

    def test_a_damaged_list_of_headers_is_refused(self):
        for includes in ([(1, "digest")], [("local.h",)], 3):
            with self.subTest(includes=includes):
                self.write_receipt(includes)
                self.assertFalse(self.check({str(self.header): digest(b"header one")})[0])


if __name__ == "__main__":
    unittest.main()
