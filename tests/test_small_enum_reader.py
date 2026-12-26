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
fn even(page: []u8, at: usize) -> Value {
    if at == 0 { return value(page, 0) }
    return odd(page, at - 1)
}
fn odd(page: []u8, at: usize) -> Value {
    if at == 0 { return value(page, 1) }
    return even(page, at - 1)
}
fn large(page: []u8, at: usize) -> Value {
    let sum = read(page, at) + read(page, at + 1) + read(page, at + 2) + read(page, at + 3) + read(page, at + 4)
    let more = read(page, at + 5) + read(page, at + 6) + read(page, at + 7) + read(page, at + 8) + read(page, at + 9)
    return Value.Near { start: sum, end: more }
}
fn main() { print(1) }
"""


def emitter(text):
    with TemporaryDirectory() as directory:
        path = Path(directory, "readers.crk")
        path.write_text(text, encoding="utf-8")
        return CBackend(checked(path))


def readers(backend): return {name for name, fn in backend.ir.functions.items() if backend.small_enum_reader(fn)}


class SmallEnumReaderTests(unittest.TestCase):
    def test_which_functions_are_inlined(self):
        backend = emitter(PROGRAM)
        # Not: a result in registers, a record, a loop below, a cycle of one or two functions, and too much code with what it calls.
        self.assertEqual(readers(backend), {"value"})
        self.assertIn("UNI_LOOKUP", backend.signature(backend.ir.functions["value"]))

    def test_the_limit_counts_the_code_of_each_call(self):
        # An addition is two nodes, the cast of odd_N one: together they reach the limit and one above it.
        # twice_N calls the leaf twice, so the leaf counts twice.
        lines = [PROGRAM.replace("fn main() { print(1) }", "")]
        for n in range(60):
            lines.append(f"fn step_{n}(at: usize) -> Value {{ return Value.Far {{ first: 1, size: at{' + 1' * n} }} }}")
            lines.append(f"fn odd_{n}(at: usize, wide: u64) -> Value {{ return Value.Far {{ first: 1, size: wide as usize{' + 1' * n} }} }}")
            lines.append(f"fn leaf_{n}(at: usize) -> usize {{ return at{' + 1' * n} }}")
            lines.append(f"fn twice_{n}(at: usize) -> Value {{ return Value.Near {{ start: leaf_{n}(at), end: leaf_{n}(at) }} }}")
        backend = emitter("\n".join(lines) + "\nfn main() { print(1) }\n")
        found, functions = readers(backend), backend.ir.functions

        def nodes(name): return backend.linkage_facts(functions[name])[1]
        self.assertLessEqual({backend.LOOKUP_NODES, backend.LOOKUP_NODES + 1},
                             {nodes(f"{kind}_{n}") for kind in ("step", "odd") for n in range(60)})
        for kind, size in (("step", lambda n: nodes(f"step_{n}")), ("odd", lambda n: nodes(f"odd_{n}")),
                           ("twice", lambda n: nodes(f"twice_{n}") + 2 * nodes(f"leaf_{n}"))):
            with self.subTest(kind=kind):
                sizes = [size(n) for n in range(60)]
                taken = [f"{kind}_{n}" in found for n in range(60)]
                self.assertEqual(taken, [count <= backend.LOOKUP_NODES for count in sizes])
                last = taken.index(False) - 1
                self.assertGreater(last, 0)
                self.assertLessEqual(sizes[last + 1] - backend.LOOKUP_NODES, 4)  # the first one refused is just above


if __name__ == "__main__":
    unittest.main()
