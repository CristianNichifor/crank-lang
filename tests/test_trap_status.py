"""crank run: a trap gives the same exit status on every backend (SPEC.md, "Exit status of a trap")."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIVIDES = "fn main() {\n    mut z = 0\n    print(1)\n    print(10 / z)\n    print(2)\n}\n"
DROP_TRAPS = '''import "base:cleanup"
type T { id: i32 }
impl cleanup.Cleanup for T { fn cleanup(self: mut Self) { mut z = 0 print(self.id / z) } }
fn main() { let t = T { id: 1 } print(t.id) }
'''
RETURNS = "fn main() -> i32 { return 7 }\n"


class TrapStatusTests(unittest.TestCase):
    def run_on(self, backend, source):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "main.crk"
            path.write_text(source)
            return subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", "--backend", backend, str(path)], capture_output=True, text=True, timeout=120)

    def backends(self):
        yield "interpreter"
        if shutil.which("cc") or shutil.which("clang"): yield "native"
        if shutil.which("node"): yield from ("wasm", "direct-wasm")

    def test_a_trap_exits_1_on_every_backend(self):
        for name, source, code in (("division", DIVIDES, "R005"), ("drop", DROP_TRAPS, "R005")):
            for backend in self.backends():
                with self.subTest(name, backend=backend):
                    done = self.run_on(backend, source)
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertIn(f"error[{code}]", done.stderr)

    def test_a_returned_status_is_kept(self):
        for backend in self.backends():
            with self.subTest(backend=backend): self.assertEqual(self.run_on(backend, RETURNS).returncode, 7)


if __name__ == "__main__":
    unittest.main()
