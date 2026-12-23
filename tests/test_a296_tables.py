"""static_tables(): every place a node can sit is still visited, in the same order, with less work."""
import cProfile
import pstats
import random
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty, static_tables
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

TOKEN = Token("identifier", "test", 0, 4, 1, 1)

SOURCE = """type Point { v: i32, on: bool }
type Pair(comptime T: Type) { left: T, right: T }

const PRIMES: [4]i32 = [4]i32 { 2, 3, 5, 7 }
const FLAGS: [2]bool = [2]bool { true, false }
const ORIGIN: Point = Point { v: 7, on: true }
const POINTS: [2]Point = [2]Point { ORIGIN, Point { v: 9, on: false } }
const GRID: [2][2]u8 = [2][2]u8 { [2]u8 { 1, 2 }, [2]u8 { 3, 4 } }
const UNUSED: [2]i32 = [2]i32 { 8, 9 }

fn pick(comptime T: Type, pair: Pair(T), first: bool) -> T {
    if first { return pair.left }
    return pair.right
}

fn apply(x: i32, with: ref fn(i32) -> i32) -> i32 { return with(x) }

fn in_closure(scale: i32) -> i32 {
    return apply(2, fn [copy scale](x) { return x * scale + PRIMES[1] })
}

fn nested(index: usize) -> i32 {
    mut total = 0
    for row in GRID {
        for cell in row {
            if FLAGS[0] { total += cell as i32 } else { total -= 1 }
        }
    }
    match index {
        0 { total += POINTS[1].v }
        _ { total += pick(i32, Pair(i32) { left: PRIMES[3], right: ORIGIN.v }, false) }
    }
    return total
}

fn main() -> i32 { return nested(1) + in_closure(3) }

test "tables" {
    assert_equal(nested(0), 19)
    assert_equal(in_closure(3), 9)
}
"""


def reference(nodes):
    """The walk static_tables() must agree with: every list, tuple, dict and node, nothing skipped."""
    found, stack = {}, list(nodes)
    while stack:
        value = stack.pop()
        if isinstance(value, Node):
            if value.kind == "static_table":
                found.setdefault(value.attrs["static_table"].symbol, value.attrs["static_table"])
            stack.extend(reversed(value.children))
            stack.extend(attr for attr in value.attrs.values() if isinstance(attr, (Node, list, tuple, dict)))
        elif isinstance(value, (list, tuple)):
            stack.extend(reversed(value))
        elif isinstance(value, dict):
            stack.extend(value.values())
    return list(found.values())


def use(symbol, **attrs):
    table = SimpleNamespace(symbol=symbol, mark=object())
    return Node("static_table", TOKEN, attrs={"static_table": table, **attrs})


def symbols(nodes):
    return [table.symbol for table in static_tables(nodes)]


class Many(list): pass
class Fields(dict): pass
class Wrapped(Node): pass


