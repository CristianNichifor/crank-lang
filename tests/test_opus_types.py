"""Erasure of distinct types: one walk of the live program, the same result as a plain rewrite."""
import inspect
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend import distinct_types
from crank_lang.frontend.frontend import Node, Token, Ty, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parent.parent
TOKEN = Token("id", "x", 0, 1, 1, 1, "")

# Two chained names, a negative literal, nested operations, a type operand, generic data that is
# used and generic data that is not, and a body that names no distinct type at all.
SOURCE = """distinct type Key = u64
distinct type Outer = Key
distinct type Cold = i32
type Pair(comptime T: Type) { left: T, right: T }
type Unused(comptime T: Type) { value: T, id: Outer }
type Entry { id: Outer, cold: Cold }

fn next(id: Key) -> Key { return Key.wrap(Key.unwrap(id) + 1) }
fn deep(id: Outer) -> u64 { return Key.unwrap(next(Outer.unwrap(Outer.wrap(Key.wrap(Key.unwrap(Outer.unwrap(id))))))) }
fn plain(items: []i32) -> i32 {
    mut sum = 0
    for x in items { sum += x }
    return sum
}
fn keep(comptime T: Type, value: T) -> T { return value }
fn total(ids: []Key) -> u64 {
    mut sum: u64 = 0
    for id in ids { sum += Key.unwrap(id) }
    return sum
}

fn main() {
    let pair = Pair(Key) { left: Key.wrap(3), right: next(Key.wrap(4)) }
    let entry = Entry { id: Outer.wrap(pair.right), cold: Cold.wrap(-7) }
    let ids = [2]Key { pair.left, keep(pair.right) }
    let numbers = [2]i32 { 1, Cold.unwrap(entry.cold) }
    print(deep(entry.id), total(ids), plain(numbers))
}
"""


def checked(source):
    program, _, checker, diagnostics = compile_source(source)
    if diagnostics: raise AssertionError([(d.code, d.message) for d in diagnostics])
    return program, checker


def before_erasure(source):
    """A checked program as erase() receives it."""
    with patch.object(distinct_types, "erase", lambda checker: None):
        return checked(source)[1]


def plain_erasure(checker):
    """What erase() means, without its tables: each reachable slot rewritten by itself."""
    bases = {name: distinct_types.base_type(n) for name, n in checker.distinct.items()}
    done = {}

    def ty(value):
        if value.name in bases and value.elem is None and not value.args: return ty(bases[value.name])
        return Ty(value.name, value.elem and ty(value.elem), value.size, tuple(ty(a) for a in value.args))

    def visit(value):
        if type(value) is Ty: return ty(value)
        if type(value) is list: value[:] = [visit(v) for v in value]
        elif type(value) is tuple: return tuple(visit(v) for v in value)
        elif type(value) is dict:
            for k in value: value[k] = visit(value[k])
        elif type(value) is Node:
            if id(value) in done: return done[id(value)]
            if value.attrs.get("distinct_operation"):
                operand = value.children[1]
                literal = operand.children[0] if operand.kind == "prefix" and operand.value == "-" else operand
                if literal.kind == "literal" and "resolved" in literal.attrs:
                    literal.attrs["constant_type"] = ty(literal.attrs["resolved"])
                done[id(value)] = visit(operand)
                return done[id(value)]
            done[id(value)] = value
            if value.kind == "name" and value.value in bases:
                named = ty(Ty(value.value))
                if named == Ty(named.name): value.value = named.name
            visit(value.children)
            visit(value.attrs)
        return value

    checker.program.children = [n for n in checker.program.children if n.kind != "type" or n.value not in bases]
    visit(checker.program)
    for name in list(checker.records):
        if name in bases: del checker.records[name]
    for table in live_tables(checker): visit(table)
    checker.distinct = {}


def live_tables(checker):
    data = vars(checker.data)
    held = {name: value for name, value in data.items()
            if name not in {"program", "declarations"} and type(value) in (list, tuple, dict)}
    held["declarations"] = {name: n for name, n in data["declarations"].items() if n.kind != "fn"}
    return [*(held[name] for name in sorted(held)), checker.records, checker.functions, checker.contexts]


