"""One walk per emitted body answers what the C emitter's separate walks answered, in their order."""
import gc
import random
import unittest
import weakref
from pathlib import Path
from unittest import mock

from crank_lang.backends.c import backend as c_backend
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared import function_index
from crank_lang.backends.shared.function_index import FunctionIndex, index_for
from crank_lang.frontend.frontend import Node, Token, Ty, VOID
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import ProgramIR, lower
from crank_lang.ir.monotone_offsets import monotone_offsets
from crank_lang.semantics import place_addresses
from crank_lang.semantics.liveness import expression_children

ROOT = Path(__file__).resolve().parents[1]
TOKEN = Token("name", "x", 0, 1, 1, 1, "index.crk")
PROGRAMS = ("tests/pass/allocator-authority.crk", "tests/pass/allocator-of.crk", "tests/pass/traits-derived-order.crk",
            "applications/mini_lang/main.crk", "applications/kv/main.crk")


def old_order(fn):
    """The nodes below fn as each separate walk met them."""
    pending = list(fn.children)
    while pending:
        node = pending.pop()
        yield node
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get("body", ()))
        pending.extend(node.attrs.get("else", ()))


def old_address_taken(fn, ir, persistent=False):
    """address_taken_bindings before the index, with the parent of every node."""
    taken, pending = set(), [(child, None) for child in fn.children]
    while pending:
        node, parent = pending.pop()
        if node.kind == "prefix" and node.value in {"mut", "move", "ref"}:
            target = node.children[0]
            lent = persistent and node.value == "mut" and parent is not None and parent.kind == "call"
            if target.kind == "name" and "binding" in target.attrs and not lent: taken.add(target.attrs["binding"])
        if node.kind == "cast" and "raw_source" in node.attrs:
            root = node.children[0]
            while root.kind in {"member", "index"}: root = root.children[0]
            if root.kind == "name" and "binding" in root.attrs: taken.add(root.attrs["binding"])
        if node.kind == "call":
            callee, args = ir.call_parts(node)
            function = ir.functions.get(callee)
            if function is not None:
                for parameter, argument in zip(function.attrs["params"], args):
                    if parameter.attrs.get("readonly") and argument.kind == "name" and "binding" in argument.attrs:
                        taken.add(argument.attrs["binding"])
        for part in (expression_children(node), node.attrs.get("body", ()), node.attrs.get("else", ())):
            pending.extend((child, node) for child in part)
    return taken


def old_stable_views(fn, taken):
    stable = {p.attrs["binding"]: p.attrs["type"] for p in fn.attrs["params"]
              if p.attrs["type"].name == "slice" and not p.attrs["mutable"]
              and not p.attrs.get("readonly") and p.attrs["binding"] not in taken}
    for node in old_order(fn):
        if (node.kind == "bind" and node.attrs.get("resolved", VOID).name == "slice" and not node.attrs["mutable"]
                and not node.attrs.get("borrow_alias") and "binding" in node.attrs
                and node.attrs["binding"] not in taken):
            stable[node.attrs["binding"]] = node.attrs["resolved"]
    return stable


class EveryNode:
    """An index that leaves nothing out, so each scan sees all it saw when it walked alone."""
    def __init__(self, fn):
        self.fn, self.uses, self.differences = fn, list(old_order(fn)), True
        self.binds = [node for node in self.uses if node.kind == "bind"]


def program(path):
    _, checker, diagnostics, _ = ModuleLoader().load(ROOT / path)
    assert not diagnostics, diagnostics
    return lower(checker)


def name(binding): return Node("name", TOKEN, f"v{binding}", attrs={"binding": binding, "resolved": Ty("usize")})
def lend(mode, binding): return Node("prefix", TOKEN, mode, [name(binding)])
def minus(a, b): return Node("binary", TOKEN, "-", [name(a), name(b)], {"resolved": Ty("usize")})
def function(*body, params=()): return Node("fn", TOKEN, "f", list(body), {"params": list(params)})


