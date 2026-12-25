"""A loop that only copies elements is one memory.copy on both Wasm backends, where that gives the same result."""
import shutil
import tempfile
import unittest
from pathlib import Path

from tools.profiling.wasm_instruction_profile import count

SOURCE = """
fn copy(to: mut []u16, from: []u16) {{ for at in 0..to.len {{ to[at] = from[at] }} }}
fn spread(run: mut Buffer(u16), by: usize) {{ for at in 0..run.len - by {{ run[at + by] = run[at] }} }}
fn main() {{
    mut heap = system_allocator()
    mut from = buffer.fill(mut heap, {count}, 3 as u16) catch return
    mut to = buffer.fill(mut heap, {count}, 0 as u16) catch return
    for at in 0..from.len {{ from[at] = at as u16 }}
    {work}
    print(to[1], from[{count} - 1])
}}
"""


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class CopyLoops(unittest.TestCase):
    def copied(self, engine, length, work, expected):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / "main.crk"
            program.write_text(SOURCE.format(count=length, work=work), encoding="utf-8")
            result = count(program, engine=engine)
        self.assertEqual(result["stdout"].split(), expected)
        return result["copy_bytes"]

    def test_all_rounds_move_at_once(self):
        for engine in ("direct", "clang"):
            with self.subTest(engine=engine):
                self.assertGreaterEqual(self.copied(engine, 1000, "copy(mut to, from)", [b"1", b"999"]), 2000)

    def test_a_short_run_and_an_overlap_upwards_stay_loops(self):
        for engine in ("direct", "clang"):
            with self.subTest(engine=engine):
                self.assertLess(self.copied(engine, 15, "copy(mut to, from)", [b"1", b"14"]), 30)
                self.assertLess(self.copied(engine, 100, "spread(mut from, 1)", [b"0", b"0"]), 198)


if __name__ == "__main__":
    unittest.main()
