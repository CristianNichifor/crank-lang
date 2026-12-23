"""Checker.substitute resolves one generic application once per checker.

The table is the checker's own and is tied to its generic data and to the comptime
names in scope. The comparison arm resolves every application at its site, as before:
diagnostics, canonical IR and emitted C must not differ by a byte.
"""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Checker, Fault, Ty
from crank_lang.frontend.generic_data import GenericData
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

GOOD = """type Pair(comptime T: Type) { left: T, right: T }
type Reading { celsius: i32, steady: bool }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    return Pair(T) { left: pair.right, right: pair.left }
}

fn nested(comptime T: Type, pair: Pair(Pair(T))) -> Pair(T) { return swapped(pair.left) }

fn first(comptime T: Type, items: []T) -> T { return items[0] }

fn main() -> i32 {
    let pair = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let again = swapped(pair)
    let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })
    let inner = nested(Pair(Pair(i32)) { left: pair, right: again })
    let values = [3]i32 { 5, 6, 7 }
    let cold = Reading { celsius: 2, steady: true }
    let text = view("ab")
    return pair.left + again.left + (wide.right as i32) + inner.left + first(i32, view(values)) + cold.celsius + (text[0] as i32)
}
"""
# One fault per file: a wrong argument, a borrowed generic argument, an unknown generic argument.
BAD = (
    GOOD.replace("let again = swapped(pair)", "let again = swapped(i64, pair)"),
    GOOD.replace("fn first(comptime T: Type, items: []T) -> T { return items[0] }",
                 "fn first(comptime T: Type, items: []T) -> T { return items[0] }\n"
                 "fn held(pair: Pair(Missing)) -> i32 { return 0 }"),
    GOOD.replace("let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })",
                 "let wide = swapped(i64, Pair(i32) { left: 3, right: 4 })"),
)


def _unshared(self, ty, mapping):
    """Checker.substitute as it was: every application is built and resolved at its site."""
    if ty.name in mapping: return mapping[ty.name]
    size = ty.size
    if isinstance(size, frontend.affine.Affine):
        size = size.substitute(mapping, self.current.token)
        if not size.terms: size = size.constant if ty.name == "@simd.Vector" else frontend.affine.concrete(size, self.current.token, frontend.affine.MAX_ARRAY)
    elem = self.substitute(ty.elem, mapping) if ty.elem else None
    args = tuple(self.substitute(arg, mapping) for arg in ty.args)
    result = ty if elem is ty.elem and size is ty.size and args == ty.args else Ty(ty.name, elem, size, args)
    return self.resolve_data_type(result, self.current) if result.args or result.name == "@simd.Vector" else result


def _load(folder, source):
    path = Path(folder) / "main.crk"
    path.write_text(source)
    try:
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    except Fault as fault:
        checker, diagnostics = None, [fault.diagnostic]
    return checker, diagnostics


def _compile(folder, source):
    """(diagnostics, canonical IR hash, emitted C) of a one-file program at one fixed path."""
    checker, diagnostics = _load(folder, source)
    rendered = [(d.code, d.message, d.hint, d.token.line, d.token.col, d.token.start, d.token.end,
                 tuple((message, token.line, token.col) for message, token in d.notes))
                for d in diagnostics]
    if diagnostics: return rendered, None, None
    ir = lower(checker, stable_bindings=True)
    emitted, _ = CBackend(ir, profile="hosted").generate()
    return rendered, canonical_ir_sha256(ir), emitted