def view(binding, *, mutable=False):
    return Node("bind", TOKEN, f"v{binding}", [name(binding + 100)],
                {"binding": binding, "mutable": mutable, "resolved": Ty("slice", Ty("u8"))})


class IndexTest(unittest.TestCase):
    def check(self, fn, ir):
        index, nodes = FunctionIndex(fn), list(old_order(fn))
        same = lambda found, wanted: self.assertEqual([id(n) for n in found], [id(n) for n in wanted])  # noqa: E731
        same(index.binds, [n for n in nodes if n.kind == "bind"])
        same(index.uses, [n for n in nodes if n.kind == "call" or n.kind == "cast" and "raw_source" in n.attrs
                          or n.kind == "prefix" and n.value in {"mut", "move", "ref"}])
        taken = old_address_taken(fn, ir)
        for given in (index, None):
            self.assertEqual(place_addresses.address_taken_bindings(fn, ir, index=given), taken)
            found = place_addresses.stable_view_bindings(fn, taken, given)
            self.assertEqual(list(found.items()), list(old_stable_views(fn, taken).items()))
        self.assertEqual(place_addresses.address_taken_bindings(fn, ir, True), old_address_taken(fn, ir, True))
        if not index.differences: self.assertEqual(monotone_offsets(fn), frozenset())
        return index

    def test_real_programs(self):
        skipped = 0
        for path in PROGRAMS:
            ir = program(path)
            for fn in ir.functions.values():
                with self.subTest(path=path, function=fn.value):
                    skipped += not self.check(fn, ir).differences
        self.assertGreater(skipped, 100)

    def test_generated_bodies(self):
        rng = random.Random(299)
        readonly = Node("param", TOKEN, "p", attrs={"readonly": True})
        ir = ProgramIR(functions={"g": Node("fn", TOKEN, "g", attrs={"params": [readonly]})})

        def make(depth):
            leaf = lambda: rng.choice((lambda: name(rng.randrange(40)), lambda: view(rng.randrange(40)),  # noqa: E731
                                       lambda: minus(rng.randrange(40), rng.randrange(40)),
                                       lambda: lend(rng.choice(("mut", "move", "ref", "-")), rng.randrange(40))))()
            if depth == 0: return leaf()
            some = lambda: [make(depth - 1) for _ in range(rng.randrange(3))]  # noqa: E731
            kind = rng.choice(("call", "typed", "if", "record", "cast", "leaf"))
            if kind == "call": return Node("call", TOKEN, children=[Node("name", TOKEN, rng.choice("gh")), *some()])
            if kind == "typed":
                return Node("call", TOKEN, children=[Node("name", TOKEN, "buffer.reserve"), Node("name", TOKEN, "u8"), *some()])
            if kind == "if": return Node("if", TOKEN, None, some(), {"body": some(), "else": some()})
            if kind == "record": return Node("record", TOKEN, None, some(), {"fields": dict(enumerate(some()))})
            if kind == "cast":
                place = Node("index", TOKEN, None, [Node("member", TOKEN, "m", [name(rng.randrange(40))]), leaf()])
                return Node("cast", TOKEN, None, [place], {"raw_source": True} if rng.random() < .5 else {})
            return leaf()
        for _ in range(300): self.check(function(*(make(4) for _ in range(4))), ir)

    def test_differences_are_never_missed(self):
        call = lambda *parts: Node("call", TOKEN, children=list(parts))  # noqa: E731
        plain, hidden = Node("name", TOKEN, "g"), Node("index", TOKEN, None, [name(1), minus(1, 2)])
        for title, body in (("operand", call(plain, minus(1, 2))), ("callee", call(hidden)),
                            ("type operand", call(Node("name", TOKEN, "buffer.reserve"), hidden, name(3))),
                            ("else", Node("if", TOKEN, None, [name(1)], {"body": [], "else": [minus(1, 2)]})),
                            ("field", Node("record", TOKEN, attrs={"fields": {"x": minus(1, 2)}}))):
            with self.subTest(title): self.assertTrue(FunctionIndex(function(body)).differences)
        literal = Node("binary", TOKEN, "-", [name(1), Node("literal", TOKEN, 1)])
        self.assertFalse(FunctionIndex(function(call(plain, literal))).differences)


