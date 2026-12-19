"""Private Windows native lowering for the existing core:process interface."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked

PROGRAM = r'''import "core:byte_builder"
import "core:process"
import "core:host" as host_api

error Error { include process.Error }

fn rejected(access: ref host_api.ProcessAccess, name: []u8, expected: process.Error) -> Error!bool {
    mut heap = system_allocator()
    let command = try process.command(mut heap, name)
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let unexpected = process.run(access, command, mut output, mut errors) catch |why| {
        return why == expected
    }
    return false
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "crank-child")
    try process.add(mut command, "")
    try process.add(mut command, "quoted word")
    try process.add(mut command, "%PATH% & echo")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    let out = byte_builder.into_bytes(move output)
    let err = byte_builder.into_bytes(move errors)
    print(status, out.len, err.len, out[0], out[1], out[2], err[0])

    print(try rejected(host.process, "blocked.cmd", process.Error.Failed))
    print(try rejected(host.process, "bin space/crank-child.exe", process.Error.Failed))
    print(try rejected(host.process, "crank-no-such-child", process.Error.NotFound))
}
'''
CHILD = r'''
#include <windows.h>
#include <string.h>
int main(int argc, char **argv) {
    if (argc == 1) ExitProcess(0xffffffffu);
    if (argc != 4 || strcmp(argv[1], "") || strcmp(argv[2], "quoted word") ||
        strcmp(argv[3], "%PATH% & echo")) return 90;
    char data[8193];
    DWORD sent;
    memset(data, 'E', sizeof data);
    if (!WriteFile(GetStdHandle(STD_ERROR_HANDLE), data, sizeof data, &sent, NULL)) return 91;
    if (!WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), "\x00\x1a\xff", 3, &sent, NULL)) return 92;
    return 37;
}
'''


class NativeProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "main.crk"
        self.source.write_text(PROGRAM)

    def test_only_opted_in_hosted_programs_emit_windows_process_runtime(self):
        ir = checked(self.source)
        ordinary, manifest = CBackend(ir).generate()
        emitter = CBackend(ir, experimental_windows_process=True)
        enabled, windows_manifest = emitter.generate()
        self.assertEqual(manifest, windows_manifest)
        self.assertNotIn("CreateProcessW(", ordinary)
        self.assertIn("CreateProcessW(", enabled)
        self.assertIn("posix_spawnp(", enabled)
        self.assertIn("c_process_windows_runtime.h", emitter.runtime_headers)
        self.assertNotIn("c_process_windows_capture.h", emitter.runtime_headers)
        with self.assertRaises(ValueError):
            CBackend(ir, experimental_windows_process=1)
        with self.assertRaises(ValueError):
            CBackend(ir, profile="freestanding", experimental_windows_process=True)
        self.source.write_text("fn main() {}\n")
        plain = checked(self.source)
        self.assertEqual(CBackend(plain).generate(), CBackend(plain, experimental_windows_process=True).generate())

    @unittest.skipUnless(sys.platform == "win32", "requires Windows native execution")
    def test_windows_path_argument_boundaries_and_binary_captures(self):
        program, _ = CBackend(checked(self.source), experimental_windows_process=True).generate()
        tools = self.folder / "bin space"
        captures = self.folder / "captures"
        tools.mkdir()
        captures.mkdir()
        (self.folder / "crank-child.exe").write_bytes(b"must not shadow PATH")
        for code, dest in ((CHILD, tools / "crank-child.exe"), (program, self.folder / "main.exe")):
            source = dest.with_suffix(".c")
            source.write_text(code, encoding="utf-8")
            subprocess.run(["clang", "-std=c11", "-O2", source, "-o", dest], check=True, timeout=60)
        env = dict(os.environ, PATH=f'"{tools}";' + os.environ["PATH"], TMPDIR=str(captures))
        result = subprocess.run([self.folder / "main.exe"], cwd=self.folder, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"37 3 8193 0 26 255 69\ntrue\ntrue\ntrue\n")
        self.assertEqual(list(captures.iterdir()), [])
