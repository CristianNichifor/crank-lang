"""A small function without a loop that returns an enum larger than two registers is inlined in native code."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked

PROGRAM = """
enum Value { Near { start: usize, end: usize }, Far { first: u32, size: usize } }
enum Small { Some(u64), Missing }
type Row { a: usize, b: usize, c: usize }

fn read(page: []u8, at: usize) -> usize { return page[at] as usize }
fn total(page: []u8) -> usize {
    mut sum: usize = 0
    for byte in page { sum += byte as usize }
    return sum
}
fn value(page: []u8, at: usize) -> Value {
    let size = read(page, at)
    if size < 9 { return Value.Near { start: at, end: at + size } }
    return Value.Far { first: size as u32, size }
}
fn small(page: []u8, at: usize) -> Small {
    if page[at] == 0 { return Small.Missing }
    return Small.Some(page[at] as u64)
}
fn row(page: []u8, at: usize) -> Row { return Row { a: at, b: read(page, at), c: 1 } }
fn over_a_loop(page: []u8) -> Value { return Value.Far { first: 1, size: total(page) } }
fn cycle(page: []u8, at: usize) -> Value {
    if at == 0 { return value(page, 0) }
    return cycle(page, at - 1)
}
fn large(page: []u8, at: usize) -> Value {
    let sum = read(page, at) + read(page, at + 1) + read(page, at + 2) + read(page, at + 3) + read(page, at + 4)
    let more = read(page, at + 5) + read(page, at + 6) + read(page, at + 7) + read(page, at + 8) + read(page, at + 9)
    return Value.Near { start: sum, end: more }
}
fn main() { print(1) }
"""


class SmallEnumReaderTests(unittest.TestCase):
    def test_which_functions_are_inlined(self):
        with TemporaryDirectory() as directory:
            path = Path(directory, "readers.crk")
            path.write_text(PROGRAM, encoding="utf-8")
            backend = CBackend(checked(path))
        found = {name for name, fn in backend.ir.functions.items() if backend.small_enum_reader(fn)}
        # Not: a result in registers, a record, a loop below, a cycle, and too much code with what it calls.
        self.assertEqual(found, {"value"})
        self.assertIn("UNI_LOOKUP", backend.signature(backend.ir.functions["value"]))


if __name__ == "__main__":
    unittest.main()