class BoundaryTest(unittest.TestCase):
    def test_an_index_of_another_body_is_not_used(self):
        first, second = function(lend("mut", 1), view(2)), function(lend("mut", 3), view(4))
        index = FunctionIndex(first)
        self.assertIs(index_for(first, index), index)
        self.assertIsNot(index_for(second, index), index)
        self.assertEqual(place_addresses.address_taken_bindings(second, ProgramIR(), index=index), {3})
        self.assertEqual(list(place_addresses.stable_view_bindings(second, set(), index)), [4])

    def test_a_changed_body_is_walked_again(self):
        fn = function(view(1))
        self.assertEqual(place_addresses.address_taken_bindings(fn, ProgramIR()), set())
        fn.children.append(lend("mut", 1))
        taken = place_addresses.address_taken_bindings(fn, ProgramIR())
        self.assertEqual((taken, place_addresses.stable_view_bindings(fn, taken)), ({1}, {}))

    def test_generate_sees_ir_changed_after_construction(self):
        ir = program("applications/mini_lang/main.crk")
        emitter = CBackend(ir)
        emitter.signature(next(iter(emitter.ir.functions.values())))  # linkage records may already exist
        seen, scan = {}, place_addresses.address_taken_bindings
        def record(fn, *args, **options):
            seen[fn.value] = scan(fn, *args, **options)
            return seen[fn.value]
        fn = next(f for f in emitter.ir.functions.values() if f.attrs["params"])
        binding = fn.attrs["params"][0].attrs["binding"]
        fn.children.insert(0, Node("expr", fn.token, None, [Node("prefix", fn.token, "ref", [name(binding)])]))
        with mock.patch.object(place_addresses, "address_taken_bindings", record), \
                mock.patch.object(emitter, "block", lambda body: None):
            emitter.generate()
        self.assertIn(binding, seen[fn.value])

    def test_one_index_per_body_and_none_kept(self):
        class Tracked(FunctionIndex): __slots__ = ("__weakref__",)
        made, alive = [], weakref.WeakSet()
        def build(fn):
            self.assertLessEqual(len(alive), 1)  # the last body's, until its name is bound again
            index = Tracked(fn)
            made.append(fn.value); alive.add(index)
            return index
        ir = program("applications/mini_lang/main.crk")
        emitter = CBackend(ir)
        with mock.patch.object(c_backend, "FunctionIndex", build), \
                mock.patch.object(function_index, "FunctionIndex", side_effect=AssertionError("walked twice")), \
                mock.patch("crank_lang.ir.bounds_facts.callee_result_bounds", return_value=()):
            emitter.generate()
        gc.collect()
        self.assertEqual(made, list(emitter.ir.functions))
        self.assertEqual(len(alive), 0)


class EmissionTest(unittest.TestCase):
    def test_c_is_the_same_as_with_separate_scans(self):
        regions = 0
        for path in PROGRAMS:
            for mapped in (False, True):
                with self.subTest(path=path, source_lines=mapped):
                    def emit():
                        emitter = CBackend(program(path))
                        if mapped:
                            emitter.report_traps()
                            emitter.debug_lines = True
                        return emitter.generate(), emitter.debug_functions, emitter.region_enabled
                    text, debug, region = emit()
                    with mock.patch.object(c_backend, "FunctionIndex", EveryNode):
                        self.assertEqual(emit(), (text, debug, region))
                    regions += region and "region_storage" in str(text)
        self.assertGreater(regions, 0)


if __name__ == "__main__":
    unittest.main()
