"""The tool binaries of one native build are read once, and every build reads them anew."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.c import backend, native_build
from crank_lang.backends.shared import build_files


class FolderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.tool = self.root / "clang"
        self.tool.write_bytes(b"compiler one")

    def replace_with_same_stamp(self, data):
        """Other bytes of the same length under the times of the old file."""
        before = self.tool.stat()
        self.tool.write_bytes(data)
        os.utime(self.tool, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.tool.stat().st_size, before.st_size)
        self.assertEqual(self.tool.stat().st_mtime_ns, before.st_mtime_ns)

    def reads(self):
        """A stand-in for native_build.digest_file and the names it was asked for."""
        read = []
        def record(path):
            read.append(Path(path).name)
            return build_files.digest_file(path)
        return mock.patch.object(native_build, "digest_file", side_effect=record), read


class ToolDigestTests(FolderTests):
    def test_without_a_build_every_call_reads(self):
        patch, read = self.reads()
        with patch:
            first = native_build.tool_digest(self.tool)
            self.assertEqual(native_build.tool_digest(self.tool), first)
        self.assertEqual(read, ["clang", "clang"])
        self.assertEqual(first, build_files.digest_file(self.tool))

    def test_one_build_reads_a_tool_once(self):
        patch, read = self.reads()
        seen = {}
        with patch:
            first = native_build.tool_digest(self.tool, seen)
            self.assertEqual(native_build.tool_digest(self.tool, seen), first)
            self.assertEqual(native_build.tool_digest(str(self.tool), seen), first)
        self.assertEqual(read, ["clang"])
        self.assertEqual(seen, {str(self.tool): build_files.digest_file(self.tool)})

    def test_a_digest_that_the_build_has_is_not_read(self):
        patch, read = self.reads()
        with patch:
            self.assertEqual(native_build.tool_digest(self.tool, {str(self.tool): "taken"}), "taken")
        self.assertEqual(read, [])

    def test_the_next_build_reads_a_same_stamp_replacement(self):
        first = native_build.tool_digest(self.tool, {})
        self.replace_with_same_stamp(b"compiler two")
        second = native_build.tool_digest(self.tool, {})
        self.assertNotEqual(first, second)
        self.assertEqual(second, build_files.digest_file(self.tool))
        self.replace_with_same_stamp(b"compiler one")
        self.assertEqual(native_build.tool_digest(self.tool, {}), first)

    def test_a_missing_tool_is_an_error_each_time(self):
        seen = {}
        for _ in range(2):
            with self.assertRaises(FileNotFoundError): native_build.tool_digest(self.root / "none", seen)
        self.assertEqual(seen, {})


class LinkTests(FolderTests):
    def link(self, name, digests):
        dest = self.root / name
        command = [str(self.tool), "unit.o", "-o", str(dest)]
        def linker(invocation, **options):
            self.assertEqual(invocation[0], str(self.tool))
            dest.write_bytes(b"image")
            dest.with_suffix(".pdb").write_bytes(b"symbols")
        with mock.patch.object(backend.compiler_process, "run", side_effect=linker) as ran:
            backend._link_reusing(command, self.root, reusable=True, digests=digests)
        return ran.call_count

    def compiler_reads(self, read):
        return read.count("clang")

    def test_the_links_of_one_build_read_the_compiler_once(self):
        patch, read = self.reads()
        seen = {}
        with patch:
            self.link("program", seen)
            self.link("module.so", seen)
        self.assertEqual(self.compiler_reads(read), 1)
        self.assertEqual(seen[str(self.tool)], build_files.digest_file(self.tool))

    def test_a_link_takes_the_digest_of_the_tool_identity(self):
        patch, read = self.reads()
        with patch:
            self.link("program", {str(self.tool): build_files.digest_file(self.tool)})
        self.assertEqual(self.compiler_reads(read), 0)

    def test_links_without_a_build_read_the_compiler_each_time(self):
        patch, read = self.reads()
        with patch:
            self.link("program", None)
            self.link("module.so", None)
        self.assertEqual(self.compiler_reads(read), 2)

    def test_the_next_build_reads_a_replaced_compiler(self):
        first, second = {}, {}
        self.link("program", first)
        self.replace_with_same_stamp(b"compiler two")
        self.link("program", second)
        self.assertNotEqual(first[str(self.tool)], second[str(self.tool)])
        self.assertEqual(second[str(self.tool)], build_files.digest_file(self.tool))

    def test_a_failed_link_is_reported_with_a_known_digest(self):
        import subprocess
        failure = subprocess.CalledProcessError(1, "clang", stderr="linker: simulated failure")
        command = [str(self.tool), "unit.o", "-o", str(self.root / "program")]
        with mock.patch.object(backend.compiler_process, "run", side_effect=failure):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                backend._link_reusing(command, self.root, reusable=True, digests={str(self.tool): "taken"})
        self.assertIs(raised.exception, failure)
        self.assertFalse((self.root / ".native-cache" / "link-program.json").exists())


if __name__ == "__main__":
    unittest.main()
