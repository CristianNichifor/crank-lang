"""core:process: run a child, capture its output, and E209 on both Wasm backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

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
