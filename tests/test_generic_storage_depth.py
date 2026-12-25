"""The generic storage depth check reads the type slots that rewrite already resolved.

GenericData.run rewrites every declaration that is not a template and then refuses storage
past 64 levels (E183). The rewrite now keeps each written type slot it resolves, so the check
walks the rewritten declarations again only to report a fault. The comparison arm is the
check as it was, one walk of the whole program: slots, diagnostics, records, canonical IR and
emitted C must match, for the source program and for the lowered one.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend import generic_data
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.generic_data import GenericData
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

ROOT = Path(__file__).resolve().parents[1]

GOOD = """type Pair(comptime T: Type) { left: T, right: T }
type Box(comptime T: Type) { value: T }
enum Maybe(comptime T: Type) { Nothing, Just(T) }
type Reading { celsius: i32, steady: bool }
type Shelf { boxes: [2]Box(i32), spare: Maybe(Pair(u8)) }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    return Pair(T) { left: pair.right, right: pair.left }
}

fn boxed(comptime T: Type, value: T) -> Box(T) { return Box(T) { value: value } }

fn chosen(comptime T: Type, item: Maybe(T), fallback: T) -> T {
    match item {
        Maybe.Just(v) { return v }
        Maybe.Nothing { return fallback }
    }
}

fn count_if(items: []i32, keep: ref fn(i32) -> bool) -> i32 {
    mut count = 0
    for x in items {
        if keep(x) { count += 1 }
    }
    return count
}