def graph(checker):
    """Everything later passes can reach. Nodes and containers are numbered, so sharing shows."""
    numbers, result, pending = {}, [], [checker.program, *live_tables(checker)]
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind in (Node, list, dict):
            if id(value) in numbers:
                result.append(numbers[id(value)])
                continue
            numbers[id(value)] = len(numbers)
        if kind is Node:
            result.append((value.kind, value.value))
            pending += [value.token, value.children, value.attrs]
        elif kind is dict:
            result.append(list(value))
            pending += value.values()
        elif kind in (list, tuple):
            result.append((kind.__name__, len(value)))
            pending += value
        else:
            result.append(value if kind in (Ty, Token, str, int, float, bool, type(None)) else kind.__name__)
    return result


def types_in(value, seen):
    pending = [value]
    while pending:
        value = pending.pop()
        if type(value) is Ty: yield value
        elif type(value) in (Node, list, dict, tuple):
            if id(value) in seen: continue
            seen.add(id(value))
            pending += ([value.children, value.attrs] if type(value) is Node
                        else value.values() if type(value) is dict else value)


def synthetic(types, declarations=None):
    """A checker with just what erase() reads: UserId = u64, Small = u8 and one node per type."""
    def distinct(name, base):
        field = Node("field", TOKEN, distinct_types.BASE_FIELD, attrs={"type": Ty(base)})
        return Node("type", TOKEN, name, [field], {"distinct": True})
    names = {"UserId": distinct("UserId", "u64"), "Small": distinct("Small", "u8")}
    nodes = [Node("use", TOKEN, i, attrs={"type": ty}) for i, ty in enumerate(types)]
    checker = SimpleNamespace(
        program=Node("program", TOKEN, children=[*names.values(), *nodes]),
        data=SimpleNamespace(declarations=declarations or {}),
        distinct=dict(names), records=dict(names), functions={}, contexts={})
    return checker, nodes


class ErasureEquivalenceTests(unittest.TestCase):
    def same_as_plain(self, make):
        fast, plain = make(), make()
        self.assertTrue(fast.distinct)
        self.assertEqual(graph(fast), graph(plain))
        distinct_types.erase(fast)
        plain_erasure(plain)
        self.assertEqual(graph(fast), graph(plain))
        self.assertEqual(fast.distinct, {})

    def test_source_with_every_form(self):
        self.same_as_plain(lambda: before_erasure(SOURCE))

    def test_module_fixtures(self):
        for name in ("distinct-types/main.crk", "distinct-generic.crk"):
            with self.subTest(name):
                def make():
                    with patch.object(distinct_types, "erase", lambda checker: None):
                        _, checker, diagnostics = compile_path(ROOT / "tests/pass" / name)[:3]
                    self.assertEqual(diagnostics, [])
                    return checker
                self.same_as_plain(make)

    def test_no_live_type_names_a_distinct_type(self):
        checker = before_erasure(SOURCE)
        names = set(checker.distinct)
        distinct_types.erase(checker)
        seen = set()
        for root in (checker.program, *live_tables(checker)):
            for ty in types_in(root, seen):
                pending = [ty]
                while pending:
                    part = pending.pop()
                    self.assertNotIn(part.name, names)
                    pending += [p for p in (part.elem, *part.args) if p is not None]


