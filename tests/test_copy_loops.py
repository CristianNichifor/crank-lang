"""A loop that only copies elements moves them at once on both Wasm backends, where that gives the same result."""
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
        self.instructions = result["instructions"]
        return result["copy_bytes"]

    def test_all_rounds_move_at_once(self):
        here = "for at in 0..from.len { to[at] = from[at] }"
        for engine, work in (("direct", here), ("clang", here), ("clang", "copy(mut to, from)")):
            with self.subTest(engine=engine, work=work):
                self.assertGreaterEqual(self.copied(engine, 1000, work, [b"1", b"999"]), 2000)

    def test_a_function_without_calls_copies_words(self):
        # On Direct Wasm: 2000 bytes take 250 rounds of a word, not 1000 of an element.
        self.assertLess(self.copied("direct", 1000, "", [b"0", b"999"]), 100)
        before = self.instructions
        self.assertLess(self.copied("direct", 1000, "copy(mut to, from)", [b"1", b"999"]), 100)
        self.assertLess(self.instructions - before, 250 * 16)

    def test_a_short_run_and_an_overlap_upwards_stay_loops(self):
        for engine in ("direct", "clang"):
            with self.subTest(engine=engine):
                self.assertLess(self.copied(engine, 15, "copy(mut to, from)", [b"1", b"14"]), 30)
                self.assertLess(self.copied(engine, 100, "spread(mut from, 1)", [b"0", b"0"]), 198)


if __name__ == "__main__":
    unittest.main()
