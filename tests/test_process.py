"""core:process: run a child, capture its output, and E209 on both Wasm backends."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_process

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "core:byte_builder"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "sh")
    try process.add(mut command, "-c")
    try process.add(mut command, "printf out; printf error >&2; exit 3")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    let out = byte_builder.into_bytes(move output)
    let err = byte_builder.into_bytes(move errors)
    print(status, out.len, err.len, out[0] == 'o', err[0] == 'e')
    mut killed = try process.command(mut heap, "sh")
    try process.add(mut killed, "-c")
    try process.add(mut killed, "kill -9 $$")
    mut more = try byte_builder.new(mut heap)
    mut less = try byte_builder.new(mut heap)
    print(try process.run(host.process, killed, mut more, mut less))
    let missing = try process.command(mut heap, "crank-no-such-program-here")
    let refused = process.run(host.process, missing, mut more, mut less) catch |e| {
        print(e == process.Error.NotFound)
        return
    }
}
'''
EXPECTED = "3 3 5 true true\n137\ntrue\n"


class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.source = self.folder / "main.crk"
        self.source.write_text(PROGRAM)

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank.py"), *arguments], cwd=self.folder, capture_output=True, text=True, timeout=300)

    def test_interpreter_and_native_agree(self):
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith(EXPECTED), done.stdout)

    def test_rejected_argument_does_not_change_the_command(self):
        self.source.write_text('''import "core:byte_builder"
import "core:process"
import "base:mem"

error Error { include process.Error, include mem.ArenaError }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "printf")
    try process.add(mut command, "%s")
    process.add(mut command, [3]u8 { 'x', 0, 'y' }) catch |why| {
        assert(why == process.Error.Failed)
    }
    try process.add(mut command, "ok")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    assert_equal(try process.run(host.process, command, mut output, mut errors), 0)
    let out = byte_builder.into_bytes(move output)
    assert(view(out) == "ok")

    // With arena storage retained at each growth, capacities 64, 128 and
    // 256 fit. A bulk append reserving 255 before the terminator would fail.
    mut fitting = try arena(mut heap, 560)
    mut large = try process.command(mut fitting, [63]u8 { repeat 'x' })
    try process.add(mut large, [191]u8 { repeat 'b' })

    mut space = try arena(mut heap, 128)
    mut small = try process.command(mut space, "true")
    // The 5-byte command grows to 10 and then 20 bytes. Only the
    // terminator fails. The next addition fails in the argument itself.
    mut refused = false
    process.add(mut small, [15]u8 { repeat 'b' }) catch |why| {
        assert(why == process.Error.OutOfMemory)
        refused = true
    }
    assert(refused)
    process.add(mut small, [256]u8 { repeat 'a' }) catch |why| {
        assert(why == process.Error.OutOfMemory)
        mut more = try byte_builder.new(mut heap)
        assert_equal(try process.run(host.process, small, mut more, mut errors), 0)
        return
    }
    assert(false)
}
''')
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_capture_setup_failure_releases_handles(self):
        handles = bytearray(b"?" * 8)
        with patch.object(os_process.tempfile, "TemporaryFile", side_effect=OSError):
            self.assertEqual(os_process.run(b"true\0", handles), os_process.FAILED)
        with (patch.object(os_process.subprocess, "run"),
              patch.object(os_process.os, "dup", side_effect=[123, OSError()]),
              patch.object(os_process.os, "close") as close):
            self.assertEqual(os_process.run(b"true\0", handles), os_process.FAILED)
            close.assert_called_once_with(123)
        self.assertEqual(handles, b"?" * 8)

    def test_capture_honors_unusable_tmpdir(self):
        handles = bytearray(b"?" * 8)
        with patch.dict(os.environ, {"TMPDIR": str(self.folder / "missing")}):
            self.assertEqual(os_process.run(b"true\0", handles), os_process.FAILED)
        self.assertEqual(handles, b"?" * 8)

    def test_native_capture_setup_failure_prevents_spawn(self):
        # Fail either safety step on the second file. Both descriptors must
        # close, and a child must never write to a still-named output file.
        source = self.folder / "capture.c"
        source.write_text(r"""
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
typedef uint8_t uni_u8;
typedef uint64_t uni_u64;
typedef int32_t uni_i32;
static int files[2], count, refuse_unlink;
static int capture(char *name) {
    assert(count < 2);
    return files[count++] = mkstemp(name);
}
static int remove_name(const char *name) {
    if (count == 2 && refuse_unlink) { errno = EACCES; return -1; }
    return unlink(name);
}
static int set_flags(int fd, int op, int flags) {
    if (count == 2 && !refuse_unlink) { errno = EIO; return -1; }
    return fcntl(fd, op, flags);
}
#define mkstemp capture
#define unlink remove_name
#define fcntl set_flags
#include "c_process_runtime.h"
#undef fcntl
int main(void) {
    const uni_u8 words[] = "sh\0-c\0echo started > marker";
    uni_u8 handles[8];
    for (refuse_unlink = 0; refuse_unlink <= 1; ++refuse_unlink) {
        count = 0;
        memset(handles, '?', sizeof handles);
        assert(uni_process_run(words, sizeof words, handles, sizeof handles) == -1);
        assert(!memcmp(handles, "????????", 8));
        assert(count == 2 && access("marker", F_OK) == -1);
        for (int i = 0; i < count; ++i)
            assert(files[i] >= 0 && fcntl(files[i], F_GETFD) == -1 && errno == EBADF);
    }
}
""")
        binary = self.folder / "capture"
        subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-I", ROOT / "runtime/c",
                        source, "-o", binary], check=True, timeout=30)
        subprocess.run([binary], cwd=self.folder, env={**os.environ, "TMPDIR": str(self.folder)},
                       check=True, timeout=10)

    def test_wasm_backends_refuse_the_import(self):
        for backend in ("wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("E209", done.stderr)
                self.assertIn("main.crk:2:1", done.stderr)

    def test_library_needs_the_process_permission(self):
        library = self.folder / "lib"
        library.mkdir()
        (library / "run.crk").write_text('import "core:byte_builder"\nimport "core:host"\nimport "core:process"\n'
                                         'pub fn act(access: ref host.ProcessAccess) -> process.Error!i32 {\nmut heap = system_allocator()\n'
                                         'let command = try process.command(mut heap, "true")\nmut a = try byte_builder.new(mut heap)\n'
                                         'mut b = try byte_builder.new(mut heap)\nreturn try process.run(access, command, mut a, mut b)\n}\n')
        self.source.write_text('import "lib:run"\nimport "core:process"\nerror Error { include process.Error }\n'
                               'fn main(host: Host) -> Error!void {\nprint(try run.act(host.process))\n}\n')
        for allowed, expected in (('[]', 'E410'), ('["process"]', None)):
            with self.subTest(allowed=allowed):
                (self.folder / "crank.toml").write_text(f'[collections]\nlib = "lib"\n\n[permissions]\nproject = ["process", "output"]\nlib = {allowed}\n')
                done = self.crank("run", "--unlocked", str(self.source))
                if expected: self.assertIn(expected, done.stdout + done.stderr)
                else: self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ["0"]), done.stderr)


if __name__ == "__main__":
    unittest.main()
