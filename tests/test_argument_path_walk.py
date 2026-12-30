"""A call's field path is identified once, including the root that lends it."""
from unittest import TestCase
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, Node, compile_source


def previous_path(checker, node):
    """Reference walk before sharing the root with the disjointness check."""
    base, path = checker.field_path(node)
    if base.kind != "name" or not path:
        return ()
    ty = checker.root_type(node)
    if ty is None or not checker.ask_type(Checker._fields_apart, ty):
        return ()
    if node.kind == "prefix":
        node = node.children[0]
    while node is not base:
        for index in node.children[1:]:
            if (base.value in checker.read_roots(index) or checker.mentions(index, base.value)) and not checker.plain_operand(index):
                return ()
        node = node.children[0]
    return path


class ArgumentPathWalkTests(TestCase):
    def checked(self, source, reference=False):
        walks = []
        original = Checker.field_path

        def counted(checker, node):
            walks.append(node.kind)
            return original(checker, node)

        path = previous_path if reference else Checker.argument_field_path
        def argument(checker, node):
            with patch.object(Checker, "field_path", counted):
                return path(checker, node)

        with patch.object(Checker, "argument_field_path", argument):
            program, _, _, errors = compile_source(source)
        return program.dump(), [(e.code, e.message, e.hint, e.token.start) for e in errors], walks

    def test_only_projected_arguments_need_a_walk(self):
        source = """
type Row { value: i32 }
fn accept(a: i32, b: i32, c: i32) {}
fn main() {
    let n = 1
    let row = Row { value: 2 }
""" + "    accept(n, 3, row.value)\n" * 24 + "}\n"
        before, _, old = self.checked(source, True)
        after, errors, new = self.checked(source)
        self.assertEqual(errors, [])
        self.assertEqual(before, after)
        self.assertEqual(old.count("member"), 48)
        self.assertEqual(new.count("member"), 24)
        self.assertEqual(len(old) - len(new), 72)

    def test_outer_members_do_not_extend_paths_past_indirection(self):
        base = Node("name", None, "table")
        rows = Node("member", None, "rows", [Node("member", None, "part", [base])])
        for kind in ("index", "slice", "deref"):
            indirect = Node(kind, None, children=[rows])
            field = Node("member", None, "item", [indirect])
            place = Node("prefix", None, "mut", [field])
            with self.subTest(kind=kind):
                root, path = Checker.field_path(None, place)
                self.assertIs(root, base)
                self.assertEqual(path, ("part", "rows"))

    def test_overlap_diagnostics_and_field_marks_agree(self):
        for other, expected in (("t.other", []), ("t.row.values[1]", ["E112"])):
            with self.subTest(other=other):
                source = """
type Row { values: [2]i32 }
type Table { row: Row, other: i32 }
fn put(a: mut i32, b: mut i32) { a = 1 b = 2 }
fn run(t: mut Table) {
    put(mut t.row.values[0], mut """ + other + """)
}
"""
                before, errors, _ = self.checked(source, True)
                after, actual, _ = self.checked(source)
                self.assertEqual([e[0] for e in actual], expected)
                self.assertEqual(actual, errors)
                self.assertEqual(after, before)
