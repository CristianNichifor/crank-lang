"""Publication state and barrier order for core:dir strict replacement."""
from contextlib import chdir
import errno
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_dirs
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
HEADER = '''import "core:dir"
import "core:host" as core_host
import "core:path"

fn main(host: core_host.Host) -> i32 {
    mut heap = system_allocator()
    let at = path.parse(mut heap, "store/current") catch return 1
'''
SOURCE = HEADER + '''    dir.replace_file_strict(host.files, at, "revision") catch |why| {
        match why {
            dir.ReplaceError.BeforeRename { cause } { print("before", error_name(cause)) }
            dir.ReplaceError.Visible { cause } { print("visible", error_name(cause)) }
        }
        return 0
    }
    print("durable")
    return 0
}
'''
ORDINARY = HEADER + '''    dir.replace_file(host.files, at, "revision") catch |why| {
        print(error_name(why))
        return 0
    }
    print("ok")
    return 0
}
'''
SUCCESS = ["preflight", "write", "file sync", "rename", "final sync"]
NO_SYNC = -13  # UNI_FILE_NO_SYNC


@unittest.skipUnless(os_dirs.SUPPORTED, "requires directory-relative POSIX operations")
class StrictReplaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(SOURCE)
            cls.ir = checked(source)
            source.write_text(ORDINARY)
            cls.ordinary = checked(source)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / "store/current"
        self.target.parent.mkdir()
        self.target.write_bytes(b"old")

    def attempt(self, expected, calls, *, fail=None, status=os_dirs.FAILED, short=False, ordinary=False):
        # Only the interpreter's host sees these overrides. Use real descriptors,
        # short writes and renames. No simulated barrier claims to persist data.
        events, writes = [], []
        host = SimpleNamespace(**vars(os))

        def sync(fd):
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                self.assertTrue(os.path.samestat(info, self.target.parent.stat()))
                event = "final sync" if "rename" in events else "preflight"
            else:
                self.assertTrue(stat.S_ISREG(info.st_mode))
                event = "file sync"
            events.append(event)
            return status if event == fail else 0

        def write(fd, data):
            events.append("write")
            writes.append(bytes(data))
            if short and len(writes) == 1:
                return os.write(fd, data[:3])
            if fail == "write":
                raise OSError(errno.ENOSPC, "full")
            if fail == "zero":
                return 0
            return os.write(fd, data)

        def rename(old, new, **kwargs):
            events.append("rename")
            self.assertEqual(os.fsdecode(new), self.target.name)
            if fail == "rename":
                raise OSError(errno.EIO, "rename failed")
            os.rename(old, new, **kwargs)

        host.write, host.rename = write, rename
        lines = []
        with chdir(self.root), patch.multiple(os_dirs, os=host, sync=sync):
            vm = Interpreter(self.ordinary if ordinary else self.ir, lines.append)
            self.assertEqual(vm.run(), 0)
            self.assertEqual(vm.live, 0)
        self.assertEqual(lines, [expected])
        self.assertEqual(events, calls)
        if short:
            self.assertEqual(writes, [b"revision", b"ision"])
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), b"revision" if "rename" in events and fail != "rename" else b"old")

    def test_absent_destination_cannot_be_its_own_staging_file(self):
        # The name hash XOR identical contents is zero, so the first
        # temporary name candidate is exactly the requested destination.
        name = ".crank-00000000.tmp"
        target = self.target.with_name(name)
        source = self.root / "main.crk"
        source.write_text(SOURCE.replace("store/current", "store/" + name).replace('"revision"', f'"{name}"'))
        ir = checked(source)
        host = SimpleNamespace(**vars(os))

        def rename(old, new, **kwargs):
            self.assertFalse(target.exists())
            self.assertNotEqual(old, new)
            self.assertEqual(os.fsdecode(new), name)
            os.rename(old, new, **kwargs)

        host.rename = rename
        lines = []
        with chdir(self.root), patch.multiple(os_dirs, os=host, sync=lambda fd: 0):
            vm = Interpreter(ir, lines.append)
            self.assertEqual(vm.run(), 0)
            self.assertEqual(vm.live, 0)
        self.assertEqual(lines, ["durable"])
        self.assertEqual(target.read_bytes(), name.encode())
        self.assertEqual(set(target.parent.iterdir()), {target, self.target})

    def test_one_file_and_two_parent_barriers(self):
        self.attempt("durable", SUCCESS)

    def test_ordinary_replacement_still_accepts_unsupported_parent_sync_only(self):
        self.attempt("ok", SUCCESS[1:], fail="final sync", status=NO_SYNC, ordinary=True)
        self.attempt("Error.SyncFailed", SUCCESS[1:], fail="final sync", ordinary=True)

    def test_ordinary_replacement_does_not_ignore_a_file_sync_failure(self):
        self.attempt("Error.SyncFailed", SUCCESS[1:3], fail="file sync", status=NO_SYNC, ordinary=True)

    def test_preflight_cannot_publish(self):
        self.attempt("before Error.SyncUnsupported", ["preflight"], fail="preflight", status=NO_SYNC)
        self.attempt("before Error.SyncFailed", ["preflight"], fail="preflight")

    def test_short_write_continues_at_the_unwritten_suffix(self):
        self.attempt("durable", ["preflight", "write", "write", *SUCCESS[2:]], short=True)

    def test_short_then_failed_or_zero_write_discards_the_spare(self):
        for fault in ("write", "zero"):
            with self.subTest(fault=fault):
                self.attempt("before Error.WriteFailed", ["preflight", "write", "write"], short=True, fail=fault)

    def test_file_sync_and_rename_failure_preserve_old_contents(self):
        self.attempt("before Error.SyncFailed", SUCCESS[:3], fail="file sync")
        self.attempt("before Error.RenameFailed", SUCCESS[:4], fail="rename")

    def test_visible_is_not_durable_until_an_identical_retry_completes(self):
        self.attempt("visible Error.SyncFailed", SUCCESS, fail="final sync")
        self.attempt("visible Error.SyncUnsupported", SUCCESS, fail="final sync", status=NO_SYNC)
        self.attempt("durable", SUCCESS)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("strace") and shutil.which("clang"),
                     "requires Linux strace and clang")