class StaticTableWalkTests(unittest.TestCase):
    def assert_same_walk(self, roots):
        want, got = reference(roots), static_tables(roots)
        self.assertEqual([t.symbol for t in got], [t.symbol for t in want])
        for found, expected in zip(got, want): self.assertIs(found, expected)  # the first reference wins

    def test_every_container_shape_that_can_hold_a_node_is_walked(self):
        shapes = {
            "node attribute": lambda n: Node("x", TOKEN, attrs={"value": n}),
            "child": lambda n: Node("x", TOKEN, children=[n]),
            "list": lambda n: Node("x", TOKEN, attrs={"body": [n]}),
            "tuple": lambda n: Node("x", TOKEN, attrs={"arm": (n,)}),
            "dict": lambda n: Node("x", TOKEN, attrs={"fields": {"a": n}}),
            "list after scalars": lambda n: Node("x", TOKEN, attrs={"live": [1, 2, "a", None, True, 1.5, Ty("i32"), n]}),
            "list in list": lambda n: Node("x", TOKEN, attrs={"rows": [[1], [[n]]]}),
            "list in dict": lambda n: Node("x", TOKEN, attrs={"effects": {"a": [1], "b": [2, n]}}),
            "dict in list": lambda n: Node("x", TOKEN, attrs={"arms": [{"a": 1}, {"b": n}]}),
            "tuple in dict": lambda n: Node("x", TOKEN, attrs={"pattern": {"a": (1, (n,))}}),
            "dict in dict": lambda n: Node("x", TOKEN, attrs={"generic": {"T": Ty("i32"), "of": {"U": n}}}),
            "list subclass": lambda n: Node("x", TOKEN, attrs={"body": Many([1, n])}),
            "dict subclass": lambda n: Node("x", TOKEN, attrs={"fields": Fields(a=1, b=n)}),
            "ordered dict": lambda n: Node("x", TOKEN, attrs={"fields": OrderedDict(a=[1], b=[n])}),
            "node subclass": lambda n: Wrapped("x", TOKEN, attrs={"body": [n]}),
            "under a node subclass in a dict": lambda n: Node("x", TOKEN, attrs={"fields": {"a": Wrapped("y", TOKEN, children=[n])}}),
            "root list": lambda n: [[n]],
            "root dict": lambda n: {"a": [0], "b": n},
            "attribute of a table reference": lambda n: use("outer", index=[n]),
            "child of a table reference": lambda n: Node("static_table", TOKEN, children=[n], attrs={"static_table": SimpleNamespace(symbol="outer")}),
        }
        for name, shape in shapes.items():
            with self.subTest(name):
                roots = [shape(use("found"))]
                self.assertIn("found", symbols(roots))
                self.assert_same_walk(roots)

    def test_values_without_nodes_add_nothing(self):
        table = StaticTable("T", Ty("array", Ty("i32"), 1), [1])
        root = Node("x", TOKEN, attrs={
            "type": Ty("i32"), "live_before": [1, 2, 3], "deferred_live": [], "name": "x", "count": 3, "flag": False,
            "none": None, "ratio": 1.5, "owner_effects": {"a": [], "b": [1, 2], "c": True, "d": "x", "e": Ty("u8")},
            "rest_arm": (1, "x"), "constant": table, "names": frozenset({"a"}), "plan": SimpleNamespace(node=use("hidden"))})
        self.assertEqual(static_tables([root]), [])
        self.assertEqual(static_tables([]), [])
        self.assertEqual(static_tables([None, 1, "x", Ty("i32"), table, [], {}, ()]), [])

    def test_order_is_attributes_last_to_first_then_children_and_the_first_reference_is_kept(self):
        first, second = use("a"), use("a")
        root = Node("x", TOKEN, children=[second, use("child")], attrs={
            "early": [use("e1"), 7, use("e2")], "live": [1, 2], "fields": {"p": use("d1"), "q": [3], "r": [use("d2")]},
            "late": (use("l1"), [first])})
        self.assertEqual(symbols([root]), ["l1", "a", "d2", "d1", "e1", "e2", "child"])
        self.assertIs(static_tables([root])[0], root.attrs["late"][0].attrs["static_table"])
        self.assertIs(static_tables([root])[1], first.attrs["static_table"])
        self.assert_same_walk([root])

    def test_generated_trees_agree_with_the_full_walk(self):
        rng = random.Random(296)
        scalars = (0, 1, "s", None, True, 2.5, Ty("i32"), Ty("slice", Ty("u8")), StaticTable("K", Ty("i32"), ()))

        def value(depth):
            roll = rng.random()
            if depth <= 0 or roll < 0.30: return rng.choice(scalars)
            if roll < 0.40: return use(rng.choice("abcdefgh"), **attrs(depth - 1))
            if roll < 0.60: return Node(rng.choice(("call", "name", "if")), TOKEN, children=[node(depth - 1) for _ in range(rng.randrange(3))], attrs=attrs(depth - 1))
            if roll < 0.75: return [value(depth - 1) for _ in range(rng.randrange(4))]
            if roll < 0.80: return [rng.randrange(9) for _ in range(rng.randrange(4))]
            if roll < 0.88: return tuple(value(depth - 1) for _ in range(rng.randrange(3)))
            if roll < 0.92: return Many(value(depth - 1) for _ in range(rng.randrange(3)))
            return (Fields if roll > 0.98 else dict)((str(i), value(depth - 1)) for i in range(rng.randrange(4)))

        def attrs(depth): return {f"k{i}": value(depth) for i in range(rng.randrange(4))}

        def node(depth):
            made = value(depth)
            return made if isinstance(made, Node) else Node("literal", TOKEN, attrs={"held": made})

        seen = 0
        for _ in range(300):
            roots = [node(5) for _ in range(rng.randrange(1, 4))]
            self.assert_same_walk(roots)
            seen += len(static_tables(roots))
        self.assertGreater(seen, 300)

    def test_work_does_not_grow_with_the_binding_numbers_of_a_liveness_list(self):
        # Deterministic work: calls made by the walk, counted by cProfile.
        def calls(live):
            body = [Node("literal", TOKEN, attrs={"type": Ty("i32"), "live_before": list(range(live)),
                                                   "live_after": list(range(live)), "deferred_live": [],
                                                   "owner_effects": {"a": list(range(live)), "b": []}})
                    for _ in range(50)]
            root = Node("function", TOKEN, attrs={"body": [*body, use("t")]})
            profile = cProfile.Profile()
            found = profile.runcall(static_tables, [root])
            self.assertEqual([t.symbol for t in found], ["t"])
            return pstats.Stats(profile).total_calls

        self.assertEqual(calls(4), calls(400))
        self.assertLess(calls(400), 50 * 12)


class CompiledProgramTests(unittest.TestCase):
    """Tables of a checked program: inside generic instances, closures, loops, match arms and tests."""
    def checked(self, target=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            _, checker, diagnostics, _ = ModuleLoader(target=target).load(path)
        self.assertEqual(diagnostics, [])
        return checker

    def test_each_target_and_profile_finds_the_tables_of_the_full_walk(self):
        for target in (None, "native", "wasm"):
            with self.subTest(target=target):
                ir = lower(self.checked(target))
                roots = [*ir.functions.values(), *ir.tests]
                want, got = reference(roots), static_tables(roots)
                self.assertEqual(len(got), len(want))
                for found, expected in zip(got, want): self.assertIs(found, expected)
                self.assertEqual(sorted(t.name for t in got), ["FLAGS", "GRID", "ORIGIN", "POINTS", "PRIMES"])
                self.assertTrue(any(t.key is not None for t in got) and any(t.key is None for t in got))

    def test_emitted_c_defines_each_used_table_once_in_walk_order(self):
        for target, profile in ((None, "hosted"), ("wasm", "hosted"), ("wasm", "freestanding")):
            with self.subTest(target=target, profile=profile):
                backend = CBackend(self.checked(target), profile=profile)
                source, _ = backend.generate()
                want = reference([*backend.ir.functions.values(), *backend.ir.tests])
                self.assertEqual(list(backend.static_table_definitions()), [backend.table_name(t) for t in want])
                text = source + "".join(str(part) for part in (backend.native_header, backend.native_modules))
                for table in want:
                    self.assertIn(f"{backend.table_name(table)} =", text)
                self.assertNotIn("UNUSED", text)


if __name__ == "__main__":
    unittest.main()
