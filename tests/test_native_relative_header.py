"""A reused unit with its own includes does not read the common header again where the scan read it."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.backends.c import native_build
from crank_lang.backends.shared import build_files


def digest(data): return sha256(data).hexdigest()


class RelativeHeaderTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()
        self.cache, self.staged = self.root / "out", self.root / "staged"
        self.cache.mkdir()
        self.staged.mkdir()
        self.object, self.receipt = self.cache / "key.o", self.cache / "key.json"
        self.system = self.root / "system.h"
        self.object.write_bytes(b"object")
        self.system.write_bytes(b"system")
        (self.cache / "common.h").write_bytes(b"common one")
        (self.cache / "unit.c").write_bytes(b"unit")
        self.receipt.write_text(json.dumps({
            "format": native_build.FORMAT, "key": "key", "object": digest(b"object"),
            "includes": [("unit.c", digest(b"unit")), ("common.h", digest(b"common one")),
                         (str(self.system), digest(b"system"))]}))
        # What the scan of this build read: the common header by its bare name, and the system header.
        self.known = {"common.h": digest(b"common one"), str(self.system): digest(b"system")}

    def check(self, known, folder=None):
        """(whether the object is valid, the names of the files that were read for it)."""
        read = []

        def record(path):
            read.append(Path(path).name)
            return build_files.digest_file(path)
        with mock.patch.object(native_build, "digest_file", side_effect=record):
            return native_build.cached_object_valid(self.object, self.receipt, "key", "runtime", known, folder=folder), read

    def test_the_scanned_header_is_not_read_again_in_the_folder_of_the_scan(self):
        # The unit's own source was not scanned, so it is still read.
        self.assertEqual(self.check(self.known, self.cache), (True, ["key.o", "unit.c"]))
        self.assertEqual(self.check(self.known, str(self.cache)), (True, ["key.o", "unit.c"]))

    def test_without_the_folder_of_the_scan_a_relative_header_is_read(self):
        self.assertEqual(self.check(self.known), (True, ["key.o", "unit.c", "common.h"]))
        self.assertEqual(self.check(None, self.cache), (True, ["key.o", "unit.c", "common.h", "system.h"]))
        self.assertEqual(self.check({}, self.cache), (True, ["key.o", "unit.c", "common.h", "system.h"]))

    def test_a_scan_in_another_folder_says_nothing_of_the_header_of_the_object(self):
        # A staged build scans its own copy. The one beside the reused object is read, whatever the scan found.
        (self.staged / "common.h").write_bytes(b"another file")
        known = {**self.known, "common.h": digest(b"another file")}
        self.assertEqual(self.check(known, self.staged), (True, ["key.o", "unit.c", "common.h"]))
        (self.cache / "common.h").write_bytes(b"common two")
        self.assertEqual(self.check(self.known, self.staged), (False, ["key.o", "unit.c", "common.h"]))

    def test_a_header_that_changed_before_the_scan_refuses_the_object(self):
        (self.cache / "common.h").write_bytes(b"common two")
        known = {**self.known, "common.h": digest(b"common two")}
        self.assertFalse(self.check(known, self.cache)[0])
        self.assertFalse(self.check(known)[0])
        (self.cache / "common.h").write_bytes(b"common one")
        self.assertEqual(self.check(self.known, self.cache), (True, ["key.o", "unit.c"]))

    def test_a_changed_source_of_the_unit_still_refuses_the_object(self):
        (self.cache / "unit.c").write_bytes(b"edit")
        self.assertEqual(self.check(self.known, self.cache), (False, ["key.o", "unit.c"]))

    def test_a_damaged_object_or_another_key_is_refused(self):
        self.object.write_bytes(b"damage")
        self.assertFalse(self.check(self.known, self.cache)[0])
        self.object.write_bytes(b"object")
        with mock.patch.object(native_build, "digest_file", side_effect=build_files.digest_file):
            self.assertFalse(native_build.cached_object_valid(self.object, self.receipt, "other", "runtime",
                                                              self.known, folder=self.cache))


class BuildFolderTests(unittest.TestCase):
    def build(self, output, **options):
        calls = []

        def valid(object_path, receipt_path, key, name=None, known=None, folder=None, *, receipts):
            receipts[object_path] = {"object": "digest"}
            calls.append((name, object_path, dict(known), folder))
            return True
        emitter = SimpleNamespace(native_header="int common;\n", native_modules={"m": "int x;\n"}, native_entry="")
        header = "common.h"
        with mock.patch.object(native_build, "TOOLS", [None]), \
                mock.patch.object(native_build, "dependency_identity", return_value=[(header, "d" * 64)]), \
                mock.patch.object(native_build, "tool_identity", return_value={"tool": "test"}), \
                mock.patch.object(native_build, "cached_object_valid", valid):
            objects = native_build.build_objects(emitter, output, ["cc"], **options)
        return objects, calls

    def test_the_build_names_the_folder_of_its_scan(self):
        with tempfile.TemporaryDirectory() as held:
            root = Path(held).resolve()
            output, staging = root / "out", root / "staging"
            objects, calls = self.build(output)
            self.assertEqual([name for name, *_ in calls], ["runtime", "module:m"])
            self.assertEqual(len(objects), 2)
            for _, object_path, known, folder in calls:
                self.assertEqual(known, {"common.h": "d" * 64})
                self.assertEqual(folder, output / ".native-cache")
                self.assertEqual(object_path.parent, folder)
            # A staged build scans in its staging folder and reuses objects of the output folder.
            _, calls = self.build(output, cache_output=staging)
            for _, object_path, _, folder in calls:
                self.assertEqual(folder, staging / ".native-cache")
                self.assertEqual(object_path.parent, output / ".native-cache")
                self.assertNotEqual(object_path.parent, folder)


if __name__ == "__main__":
    unittest.main()
