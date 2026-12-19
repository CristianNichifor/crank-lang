"""Private Windows native lowering for the existing core:process interface."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.modules import compile_path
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
    /* Read permission on the parent's seekable captures must not leak. */
    if (ReadFile(GetStdHandle(STD_OUTPUT_HANDLE), data, 1, &sent, NULL)) return 93;
    if (ReadFile(GetStdHandle(STD_ERROR_HANDLE), data, 1, &sent, NULL)) return 94;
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

    def test_native_build_validates_switch_and_preserves_unused_cache_key(self):
        self.source.write_text('fn main() { print("uni_process_run(") }\n')
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        out = self.folder / "out"
        for options in ({"target": "wasm"}, {"target": "both"},
                        {"target": "native", "profile": "freestanding"}):
            with self.assertRaisesRegex(ValueError, "hosted native"):
                build(checker, out, experimental_windows_process=True, **options)
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            build(checker, out, target="native", experimental_windows_process=1)
        self.assertFalse(out.exists())
        for enabled in (False, True):
            build(checker, out, target="native", native_artifact="exe", optimize=True,
                  experimental_windows_process=enabled)
            receipt = json.loads((out / "build.json").read_text())
            self.assertNotIn("-DUNI_EXPERIMENTAL_WINDOWS_PROCESS=1", receipt["compile"])
            self.assertNotIn("CreateProcessW(", (out / "module.c").read_text())
            units = json.loads((out / ".native-cache/build.json").read_text())["units"]
            self.assertTrue(units)
            self.assertTrue(all(unit["reused"] == enabled for unit in units))

    def test_session_keeps_hosted_process_objects_separate(self):
        # The default Windows build remains unavailable. Exercise both
        # variants in the same output on POSIX and repeat the opt-in on Windows.
        client = self.folder / "client.py"
        client.write_text(r'''from pathlib import Path
import json
import sys
from crank_lang.backends.c.emitted_c import CEmissionSession

root = Path(__file__).parent
session = CEmissionSession()
out = root / "cached"
seen = {}
modes = (True, True) if sys.platform == "win32" else (False, True, True, False)
for enabled in modes:
    result = session.build(root / "main.crk", out, native_artifact="exe",
                           experimental_windows_process=enabled, build_facts=True)
    receipt = json.loads((out / "build.json").read_text())
    assert ("runtime:c_process_windows_runtime.h" in receipt["inputs"]) == enabled
    assert ("-DUNI_EXPERIMENTAL_WINDOWS_PROCESS=1" in receipt["compile"]) == enabled
    assert ("CreateProcessW(" in (out / "module.c").read_text()) == enabled
    units = json.loads((out / ".native-cache/build.json").read_text())["units"]
    keys = {unit["key"] for unit in units}
    assert keys and all(unit["reused"] == (enabled in seen) for unit in units)
    assert result.native_objects_reused == (len(units) if enabled in seen else 0)
    if enabled in seen:
        assert keys == seen[enabled]
    if enabled not in seen and seen:
        assert keys.isdisjoint(seen[not enabled])
    seen[enabled] = keys
session.close()
''')
        bootstrap = Path(__file__).resolve().parents[1] / "crank_lang/incremental/semantic_session.py"
        subprocess.run([sys.executable, "-I", "-S", bootstrap, client], check=True, timeout=120)

    @unittest.skipUnless(sys.platform == "win32", "requires Windows native execution")
    def test_windows_path_argument_boundaries_and_binary_captures(self):
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        build(checker, self.folder / "out", target="native", native_artifact="exe",
              experimental_windows_process=True, experimental_file_threads=2)
        tools = self.folder / "bin space"
        captures = self.folder / "captures"
        tools.mkdir()
        captures.mkdir()
        (self.folder / "crank-child.exe").write_bytes(b"must not shadow PATH")
        source = tools / "crank-child.c"
        source.write_text(CHILD, encoding="utf-8")
        subprocess.run(["clang", "-std=c11", "-O2", source, "-o", source.with_suffix(".exe")],
                       check=True, timeout=60)
        env = dict(os.environ, PATH=f'"{tools}";' + os.environ["PATH"], TMPDIR=str(captures))
        result = subprocess.run([self.folder / "out/program.exe"], cwd=self.folder, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"37 3 8193 0 26 255 69\ntrue\ntrue\ntrue\n")
        self.assertEqual(list(captures.iterdir()), [])
