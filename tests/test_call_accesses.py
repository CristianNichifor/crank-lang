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

    def test_tail_after_last_writer_omits_duplicate_walks_and_ordering(self):
        source = """
fn use(out: mut i32, a: i32, b: i32, c: i32, d: i32) {}
fn run(x: mut i32, y: i32) { use(mut x, y, y + 1, 0, x + 1) }
"""
        shared, mentioned = [], []
        original_shared, original_mentioned = Checker.shared_roots, Checker.mentioned_roots

        def storage(checker, node):
            shared.append(node.value)
            return original_shared(checker, node)

        def names(checker, node):
            mentioned.append(node.value)
            return original_mentioned(checker, node)

        with (patch.object(Checker, "shared_roots", storage),
              patch.object(Checker, "mentioned_roots", names),
              patch.object(Checker, "report_order", side_effect=AssertionError("no conflict to order"))):
            program, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(shared, ["x"])
        self.assertEqual(mentioned, ["y", "+", 0, "+"])
        self.assertEqual(sum("settled_read" in n.attrs for n in nodes(program)), 1)

    def test_index_operand_and_inner_writes_still_leave_origin_marks(self):
        source = """
fn use(i: mut usize, a: i32, b: usize) {}
fn next(i: mut usize) -> usize { i += 1 return i }
fn run(i: mut usize, xs: []i32) { use(mut i, xs[i], next(mut i)) }
"""
        program, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        call = next(n for n in nodes(program) if n.attrs.get("callee") == "use")
        self.assertTrue(call.children[2].attrs["settled_read"])
        self.assertTrue(call.children[3].attrs["settled_write"])
        self.assertTrue(call.attrs["settled_write"])

    def test_an_intervening_read_stays_live_until_the_last_writer(self):
        for expr in ("y", "x + y"):
            source = f"""
fn use(a: mut i32, b: i32, c: mut i32) {{}}
fn run(x: mut i32, y: mut i32) {{ use(mut x, {expr}, mut y) }}
"""
            with self.subTest(expr=expr):
                errors = compile_source(source)[-1]
                self.assertEqual([(e.code, e.message) for e in errors],
                                 [("E112", "Overlapping access to 'y' in call to use")])

    def test_trailing_ref_still_conflicts_with_mutable_place(self):
        source = """
fn use(a: mut i32, b: ref i32) {}
fn run(x: mut i32) { use(mut x, ref x) }
"""
        errors = compile_source(source)[-1]
        self.assertEqual([(e.code, e.message) for e in errors],
                         [("E112", "Overlapping access to 'x' in call to use")])