fn main() -> i32 {
    let pair: Pair(i32) = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })
    let cold: Box(Reading) = boxed(Reading, Reading { celsius: 2, steady: true })
    let shelf = Shelf { boxes: [2]Box(i32) { boxed(i32, 5), boxed(i32, 6) }, spare: Maybe(Pair(u8)).Nothing }
    let some: Maybe(i32) = Maybe(i32).Just(shelf.boxes[0].value)
    let values = [4]i32 { 1, 5, 2, 8 }
    let limit = 3
    let over = count_if(view(values), fn [copy limit](x: i32) -> bool { return x > limit })
    return pair.left + (wide.right as i32) + cold.value.celsius + chosen(some, 0) + over
}
"""
_MAIN = "fn main() -> i32 {"
# Box in Box 60 times stores 60 levels, which fits; five arrays around it do not.
_DEEP = "Box(" * 60 + "i32" + ")" * 60
_ARRAYS = "[1][1][1][1][1]"
_FULL = "Box(" * 64 + "i32" + ")" * 64
# One first fault per file, each E183 from a different place of the check.
BAD = {
    # a type slot of a parameter in the source program
    "parameter": GOOD.replace(_MAIN, f"fn held(deep: ref {_ARRAYS}{_DEEP}) -> i32 {{ return 0 }}\n\n{_MAIN}"),
    # two unfit slots: the one the walk of the whole program meets first is reported
    "two": GOOD.replace(_MAIN, f"fn first(deep: ref {_ARRAYS}{_DEEP}) -> i32 {{ return 1 }}\n\n"
                               f"fn second(deep: ref {_ARRAYS}{_DEEP}, other: ref [1]{_ARRAYS}{_DEEP}) -> i32 {{ return 2 }}\n\n{_MAIN}"),
    # the layout of an instance itself
    "instance": GOOD.replace(_MAIN, f"fn held(deep: ref {'Box(' * 70}i32{')' * 70}) -> i32 {{ return 0 }}\n\n{_MAIN}"),
    # a field of an ordinary record, refused with its declaration
    "field": GOOD.replace("type Reading {", f"type Tower {{ floors: {_ARRAYS}{_DEEP} }}\ntype Reading {{"),
    # a slot that is unfit only once a generic function is specialized: the lowered program
    "specialized": GOOD.replace(_MAIN, "fn stack(comptime T: Type, item: T) -> i32 {\n    let one: [1]T = [1]T { item }\n    return 3\n}\n\n"
                                       f"fn tall(deep: {_FULL}) -> i32 {{ return stack({_FULL}, deep) }}\n\n{_MAIN}"),
}


def _walked_slots(nodes):
    """The (type, node) slots that the check as it was reads under nodes, in its order."""
    found, pending = [], list(nodes)
    while pending:
        node = pending.pop()
        pending.extend(node.children)
        for key in ("type", "return", "key_policy_type"):
            if node.attrs.get(key) is not None: found.append((node.attrs[key], node))
        for key in ("params", "body", "else", "arms"):
            pending.extend(node.attrs.get(key, ()))
        if "fields" in node.attrs: pending.extend(node.attrs["fields"].values())
    return found


def _whole_walk(self, program, rewritten=None):
    """GenericData.check_storage_depth as it was: every node of the program is walked."""
    declarations = {node.value: node for node in program.children if node.kind in ("type", "enum", "context")}
    depths = {}

    def depth(ty):
        wrappers = 0
        while ty.elem is not None:
            wrappers += 1
            ty = ty.elem
        levels, generic = depths.get(ty.name, (0, False))
        return levels + wrappers, generic

    def edges(node):
        for field in node.children:
            ty = field.attrs["type"]
            while ty.elem is not None: ty = ty.elem
            if ty.name in declarations: yield declarations[ty.name]

    def require_fit(levels, generic, site):
        if generic and levels > 64:
            self.fail("E183", "Generic data storage exceeds 64 nested levels", site)

    for node in self.declaration_order(declarations, edges):
        levels, generic = 1, node.value in self.concrete
        for field in node.children:
            child_depth, child_generic = depth(field.attrs["type"])
            levels = max(levels, child_depth + 1)
            generic |= child_generic
        require_fit(levels, generic, self.sites.get(node.value, node))
        depths[node.value] = levels, generic
    for ty, node in _walked_slots(program.children):
        require_fit(*depth(ty), node)


def _load(path):
    try:
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    except Fault as fault:
        checker, diagnostics = None, [fault.diagnostic]
    return checker, diagnostics


def _compile(folder, source):
    """What one compile of a one-file program at one fixed path shows to the rest of the compiler."""
    path = Path(folder) / "main.crk"
    path.write_text(source)
    checker, diagnostics = _load(path)
    if not diagnostics:
        records = [(name, node.attrs.get("display_name")) for name, node in checker.records.items()]
        try:
            ir = lower(checker, stable_bindings=True)
        except Fault as fault:
            diagnostics = [fault.diagnostic]
    rendered = [(d.code, d.message, d.hint, d.token.line, d.token.col, d.token.start, d.token.end,
                 tuple((message, token.line, token.col) for message, token in d.notes))
                for d in diagnostics]
    if diagnostics: return rendered, None, None, None
    emitted, _ = CBackend(ir, profile="hosted").generate()
    return rendered, records, canonical_ir_sha256(ir), emitted


class _Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def both(self, source):
        fast = _compile(self.folder, source)
        with mock.patch.object(GenericData, "check_storage_depth", _whole_walk):
            slow = _compile(self.folder, source)
        self.assertEqual(fast, slow)
        return fast


class SameCompilation(_Folder):
    def test_a_valid_program_compiles_to_the_same_records_ir_and_c(self):
        diagnostics, records, ir, emitted = self.both(GOOD)
        self.assertEqual(diagnostics, [])
        shown = [display for _, display in records if display]
        for name in ("Pair(i32)", "Pair(i64)", "Box(Reading)", "Box(i32)", "Maybe(i32)", "Maybe(Pair(u8))"):
            self.assertEqual(shown.count(name), 1, name)
        self.assertIsNotNone(ir)
        self.assertIn("main", emitted)

    def test_each_refusal_keeps_its_code_text_and_span(self):
        lines = {}
        for name, source in BAD.items():
            with self.subTest(name):
                diagnostics, _, _, emitted = self.both(source)
                self.assertIsNone(emitted)
                self.assertEqual([d[0] for d in diagnostics], ["E183"], diagnostics)
                lines[name] = diagnostics[0][3]
        written = {name: source.splitlines() for name, source in BAD.items()}
        self.assertIn("fn held(", written["parameter"][lines["parameter"] - 1])
        self.assertIn("fn second(", written["two"][lines["two"] - 1])
        self.assertIn("type Tower", written["field"][lines["field"] - 1])
        self.assertIn("let one: [1]T", written["specialized"][lines["specialized"] - 1])

    def test_a_program_without_instances_is_accepted(self):
        source = "type Box(comptime T: Type) { value: T }\n\nfn main() -> i32 {\n    let n: i32 = 4\n    return n\n}\n"
        diagnostics, _, _, emitted = self.both(source)
        self.assertEqual(diagnostics, [])
        self.assertIn("main", emitted)


class RewrittenSlots(_Folder):
    def slots_of(self, path):
        """What run handed to the check, beside what a walk of the same declarations reads."""
        seen = []
        check = GenericData.check_storage_depth

        def spy(data, program, rewritten=None):
            if rewritten is not None:
                count, slots = rewritten
                seen.append((data, list(slots), _walked_slots(program.children[:count]), program.children[count:]))
            return check(data, program, rewritten)

        with mock.patch.object(GenericData, "check_storage_depth", spy):
            checker, diagnostics = _load(path)
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(seen), 1)
        return seen[0]

    def assert_same_slots(self, path):
        data, kept, walked, instances = self.slots_of(path)
        key = lambda slot: (id(slot[1]), id(slot[0]))
        self.assertEqual(sorted(map(key, kept)), sorted(map(key, walked)))
        self.assertGreater(len(kept), 0)
        self.assertEqual([id(node) for node in instances], [id(node) for node in data.concrete.values()])
        return data, kept

    def test_rewrite_keeps_every_slot_the_walk_reads(self):
        path = Path(self.folder) / "main.crk"
        path.write_text(GOOD)
        data, kept = self.assert_same_slots(path)
        self.assertTrue(any(ty.name in data.concrete for ty, _ in kept))
        self.assertTrue(any(node.kind == "closure" or node.attrs.get("return") is not None for _, node in kept))

    def test_an_application_keeps_every_slot_the_walk_reads(self):
        self.assert_same_slots(ROOT / "applications" / "config_check" / "main.crk")

    def test_slots_are_kept_only_while_run_rewrites(self):
        path = Path(self.folder) / "main.crk"
        path.write_text(GOOD)
        checker, diagnostics = _load(path)
        self.assertEqual(diagnostics, [])
        data = checker.data
        self.assertIsNone(data.storage_slots)
        function = next(node for node in checker.program.children if node.kind == "fn" and node.value.endswith("main"))
        data.rewrite(function)
        self.assertIsNone(data.storage_slots)
        self.assertIsNone(data.fork().storage_slots)

    def test_a_fault_while_rewriting_leaves_no_slots(self):
        path = Path(self.folder) / "main.crk"
        path.write_text(GOOD.replace(_MAIN, f"fn held(pair: Pair(i32, i64)) -> i32 {{ return 0 }}\n\n{_MAIN}"))
        made = []
        created = GenericData.__init__

        def keep(data, program):
            made.append(data)
            created(data, program)

        with mock.patch.object(GenericData, "__init__", keep):
            _, diagnostics = _load(path)
        self.assertEqual([d.code for d in diagnostics], ["E130"])
        self.assertEqual([data.storage_slots for data in made], [None] * len(made))
        self.assertGreater(len(made), 0)

    def test_the_whole_walk_is_not_repeated_when_every_slot_fits(self):
        """The deterministic work: storage-attribute tests, one per walked node with attributes."""
        path = Path(self.folder) / "main.crk"
        path.write_text(GOOD)

        def walked(check):
            class Counting(frozenset):
                tests = 0

                def isdisjoint(self, other):
                    Counting.tests += 1
                    return frozenset.isdisjoint(self, other)

            with mock.patch.object(generic_data, "_STORAGE_ATTRIBUTES", Counting(generic_data._STORAGE_ATTRIBUTES)), \
                    mock.patch.object(GenericData, "check_storage_depth", check):
                checker, diagnostics = _load(path)
            self.assertEqual(diagnostics, [])
            return Counting.tests, sum(1 + len(node.children) for node in checker.data.concrete.values())

        check = GenericData.check_storage_depth
        fast, instances = walked(check)
        whole, _ = walked(lambda data, program, rewritten=None: check(data, program))
        # Only the instances and their fields are walked: every other slot came from rewrite.
        self.assertEqual(fast, instances)
        self.assertGreater(whole, 2 * fast)


if __name__ == "__main__":
    unittest.main()