class SubstitutedApplications(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.checker, diagnostics = _load(self.folder, GOOD)
        self.assertEqual(diagnostics, [])
        self.checker.current = next(n for n in self.checker.program.children if n.kind == "fn" and n.value.endswith("main"))
        self.checker.generics = set()
        self.template, = self.checker.data.templates  # the name generic data gave Pair
        self.pair = Ty(self.template, args=(Ty("T"),))

    def test_an_application_is_resolved_once(self):
        checker = self.checker
        with mock.patch.object(GenericData, "resolve", autospec=True, side_effect=GenericData.resolve) as resolve:
            one = checker.substitute(self.pair, {"T": Ty("u8")})
            first = resolve.call_count
            other = checker.substitute(Ty(self.template, args=(Ty("T"),)), {"T": Ty("u8")})
            self.assertGreater(first, 0)
            self.assertEqual(resolve.call_count, first)
        self.assertIs(one, other)
        self.assertEqual(checker.data.applications[one.name], (self.template, (Ty("u8"),)))
        self.assertIs(checker.records[one.name], checker.data.concrete[one.name])
        # The same answer as the site-by-site rule, and as a type written in the source.
        self.assertIs(_unshared(checker, self.pair, {"T": Ty("u8")}), one)
        self.assertIsNot(checker.substitute(self.pair, {"T": Ty("u16")}), one)
        self.assertIs(checker.substitute(self.pair, {"T": Ty("i32")}), checker.data.instances[(self.template, (Ty("i32"),))])

    def test_the_records_are_left_as_a_resolution_leaves_them(self):
        checker = self.checker
        one = checker.substitute(self.pair, {"T": Ty("u8")})
        del checker.records[one.name]
        self.assertIs(checker.substitute(self.pair, {"T": Ty("u8")}), one)
        self.assertIs(checker.records[one.name], checker.data.concrete[one.name])

    def test_the_comptime_names_in_scope_are_part_of_the_question(self):
        checker = self.checker
        checker.generics = {"U"}
        symbolic = checker.substitute(self.pair, {"T": Ty("U")})
        self.assertEqual(symbolic, Ty(self.template, args=(Ty("U"),)))
        checker.generics = set()  # U names nothing here: the kept answer must not be given
        with self.assertRaises(Fault) as raised:
            checker.substitute(self.pair, {"T": Ty("U")})
        self.assertEqual(raised.exception.diagnostic.code, "E130")
        checker.generics = {"U"}
        self.assertEqual(checker.substitute(self.pair, {"T": Ty("U")}), symbolic)

    def test_a_fault_is_reported_at_each_site_and_never_kept(self):
        checker = self.checker
        functions = [n for n in checker.program.children if n.kind == "fn"][:2]
        seen = []
        for function in functions * 2:
            checker.current = function
            with self.assertRaises(Fault) as raised:
                checker.substitute(self.pair, {"T": Ty("ref", Ty("u8"))})
            self.assertEqual(raised.exception.diagnostic.code, "E172")
            seen.append(raised.exception.diagnostic.token)
        self.assertIsNot(functions[0].token, functions[1].token)
        self.assertEqual([token is function.token for token, function in zip(seen, functions * 2)], [True] * 4)
        self.assertNotIn("ref", "".join(str(key) for key in checker._substituted[1]))

    def test_the_table_is_one_checkers_and_one_generic_datas(self):
        checker = self.checker
        other, diagnostics = _load(self.folder, GOOD)
        self.assertEqual(diagnostics, [])
        self.assertIsNot(checker._substituted[1], other._substituted[1])
        one = checker.substitute(self.pair, {"T": Ty("u8")})
        self.assertIs(checker._substituted[0], checker.data)
        # A copy that checks against other generic data starts its own table and leaves this one alone.
        kept = dict(checker._substituted[1])
        context = copy.copy(checker)
        context.data = checker.data.fork()
        context.records = dict(checker.records)
        fresh = context.substitute(self.pair, {"T": Ty("u16")})
        self.assertIs(context._substituted[0], context.data)
        self.assertIs(checker._substituted[0], checker.data)
        self.assertEqual(checker._substituted[1], kept)
        self.assertNotIn(fresh.name, checker.data.concrete)
        self.assertIs(context.substitute(self.pair, {"T": Ty("u8")}), one)
        # Nothing at module level holds what a checker resolved.
        held = [name for name, value in vars(frontend).items()
                if type(value) in (dict, list, set, tuple) and any(item is one for item in (value.values() if type(value) is dict else value))]
        self.assertEqual(held, [])

    def test_other_shapes_take_the_site_by_site_path(self):
        checker = self.checker
        before = dict(checker._substituted[1])
        plain, view = Ty("Reading"), Ty("slice", Ty("T"))
        self.assertIs(checker.substitute(plain, {"T": Ty("u8")}), plain)
        self.assertEqual(checker.substitute(view, {"T": Ty("u8")}), Ty("slice", Ty("u8")))
        self.assertEqual(checker.substitute(Ty("array", Ty("T"), 4), {"T": Ty("u8")}), Ty("array", Ty("u8"), 4))
        self.assertEqual(checker._substituted[1], before)


class SharedCheckerTypes(unittest.TestCase):
    def test_record_literals_and_string_views_share_their_types(self):
        with tempfile.TemporaryDirectory() as folder:
            checker, diagnostics = _load(folder, GOOD)
        self.assertEqual(diagnostics, [])
        self.assertIs(checker._named_types["Reading"], checker._named_types["Reading"])
        self.assertEqual(checker._named_types["Reading"], Ty("Reading"))
        self.assertEqual(frontend._BYTE_VIEW, Ty("slice", Ty("u8")))
        self.assertEqual(str(frontend._BYTE_VIEW), "[]u8")

    def test_output_is_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            for source in (GOOD, *BAD):
                shared = _compile(folder, source)
                with mock.patch.object(Checker, "substitute", _unshared):
                    unshared = _compile(folder, source)
                self.assertEqual(shared, unshared)
                self.assertEqual(shared[1] is None, source is not GOOD)
            self.assertEqual([_compile(folder, source)[0][0][0] for source in BAD], ["E103", "E130", "E103"])
            self.assertIn("Expected Pair(i64), found Pair(i32)", _compile(folder, BAD[0])[0][0][1])


if __name__ == "__main__":
    unittest.main()
