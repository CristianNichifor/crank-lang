"""Checking a buffer of plain elements loads no distinct-type code; a distinct element still does."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DISTINCT = "crank_lang.frontend.distinct_types"

PLAIN_BUFFER = '''import "base:mem"

fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let zeros = try buffer(i32, mut heap, 1)
    print(zeros[0])
}
'''

PROBE = ("import sys\n"
         "from crank_lang.frontend.frontend import compile_source\n"
         "found = compile_source(sys.stdin.read())[3]\n"
         "print([d.code for d in found], %r in sys.modules)\n" % DISTINCT)


class BufferZeroImports(unittest.TestCase):
    def test_plain_buffer_check_leaves_distinct_types_unloaded(self):
        done = subprocess.run([sys.executable, "-c", PROBE], input=PLAIN_BUFFER, cwd=ROOT, capture_output=True,
                              text=True, timeout=300, env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "[] False")

    def test_distinct_buffer_still_loads_it_and_keeps_its_refusal(self):
        fixture = ROOT / "tests" / "reject" / "distinct-private-zeros" / "main.crk"
        done = subprocess.run([sys.executable, "-X", "importtime", str(ROOT / "crank"), "check", str(fixture)],
                              cwd=ROOT, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        modules = {line.rsplit("|", 1)[1].strip() for line in done.stderr.splitlines() if line.startswith("import time:")}
        self.assertIn("error[E401]", done.stdout + done.stderr)
        self.assertIn(DISTINCT, modules)


if __name__ == "__main__":
    unittest.main()