class TypeTableTests(unittest.TestCase):
    def test_equal_types_become_the_first_object_met(self):
        types = [Ty("slice", Ty("i32")), Ty("slice", Ty("i32")), Ty("slice", Ty("UserId")), Ty("slice", Ty("UserId"))]
        checker, nodes = synthetic(types)
        distinct_types.erase(checker)
        held = [n.attrs["type"] for n in nodes]
        self.assertIs(held[0], types[0])
        self.assertIs(held[1], types[0])
        self.assertEqual(held[2], Ty("slice", Ty("u64")))
        self.assertIs(held[2], held[3])

    def test_a_dead_type_never_answers_for_a_later_one(self):
        """The Ty built for a type operand is held by nothing else. After the first of its value
        it dies at once, and the next one, of another distinct type, takes its address."""
        checker, _ = synthetic([])
        names = ["UserId", "UserId", "Small", "Small"] * 50
        uses = [Node("name", TOKEN, name) for name in names]
        checker.program.children += uses
        distinct_types.erase(checker)
        self.assertEqual([n.value for n in uses], [{"UserId": "u64", "Small": "u8"}[name] for name in names])

    def test_nested_elements_sizes_and_arguments(self):
        count = 40
        checker, nodes = synthetic([Ty("array", Ty("UserId"), i) if i % 2 else Ty("fn", Ty("Small"), None, (Ty("array", Ty("UserId"), i),))
                                    for i in range(count)])
        distinct_types.erase(checker)
        for i, node in enumerate(nodes):
            inner = Ty("array", Ty("u64"), i)
            self.assertEqual(node.attrs["type"], inner if i % 2 else Ty("fn", Ty("u8"), None, (inner,)))

    def test_no_table_outlives_a_compile(self):
        def return_type(base):
            _, checker = checked(f"distinct type N = {base}\nfn f(n: N) -> N {{ return n }}\nfn main() {{}}")
            return str(checker.functions["f"].attrs["return"])
        self.assertEqual([return_type(b) for b in ("u64", "u8", "u64", "i32")], ["u64", "u8", "u64", "i32"])
        kept = [name for name, value in vars(distinct_types).items()
                if type(value) in (dict, list, set) and not name.startswith("__")]
        self.assertEqual(kept, [])
        self.assertFalse(any(hasattr(f, "cache_info") for f in vars(distinct_types).values() if inspect.isfunction(f)))

    def test_deep_types_and_nodes(self):
        ty, want = Ty("UserId"), Ty("u64")
        for _ in range(60): ty, want = Ty("slice", ty), Ty("slice", want)
        checker, nodes = synthetic([ty])
        inner = nodes[0]
        for _ in range(200): inner = Node("block", TOKEN, children=[inner])
        checker.program.children.append(inner)
        distinct_types.erase(checker)
        self.assertEqual(nodes[0].attrs["type"], want)


class SupersededFunctionTests(unittest.TestCase):
    def test_only_function_entries_are_left(self):
        def make(kind): return Node(kind, TOKEN, kind, [Node("field", TOKEN, "f", attrs={"type": Ty("UserId")})])
        entries = {kind: make(kind) for kind in ("fn", "type", "enum", "context")}
        checker, _ = synthetic([], entries)
        distinct_types.erase(checker)
        held = {kind: n.children[0].attrs["type"].name for kind, n in entries.items()}
        self.assertEqual(held, {"fn": "UserId", "type": "u64", "enum": "u64", "context": "u64"})

    def test_a_function_that_is_still_live_is_erased_through_the_program(self):
        """Without generic data the program keeps the source's own functions."""
        program, checker = checked("distinct type N = u8\nfn f(n: N) -> N { return n }\nfn main() {}")
        live = {n.value: n for n in program.children if n.kind == "fn"}
        self.assertIs(checker.data.declarations["f"], live["f"])
        self.assertEqual(live["f"].attrs["return"], Ty("u8"))

    def test_lowering_never_reads_a_superseded_function(self):
        def artifacts(poison):
            _, checker = checked(SOURCE)
            live = {id(n) for n in checker.program.children}
            old = [n for n in checker.data.declarations.values() if n.kind == "fn" and id(n) not in live]
            self.assertGreater(len(old), 4)
            if poison:
                for n in old:
                    n.children = None
                    for key in ("params", "return", "body"): n.attrs.pop(key, None)
            ir = lower(checker)
            return (ir.dump(), CBackend(ir, profile="hosted").generate(),
                    repr(DirectWasmBackend(ir, profile="hosted").generate()))
        self.assertEqual(artifacts(False), artifacts(True))


if __name__ == "__main__":
    unittest.main()