class NativeStrictReplaceTests(unittest.TestCase):
    def test_final_barrier_failure_and_successful_retry_syscalls(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "main.crk"
            source.write_text(SOURCE)
            target = root / "store/current"
            target.parent.mkdir()
            target.write_bytes(b"old")
            build = root / "build"
            built = subprocess.run([sys.executable, ROOT / "crank", "build", source, "--target", "native", "-o", build],
                                   cwd=root, capture_output=True, timeout=120)
            self.assertEqual(built.returncode, 0, built.stderr)
            trace = root / "trace"
            for inject, expected in ((["-e", "inject=fsync:error=EIO:when=3"], b"visible Error.SyncFailed\n"),
                                     ([], b"durable\n")):
                run = subprocess.run(["strace", "-o", trace, "-e", "trace=fsync,fdatasync,renameat,write",
                                      *inject, build / "program"], cwd=root, capture_output=True, timeout=60)
                if b"ptrace" in run.stderr.lower():
                    self.skipTest("strace may not trace here")
                self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr)
                calls = re.findall(r"^(fsync|fdatasync|renameat|write)\((\d+),?", trace.read_text(), re.M)
                calls = [(op, fd) for op, fd in calls if op != "write" or int(fd) > 2]
                self.assertEqual([op for op, _ in calls], ["fsync", "write", "fsync", "renameat", "fsync"])
                parent, file = calls[0][1], calls[1][1]
                self.assertNotEqual(parent, file)
                self.assertEqual([fd for _, fd in calls], [parent, file, file, parent, parent])
                self.assertEqual(target.read_bytes(), b"revision")
                self.assertEqual(list(target.parent.iterdir()), [target])
