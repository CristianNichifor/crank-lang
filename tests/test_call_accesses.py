"""Argument overlap checking should only walk roots for potential loan pairs."""
from unittest import TestCase
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, compile_source


def nodes(node):
    yield node
    for child in node.children:
        yield from nodes(child)


class CallAccesses(TestCase):
    def test_unpaired_calls_keep_place_annotations_without_root_walks(self):
        source = """
type Item { value: i32 }
fn read(x: ref i32, items: []i32) {}
fn bump(x: mut i32) { x += 1 }
fn main() {
    mut item = Item { value: 1 }
    let items = [2]i32 { 1, 2 }
    read(ref item.value, items[0..1])
    bump(mut item.value)
}
"""
        with patch.object(Checker, "shared_roots", side_effect=AssertionError("unexpected loan walk")):
            program, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(sum("field_place" in n.attrs for n in nodes(program)), 2)
        self.assertEqual(sum("subslice_span" in n.attrs for n in nodes(program)), 1)

    def test_nested_call_checks_all_prior_loans(self):
        source = """
fn update(a: mut i32, b: mut i32, c: mut i32) -> i32 { return a + b + c }
fn consume(x: i32) {}
fn main() {
    mut x = 1
    mut y = 2
    consume(update(mut x, mut y, mut x))
}
"""
        _, _, _, diagnostics = compile_source(source)
        self.assertEqual([(d.code, d.message) for d in diagnostics],
                         [("E112", "Overlapping access to 'x' in call to update")])

    def test_later_arguments_can_read_both_prior_lenders(self):
        source = """
fn update(a: mut i32, b: mut i32, x: i32, y: i32) {
    a += x
    b += y
}
fn main() {
    mut x = 1
    mut y = 2
    update(mut x, mut y, x + 1, y + 1)
}
"""
        program, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(sum("settled_read" in n.attrs for n in nodes(program)), 2)

    def test_mutable_argument_conflicts_with_earlier_shared_argument(self):
        source = """
fn update(a: ref i32, b: i32, c: mut i32) { c += a + b }
fn main() {
    mut x = 1
    let y = 2
    update(ref x, y, mut x)
}
"""
        _, _, _, diagnostics = compile_source(source)
        self.assertEqual([(d.code, d.message) for d in diagnostics],
                         [("E112", "Overlapping access to 'x' in call to update")])
