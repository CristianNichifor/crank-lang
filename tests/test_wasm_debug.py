"""Drive a single stopped Node instance through each Crank Wasm emitter."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.wasm_debug.__main__ import breakpoint_offsets

ROOT = Path(__file__).resolve().parents[1]
DUMP = shutil.which("llvm-dwarfdump") or shutil.which("llvm-dwarfdump-22")
DEP = """pub fn inc(n: i32) -> i32 {
    let v = n + 1
    return v
}
"""
MAIN = """import dep.{inc}
fn main() {
    print("started")
    let x: i32 = 5
    let y = inc(x)
    print(y)
}
"""


class LocationTests(unittest.TestCase):
    def test_require_exact_file_when_names_collide(self):
        locations = {1: ("a/main.crk", 3), 2: ("b/main.crk", 3)}
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            breakpoint_offsets(locations, "main.crk:3")
        self.assertEqual(breakpoint_offsets(locations, "a/main.crk:3"), {1})
        with self.assertRaisesRegex(ValueError, "no statement"):
            breakpoint_offsets(locations, "a/main.crk:4")


@unittest.skipUnless(DUMP and shutil.which("node"), "llvm-dwarfdump and Node required")
class WasmDebugTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "dep.crk").write_text(DEP)

    def build(self, backend, source=MAIN):
        if backend == "clang" and not shutil.which("clang"):
            self.skipTest("Clang required")
        main = self.root / "main.crk"
        main.write_text(source)
        self.out = self.root / "out"
        flags = ["--dwarf"] if backend == "direct" else []
        result = subprocess.run([sys.executable, "crank.py", "build", main, "--target", "wasm",
                                 "--wasm-backend", backend, *flags, "-o", self.out],
                                cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def debug(self, commands, *options, status=0):
        result = subprocess.run([sys.executable, "-m", "tools.wasm_debug", self.out, *options],
                                cwd=ROOT, input=commands, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def inspect_frames(self):
        result = self.debug("print n\nprint inc(n)\nstep\nbt\nlocals\nframe 1\nprint x\nnext\ncontinue\n",
                            "-b", "dep.crk:2")
        self.assertEqual(result.stdout, "started\n6\n")
        self.assertRegex(result.stderr, r"inc at .*dep.crk:2")
        self.assertIn("n i32 = 5", result.stderr)
        self.assertIn("expected a local name or field path", result.stderr)
        self.assertRegex(result.stderr, r"inc at .*dep.crk:3")
        self.assertRegex(result.stderr, r"#1 main at .*main.crk:5")
        self.assertIn("x i32 = 5", result.stderr)
        self.assertRegex(result.stderr, r"#0 main at .*main.crk:6")
        return result.stderr

    def test_direct_inline_frames_and_missing_location(self):
        self.build("direct")
        self.assertIn("v i32 = <optimized out>", self.inspect_frames())

    def test_clang_stack_slots(self):
        self.build("clang")
        self.assertIn("v i32 = 6", self.inspect_frames())
        result = self.debug("next\nquit\n", "-b", "main.crk:5")
        self.assertNotIn("dep.crk", result.stderr)
        self.assertRegex(result.stderr, r"#0 main at .*main.crk:6")
        self.assertEqual(result.stdout, "started\n")

    def test_clang_record(self):
        self.build("clang", """type Box { count: i32 }
fn main() {
    let box = Box { count: 15 }
    print(box.count)
}
""")
        result = self.debug("print box.count\ncontinue\n", "-b", "main.crk:4")
        self.assertIn("box.count i32 = 15", result.stderr)
        self.assertEqual(result.stdout, "15\n")

    def test_refuse_time_before_entry(self):
        self.build("direct", """fn main(host: Host) {
    print("started")
    let clock = time.monotonic(host)
    print(time.as_nanos(time.since_epoch(clock)))
}
""")
        result = self.debug("continue\n", status=1)
        self.assertIn("refuses host import", result.stderr)
        self.assertEqual(result.stdout, "")
