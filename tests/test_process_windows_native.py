"""Hosted Windows native lowering for core:process."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.frontend import Fault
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

    print(try rejected(host.process, "blocked.cmd", process.Error.ProcessFailed))
    print(try rejected(host.process, "bin space/crank-child.exe", process.Error.ProcessFailed))
    print(try rejected(host.process, "crank-no-such-child", process.Error.ProgramNotFound))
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

    def test_hosted_process_emits_both_platforms_without_pipe_experiment(self):
        emitter = CBackend(checked(self.source))
        source, _ = emitter.generate()
        self.assertIn("CreateProcessW(", source)
        self.assertIn("posix_spawnp(", source)
        self.assertIn("c_process_windows_runtime.h", emitter.runtime_headers)
        self.assertNotIn("c_process_windows_capture.h", emitter.runtime_headers)
        self.assertIn("PROC_THREAD_ATTRIBUTE_HANDLE_LIST", source)
        self.assertNotIn("ShellExecute", source)
        self.source.write_text("fn main() {}\n")
        plain = CBackend(checked(self.source))
        self.assertNotIn("CreateProcessW(", plain.generate()[0])
        self.assertNotIn("c_process_windows_runtime.h", plain.runtime_headers)

    def test_process_still_requires_a_hosted_native_target(self):
        for options in ({"target": "wasm"}, {"target": "both"},
                        {"target": "native", "profile": "freestanding"}):
            with self.subTest(options=options):
                _, checker, diagnostics, _ = compile_path(self.source)
                self.assertEqual(diagnostics, [])
                with self.assertRaises(Fault) as caught:
                    build(checker, self.folder / "out", **options)
                if options["target"] == "native":
                    self.assertIn("Freestanding profile", str(caught.exception))
                else:
                    self.assertEqual(caught.exception.diagnostic.code, "E209")
                self.assertFalse((self.folder / "out/module.c").exists())

    def test_unused_process_runtime_stays_out_of_native_cache(self):
        self.source.write_text('fn main() { print("uni_process_run(") }\n')
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        out = self.folder / "out"
        for repeated in (False, True):
            build(checker, out, target="native", native_artifact="exe", optimize=True)
            receipt = json.loads((out / "build.json").read_text())
            self.assertNotIn("runtime:c_process_windows_runtime.h", receipt["inputs"])
            self.assertNotIn("CreateProcessW(", (out / "module.c").read_text())
            units = json.loads((out / ".native-cache/build.json").read_text())["units"]
            self.assertTrue(units)
            self.assertTrue(all(unit["reused"] == repeated for unit in units))

    def test_session_keeps_hosted_process_objects_separate(self):
        client = self.folder / "client.py"
        client.write_text(r'''from pathlib import Path
import json
import sys
from crank_lang.backends.c.emitted_c import CEmissionSession

root = Path(__file__).parent
session = CEmissionSession()
out = root / "cached"
seen = {}
entry = root / "main.crk"
original = entry.read_text()
for enabled in (False, True, True, False):
    entry.write_text(original if enabled else 'fn main() { print("uni_process_run(") }\n')
    result = session.build(entry, out, native_artifact="exe", build_facts=True)
    receipt = json.loads((out / "build.json").read_text())
    for name in ("args", "spawn", "prelude", "runtime"):
        assert (f"runtime:c_process_windows_{name}.h" in receipt["inputs"]) == enabled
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
        bootstrap = Path(__file__).resolve().parents[1] / "crank_lang/incremental/compiler_bootstrap.py"
        subprocess.run([sys.executable, "-I", "-S", bootstrap, client], check=True, timeout=120)

    @unittest.skipUnless(sys.platform == "win32", "requires Windows native execution")
    def test_windows_path_argument_boundaries_and_binary_captures(self):
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        build(checker, self.folder / "out", target="native", native_artifact="exe",
              experimental_file_threads=2)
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
