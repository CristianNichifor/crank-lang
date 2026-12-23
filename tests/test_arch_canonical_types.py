"""Bare named types are built once per Parser or Checker, never per process.

The comparison arm turns the tables off: every type is then built at its site, as
it was before, and diagnostics, canonical IR and emitted C must not differ by a byte.
"""
import gc
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Checker, Fault, Node, Parser, Token, Ty, type_operand
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

GOOD = """type Pair(comptime T: Type) { left: T, right: T }
type Reading { celsius: i32, steady: bool }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    return Pair(T) { left: pair.right, right: pair.left }
}

fn first(comptime T: Type, items: []T) -> T { return items[0] }

fn warmest(a: Reading, b: Reading) -> Reading {
    if a.celsius > b.celsius { return a }
    return b
}

fn main() -> i32 {
    let pair = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })
    let values = [3]i32 { 5, 6, 7 }
    let cold = Reading { celsius: 2, steady: true }
    let warm = warmest(cold, Reading { celsius: 9, steady: false })
    return pair.left + (wide.right as i32) + first(i32, view(values)) + warm.celsius
}
"""
# One fault per file: a wrong argument type, an unknown type, a generic argument that is no type.
BAD = (
    GOOD.replace("warmest(cold, Reading { celsius: 9, steady: false })", "warmest(cold, pair)"),
    GOOD.replace("fn warmest(a: Reading, b: Reading)", "fn warmest(a: Reading, b: Missing)"),
    GOOD.replace("first(i32, view(values))", "first(3, view(values))"),
)


def _uncanonical(types, name):
    return Ty(name)


def _token():
    return Token("id", "x", 0, 1, 1, 1)


def _compile(folder, source):
    """(diagnostics, canonical IR hash, emitted C) of a one-file program at one fixed path."""
    path = Path(folder) / "main.crk"
    path.write_text(source)
    try:
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    except Fault as fault:
        checker, diagnostics = None, [fault.diagnostic]
    rendered = [(d.code, d.message, d.hint, d.token.line, d.token.col, d.token.start, d.token.end,
                 tuple((message, token.line, token.col) for message, token in d.notes))
                for d in diagnostics]
    if diagnostics: return rendered, None, None
    ir = lower(checker, stable_bindings=True)
    emitted, _ = CBackend(ir, profile="hosted").generate()
    return rendered, canonical_ir_sha256(ir), emitted


class CanonicalNamedTypes(unittest.TestCase):
    def test_a_parser_builds_each_bare_name_once(self):
        parser = Parser("fn f(a: Reading, b: Reading, c: i32) -> Reading { return a }")
        function = parser.program().children[0]
        a, b, c = (p.attrs["type"] for p in function.attrs["params"])
        self.assertIs(a, b)
        self.assertIs(a, function.attrs["return"])
        self.assertEqual((a, c), (Ty("Reading"), Ty("i32")))
        self.assertEqual(hash(a), hash(Ty("Reading")))
        self.assertEqual(str(a), "Reading")
        self.assertEqual(set(parser._named_types), {"Reading", "i32"})

    def test_the_table_is_one_parsers_own(self):
        first, second = Parser("fn f(a: Reading) {}"), Parser("fn f(a: Reading) {}")
        one = first.program().children[0].attrs["params"][0].attrs["type"]
        other = second.program().children[0].attrs["params"][0].attrs["type"]
        self.assertEqual(one, other)
        self.assertIsNot(one, other)
        self.assertIsNot(first._named_types, second._named_types)
        self.assertIsNot(Checker(Node("program", _token()))._named_types,
                         Checker(Node("program", _token()))._named_types)
        # Nothing at module level holds what a parser made.
        held = [value for value in vars(frontend).values()
                if type(value) is dict and any(item is one for item in value.values())]
        self.assertEqual(held, [])

    def test_only_a_bare_name_is_shared(self):
        parser = Parser("fn f(a: []u8, b: []u8, c: Pair(u8), d: Pair(u8), e: E!u8, g: E!u8) {}")
        a, b, c, d, e, g = (p.attrs["type"] for p in parser.program().children[0].attrs["params"])
        for left, right in ((a, b), (c, d), (e, g)):
            self.assertEqual(left, right)
            self.assertIsNot(left, right)
        self.assertEqual(e, Ty("error", Ty("u8"), Ty("E")))
        self.assertIs(e.size, g.size)
        self.assertEqual(set(parser._named_types), {"u8", "E"})

    def test_type_operand_takes_the_callers_table_or_none(self):
        token = _token()
        name = Node("name", token, "Reading")
        applied = Node("call", token, children=[Node("name", token, "Buffer"), Node("name", token, "Reading")])
        self.assertIsNot(type_operand(name), type_operand(name))
        table = {}
        self.assertIs(type_operand(name, types=table), type_operand(name, types=table))
        self.assertEqual(type_operand(name, types=table), type_operand(name))
        buffer = type_operand(applied, types=table)
        self.assertEqual(buffer, Ty("buffer", Ty("Reading")))
        self.assertIs(buffer.elem, table["Reading"])
        self.assertEqual(list(table), ["Reading"])

    def test_a_name_that_is_no_string_is_not_kept(self):
        table = {}
        self.assertEqual(frontend._named_type(table, None), Ty(None))
        self.assertEqual(table, {})

    def test_substitute_returns_the_type_it_leaves_alone(self):
        checker = Checker(Node("program", _token()))
        checker.current = Node("fn", _token(), "f")
        plain, element = Ty("Reading"), Ty("T")
        view = Ty("slice", element)
        mapping = {"T": Ty("i32")}
        self.assertIs(checker.substitute(plain, mapping), plain)
        self.assertIs(checker.substitute(element, mapping), mapping["T"])
        self.assertEqual(checker.substitute(view, mapping), Ty("slice", Ty("i32")))
        unchanged = Ty("slice", plain)
        self.assertIs(checker.substitute(unchanged, mapping), unchanged)
        sized = Ty("array", Ty("u8"), 4)
        self.assertIs(checker.substitute(sized, mapping), sized)

    def test_tables_die_with_their_owner(self):
        import weakref
        parser = Parser("fn f(a: Reading) {}")
        parser.program()
        table = parser._named_types
        kept = weakref.ref(table["Reading"])
        del parser, table
        gc.collect()
        self.assertIsNone(kept())


class SameOutputWithAndWithoutTables(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def both(self, source):
        shared = _compile(self.folder, source)
        with mock.patch.object(frontend, "_named_type", _uncanonical):
            plain = _compile(self.folder, source)
        return shared, plain

    def test_ir_and_emitted_c_do_not_change(self):
        shared, plain = self.both(GOOD)
        self.assertEqual(shared[0], [])
        self.assertIsNotNone(shared[1])
        self.assertEqual(shared[1], plain[1])
        self.assertEqual(shared[2], plain[2])
        self.assertEqual(shared, _compile(self.folder, GOOD))

    def test_diagnostics_do_not_change(self):
        codes = []
        for source in BAD:
            shared, plain = self.both(source)
            self.assertTrue(shared[0])
            self.assertEqual(shared, plain)
            codes.append(shared[0][0][0])
        self.assertEqual(len(set(codes)), len(BAD), codes)


if __name__ == "__main__":
    unittest.main()
