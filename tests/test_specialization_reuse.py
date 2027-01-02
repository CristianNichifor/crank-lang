"""Repeated generic specialization reuses what one compilation already resolved.

GenericData.resolve keeps what a closed application resolved to, and Checker.sync_records
copies only the instances made since its last copy. Both tables belong to one generic data
or one checker. The comparison arm resolves every application at its site and copies every
instance each time, as before: diagnostics, records, canonical IR and emitted C must match.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Checker, Fault, Node, Token, Ty
from crank_lang.frontend.generic_data import GenericData
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from tools.bench.edit_support import canonical_ir_sha256

GOOD = """type Pair(comptime T: Type) { left: T, right: T }
type Box(comptime T: Type) { value: T }
enum Maybe(comptime T: Type) { Nothing, Just(T) }
type Reading { celsius: i32, steady: bool }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    return Pair(T) { left: pair.right, right: pair.left }
}

fn boxed(comptime T: Type, value: T) -> Box(T) { return Box(T) { value: value } }

fn opened(comptime T: Type, box: Box(T)) -> T { return box.value }

fn chosen(comptime T: Type, item: Maybe(T), fallback: T) -> T {
    match item {
        Maybe.Just(v) { return v }
        Maybe.Nothing { return fallback }
    }
}

fn main() -> i32 {
    let pair = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let again = swapped(pair)
    let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })
    let cold = boxed(Reading, Reading { celsius: 2, steady: true })
    let nested = swapped(Pair(Box(i32)) { left: boxed(i32, 5), right: boxed(i32, 6) })
    let some = Maybe(i32).Just(opened(nested.left))
    return pair.left + again.left + (wide.right as i32) + opened(Reading, cold).celsius + chosen(some, 0)
}
"""
_DEEP = "Box(" * 70 + "i32" + ")" * 70
# One first fault per file: a wrong argument, an unknown generic argument, a borrowed generic
# argument after the same template resolved, and storage past the nesting limit.
BAD = (
    GOOD.replace("let again = swapped(pair)", "let again = swapped(i64, pair)"),
    GOOD.replace("fn main() -> i32 {", "fn held(pair: Pair(Missing)) -> i32 { return 0 }\n\nfn main() -> i32 {"),
    GOOD.replace("fn main() -> i32 {", "fn held(pair: Pair(i32), other: Pair(ref i32)) -> i32 { return 0 }\n\nfn main() -> i32 {"),
    GOOD.replace("fn main() -> i32 {", f"fn deep(box: {_DEEP}) -> i32 {{ return 0 }}\n\nfn main() -> i32 {{"),
)


def _every_instance(self, ty=None):
    """Checker.sync_records as it was: every instance is copied after every resolution."""
    self.records.update(self.data.concrete)


_symbolic = GenericData.symbolic_declaration


def _fresh_fields(self, ty, node, symbolic):
    self.symbolic_fields.clear()
    return _symbolic(self, ty, node, symbolic)


_resolve = GenericData.resolve


def _at_each_site(self, ty, node, mapping, symbolic):
    """GenericData.resolve as it was: nothing an earlier resolution found is used."""
    self.resolved.clear()
    return _resolve(self, ty, node, mapping, symbolic)


def _load(folder, source):
    path = Path(folder) / "main.crk"
    path.write_text(source)
    try:
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    except Fault as fault:
        checker, diagnostics = None, [fault.diagnostic]
    return checker, diagnostics


def _compile(folder, source):
    """What one compile of a one-file program at one fixed path shows to the rest of the compiler."""
    checker, diagnostics = _load(folder, source)
    rendered = [(d.code, d.message, d.hint, d.token.line, d.token.col, d.token.start, d.token.end,
                 tuple((message, token.line, token.col) for message, token in d.notes))
                for d in diagnostics]
    if diagnostics: return rendered, None, None, None
    records = [(name, node.attrs.get("display_name")) for name, node in checker.records.items()]
    ir = lower(checker, stable_bindings=True)
    emitted, _ = CBackend(ir, profile="hosted").generate()
    return rendered, records, canonical_ir_sha256(ir), emitted


class _Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def loaded(self):
        checker, diagnostics = _load(self.folder, GOOD)
        self.assertEqual(diagnostics, [])
        checker.current = next(n for n in checker.program.children if n.kind == "fn" and n.value.endswith("main"))
        checker.generics = set()
        return checker

    def template(self, checker, name):
        return next(key for key in checker.data.templates if key.endswith(name))


class SameCompilation(_Folder):
    def both(self, source):
        fast = _compile(self.folder, source)
        with mock.patch.object(Checker, "sync_records", _every_instance), \
                mock.patch.object(GenericData, "symbolic_declaration", _fresh_fields), \
                mock.patch.object(GenericData, "resolve", _at_each_site):
            slow = _compile(self.folder, source)
        self.assertEqual(fast, slow)
        return fast

    def test_map_nested_fields_are_substituted_once_per_symbolic_application(self):
        source = """import "core:map"
error Error { include map.Error }
fn work(key: []u8) -> Error!i32 {
    mut heap = system_allocator()
    mut table = try map.new(i32, mut heap, 1)
    try map.add(i32, mut table, key, 1)
    return 0
}
fn main() {}
"""
        def checked(symbolic):
            with mock.patch.object(GenericData, "symbolic_declaration", symbolic), \
                    mock.patch.object(GenericData, "fields", autospec=True, side_effect=GenericData.fields) as resolve:
                checker, diagnostics = _load(self.folder, source)
            self.assertEqual(diagnostics, [])
            calls = [call.args[1].value for call in resolve.call_args_list if call.args[-1]]
            return checker.program.dump(), calls

        fast, reduced = checked(_symbolic)
        slow, repeated = checked(_fresh_fields)
        self.assertEqual(fast, slow)
        for suffix in ("_Map", "_Entry"):
            self.assertGreater(sum(name.endswith(suffix) for name in repeated), 1)
            self.assertEqual(sum(name.endswith(suffix) for name in reduced), 1)

    def test_a_valid_program_compiles_to_the_same_records_ir_and_c(self):
        diagnostics, records, ir, emitted = self.both(GOOD)
        self.assertEqual(diagnostics, [])
        shown = [display for _, display in records if display]
        for name in ("Pair(i32)", "Pair(i64)", "Box(Reading)", "Box(i32)", "Pair(Box(i32))", "Maybe(i32)"):
            self.assertEqual(shown.count(name), 1, name)
        self.assertIsNotNone(ir)
        self.assertIn("main", emitted)

    def test_each_fault_keeps_its_code_text_and_span(self):
        codes = []
        for source in BAD:
            diagnostics, _, ir, _ = self.both(source)
            self.assertTrue(diagnostics)
            self.assertIsNone(ir)
            codes.append(diagnostics[0][0])
        self.assertEqual(codes, ["E103", "E130", "E172", "E183"])

    def test_the_nesting_limit_names_the_same_site(self):
        diagnostics, *_ = self.both(BAD[3])
        code, message, _, line, *_ = diagnostics[0]
        self.assertEqual((code, message), ("E183", "Generic data storage exceeds 64 nested levels"))
        self.assertEqual(line, BAD[3].splitlines().index(next(text for text in BAD[3].splitlines() if text.startswith("fn deep"))) + 1)


class ResolvedApplications(_Folder):
    def setUp(self):
        super().setUp()
        self.checker = self.loaded()
        self.data = self.checker.data
        self.pair, self.box = self.template(self.checker, "Pair"), self.template(self.checker, "Box")
        self.site = Node("type_use", self.checker.program.token)

    def test_symbolic_field_types_are_resolved_once_but_each_use_owns_its_nodes(self):
        data = self.data
        ty = Ty(self.pair, args=(Ty(self.box, args=(Ty("U"),)),))
        with mock.patch.object(data, "fields", wraps=data.fields) as resolve:
            first = data.symbolic_declaration(ty, self.site, {"U"})
            first.children[0].attrs["type"] = Ty("bool")
            first.children.pop()
            second = data.symbolic_declaration(ty, self.site, {"U"})
            self.assertEqual(resolve.call_count, 1)
            self.assertEqual([field.attrs["type"] for field in second.children], [ty.args[0]] * 2)
            data.symbolic_declaration(ty, self.site, {"U", "V"})
            self.assertEqual(resolve.call_count, 2)
            other = Ty(self.pair, args=(Ty("U"),))
            data.symbolic_declaration(other, self.site, {"U"})
            self.assertEqual(resolve.call_count, 3)

    def test_fork_cannot_publish_new_symbolic_answers_to_parent(self):
        ty = Ty(self.pair, args=(Ty("V"),))
        fork = self.data.fork()
        fork.symbolic_declaration(ty, self.site, {"V"})
        key = (ty, frozenset({"V"}))
        self.assertIn(key, fork.symbolic_fields)
        self.assertNotIn(key, self.data.symbolic_fields)

    def test_a_closed_application_is_admitted_and_interned_once(self):
        data, ty = self.data, Ty(self.pair, args=(Ty(self.box, args=(Ty("u8"),)),))
        with mock.patch.object(GenericData, "check_argument", autospec=True, side_effect=GenericData.check_argument) as admitted, \
                mock.patch.object(GenericData, "instantiate", autospec=True, side_effect=GenericData.instantiate) as interned:
            one = data.resolve(ty, self.site, {}, frozenset())
            first = admitted.call_count, interned.call_count
            other = data.resolve(Ty(self.pair, args=(Ty(self.box, args=(Ty("u8"),)),)), self.site, {}, frozenset())
            self.assertGreater(min(first), 0)
            self.assertEqual((admitted.call_count, interned.call_count), first)
        self.assertIs(one, other)
        inner = data.instances[(self.box, (Ty("u8"),))]
        self.assertEqual(data.applications[one.name], (self.pair, (inner,)))
        self.assertEqual(data.concrete[one.name].attrs["display_name"], "Pair(Box(u8))")
        # The same answer as the site-by-site rule.
        self.assertIs(_at_each_site(data, ty, self.site, {}, frozenset()), one)

    def test_distinct_applications_stay_distinct(self):
        data = self.data
        resolve = lambda *arguments: data.resolve(Ty(self.pair, args=arguments), self.site, {}, frozenset())
        small, large, known = resolve(Ty("u8")), resolve(Ty("u16")), resolve(Ty("i32"))
        self.assertEqual(len({small, large, known}), 3)
        self.assertIs(known, data.instances[(self.pair, (Ty("i32"),))])
        self.assertIsNot(data.resolve(Ty(self.box, args=(Ty("u8"),)), self.site, {}, frozenset()), small)
        self.assertEqual([data.concrete[ty.name].attrs["type_arguments"] for ty in (small, large)], [(Ty("u8"),), (Ty("u16"),)])

    def test_the_comptime_names_in_scope_are_part_of_the_question(self):
        data, ty = self.data, Ty(self.pair, args=(Ty("U"),))
        self.assertEqual(data.resolve(ty, self.site, {}, {"U"}), ty)
        self.assertEqual(data.resolve(ty, self.site, {}, {"U"}), ty)
        with self.assertRaises(Fault) as unknown:  # U is no type once it is not a comptime name
            data.resolve(ty, self.site, {}, frozenset())
        self.assertEqual(unknown.exception.diagnostic.code, "E130")
        self.assertNotIn((self.pair, (Ty("U"),)), data.instances)

    def test_a_mapping_is_substituted_every_time(self):
        data, ty = self.data, Ty(self.pair, args=(Ty("T"),))
        small = data.resolve(ty, self.site, {"T": Ty("u8")}, frozenset())
        large = data.resolve(ty, self.site, {"T": Ty("u16")}, frozenset())
        self.assertEqual((data.applications[small.name], data.applications[large.name]),
                         ((self.pair, (Ty("u8"),)), (self.pair, (Ty("u16"),))))

    def test_a_fault_is_reported_at_each_site_and_never_kept(self):
        data, ty = self.data, Ty(self.pair, args=(Ty("Missing"),))
        before = len(data.resolved), len(data.instances)
        for line in (3, 9):
            token = Token("name", "Missing", 0, 7, line, 5)
            with self.assertRaises(Fault) as raised:
                data.resolve(ty, Node("type_use", token), {}, frozenset())
            self.assertEqual((raised.exception.diagnostic.code, raised.exception.diagnostic.token), ("E130", token))
        self.assertEqual((len(data.resolved), len(data.instances)), before)

    def test_the_first_site_of_an_instance_is_kept(self):
        data, ty = self.data, Ty(self.pair, args=(Ty("u8"),))
        first, later = (Node("type_use", Token("name", "Pair", 0, 4, line, 5)) for line in (3, 9))
        one = data.resolve(ty, first, {}, frozenset())
        self.assertIs(data.resolve(ty, later, {}, frozenset()), one)
        self.assertIs(data.sites[one.name], first)

    def test_a_fork_resolves_for_itself(self):
        data, ty = self.data, Ty(self.pair, args=(Ty("u8"),))
        known = data.resolve(Ty(self.pair, args=(Ty("i32"),)), self.site, {}, frozenset())
        fork = data.fork()
        self.assertIsNot(fork.resolved, data.resolved)
        self.assertIs(fork.resolve(Ty(self.pair, args=(Ty("i32"),)), self.site, {}, frozenset()), known)
        made = fork.resolve(ty, self.site, {}, frozenset())
        self.assertIn(made.name, fork.concrete)
        self.assertNotIn(made.name, data.concrete)
        self.assertNotIn((self.pair, (Ty("u8"),)), data.instances)
        # The source data then names its own instances, whatever the fork made first.
        other = data.resolve(Ty(self.box, args=(Ty("u8"),)), self.site, {}, frozenset())
        self.assertEqual(other.name, made.name)
        self.assertEqual(data.applications[other.name], (self.box, (Ty("u8"),)))
        self.assertEqual(fork.applications[made.name], (self.pair, (Ty("u8"),)))
        self.assertIs(fork.resolve(ty, self.site, {}, frozenset()), made)
        self.assertNotEqual(data.resolve(ty, self.site, {}, frozenset()), made)


class _Counted(dict):
    """Records that count what update() copies and which instances are stored one by one."""
    copied = stored = 0

    def update(self, other=(), **more):
        self.copied += len(other)
        dict.update(self, other, **more)

    def __setitem__(self, name, value):
        self.stored += 1
        dict.__setitem__(self, name, value)


class SyncedRecords(_Folder):
    def setUp(self):
        super().setUp()
        self.checker = self.loaded()
        self.pair = Ty(self.template(self.checker, "Pair"), args=(Ty("T"),))

    def test_only_new_instances_are_copied_in_the_order_they_were_made(self):
        checker = self.checker
        checker.sync_records()
        records = checker.records = _Counted(checker.records)
        checker.sync_records()  # another table of records: all of them once
        known = len(checker.data.concrete)
        self.assertEqual((records.copied, records.stored), (known, 0))
        made = [checker.substitute(self.pair, {"T": Ty(name)}) for name in ("u8", "u16", "u64")]
        self.assertEqual((records.copied, records.stored), (known, 3))
        for _ in range(4):
            self.assertEqual([checker.substitute(self.pair, {"T": Ty(name)}) for name in ("u8", "u16", "u64")], made)
            checker.resolve_data_type(Ty(self.pair.name, args=(Ty("u8"),)), checker.current)
        self.assertEqual((records.copied, records.stored), (known, 3))
        self.assertEqual(len(checker.data.concrete), known + 3)
        self.assertEqual(list(records)[-3:], [ty.name for ty in made])
        self.assertEqual(list(records)[-3:], list(checker.data.concrete)[-3:])
        for ty in made:
            self.assertIs(records[ty.name], checker.data.concrete[ty.name])

    def test_the_records_hold_what_a_copy_of_every_instance_would(self):
        checker = self.checker
        for name in ("u8", "u16"):
            checker.substitute(self.pair, {"T": Ty(name)})
            checker.nominal_declaration(Ty(self.pair.name, args=(Ty("U"),)))
        expected = dict(checker.records)
        _every_instance(checker)
        self.assertEqual(list(checker.records.items()), list(expected.items()))

    def test_a_removed_or_replaced_record_of_the_result_is_restored(self):
        checker = self.checker
        one = checker.substitute(self.pair, {"T": Ty("u8")})
        del checker.records[one.name]
        self.assertIs(checker.substitute(self.pair, {"T": Ty("u8")}), one)
        self.assertIs(checker.records[one.name], checker.data.concrete[one.name])
        checker.records[one.name] = Node("type", checker.program.token, one.name)
        self.assertIs(checker.resolve_data_type(Ty(self.pair.name, args=(Ty("u8"),)), checker.current), one)
        self.assertIs(checker.records[one.name], checker.data.concrete[one.name])

    def test_a_checker_with_other_generic_data_copies_all_of_its_instances(self):
        import copy
        checker = self.checker
        checker.sync_records()
        context = copy.copy(checker)
        context.data = checker.data.fork()
        context.records = dict(checker.records)
        made = context.substitute(self.pair, {"T": Ty("u8")})
        for name, node in context.data.concrete.items():
            self.assertIs(context.records[name], node)
        self.assertNotIn(made.name, checker.records)
        # The source checker is not told that the fork's instances are its own.
        own = checker.substitute(Ty(self.template(checker, "Box"), args=(Ty("T"),)), {"T": Ty("u8")})
        self.assertEqual(own.name, made.name)
        self.assertIs(checker.records[own.name], checker.data.concrete[own.name])
        self.assertIsNot(checker.records[own.name], context.records[made.name])


if __name__ == "__main__":
    unittest.main()
