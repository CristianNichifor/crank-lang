"""The walks that skip what holds no syntax meet the nodes of the plain walks, in their order."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend import closures
from crank_lang.frontend.closures import _nodes
from crank_lang.frontend.error_handlers import _values_found, nodes_of
from crank_lang.frontend.frontend import Node, Token, Ty, expression_children
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir import allocator_lowering
from crank_lang.ir.allocator_lowering import BORROWED, MAKING, _makes_authority, system_heap_only
from crank_lang.ir.ir import lower
from crank_lang.semantics.arena_provenance import ArenaProvenance
from crank_lang.semantics.self_recursion import _callees

ROOT = Path(__file__).resolve().parents[1]
PATHS = [ROOT / "benchmarks/edit-reuse/workload/main.crk", ROOT / "applications/graph_analyzer/main.crk",
         *sorted((ROOT / "tests/pass").glob("*.crk"))[::25]]


def plain_nodes_of(root):
    stack = [root]
    while stack:
        value = stack.pop()
        if isinstance(value, Node):
            yield value
            stack.extend(value.children)
            stack.extend(attr for attr in value.attrs.values() if isinstance(attr, (Node, list, tuple, dict)))
        elif isinstance(value, (list, tuple)): stack.extend(value)
        elif isinstance(value, dict): stack.extend(value.values())


def plain_nodes(roots):
    stack = list(roots)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node): continue
        yield node
        stack.extend(node.children)
        stack.extend(node.attrs.get("fields", {}).values())
        for value in node.attrs.values():
            if isinstance(value, Node): stack.append(value)
            elif isinstance(value, list): stack.extend([v for v in value if isinstance(v, Node)])


def plain_callees(function, known):
    found, stack = set(), list(function.children)
    while stack:
        node = stack.pop()
        if node.kind == "call" and node.attrs.get("callee") in known: found.add(node.attrs["callee"])
        stack.extend(node.children)
        for key in ("body", "else", "arms"): stack.extend(node.attrs.get(key, ()))
        stack.extend(node.attrs.get("fields", {}).values())
    return found


def plain_summarized(function, summaries):
    found, stack = set(), [function]
    while stack:
        node = stack.pop()
        if node.kind == "call" and "indirect" not in node.attrs and node.children[0].value in summaries:
            found.add(node.children[0].value)
        stack.extend(expression_children(node))
        for key in ("body", "else"): stack.extend(node.attrs.get(key, ()))
    return found


def plain_must_check(function, templates):
    return any(node.kind == "closure" or node.kind == "call" and node.children[0].kind == "name" and node.children[0].value in templates
               for node in plain_nodes(function.children))


def same(left, right): return [id(node) for node in left] == [id(node) for node in right]


class TreeWalkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parsed = [ModuleLoader().discover(path) for path in PATHS]
        cls.lowered = [lower(ModuleLoader().load(path)[1]) for path in PATHS]

    def test_the_nodes_and_their_order_stay(self):
        met = 0
        for program in [*self.parsed, *(Node("program", None, None, list(ir.functions.values()), {}) for ir in self.lowered)]:
            nodes = list(plain_nodes_of(program))
            met += len(nodes)
            self.assertTrue(same(nodes_of(program), nodes))
            self.assertTrue(same(_nodes(program.children), plain_nodes(program.children)))
        self.assertGreater(met, 10000)

    def test_a_node_in_any_container_is_met(self):
        token = Token("id", "x", 0, 1, 1, 1)
        def leaf(name): return Node("name", token, name, [], {"resolved": Ty("i32"), "at": token})
        class Kept(Node): pass
        class Many(list): pass
        attrs = {"one": leaf("a"), "list": [leaf("b"), 3], "tuple": (leaf("c"),), "deep": {"k": [(leaf("d"),)]}, "fields": {"f": leaf("e")},
                 "sub": Kept("name", token, "g", [], {}), "many": Many([leaf("h")]), "text": "t", "none": None, "empty": []}
        root = Node("odd", token, None, [leaf("z")], attrs)
        self.assertEqual({node.value for node in nodes_of(root)}, {None, *"abcdeghz"})
        self.assertTrue(same(nodes_of(root), plain_nodes_of(root)))
        self.assertEqual({node.value for node in _nodes([root])}, {None, *"abeghz"})
        self.assertTrue(same(_nodes([root]), plain_nodes([root])))

    def test_the_callees_are_those_of_a_plain_walk(self):
        edges = 0
        for ir in self.lowered:
            for function in ir.functions.values():
                found = _callees(function, ir.functions)
                self.assertEqual(found, plain_callees(function, ir.functions), function.value)
                edges += len(found)
                walk = SimpleNamespace(summaries=ir.functions)
                self.assertEqual(ArenaProvenance.callees(walk, function), plain_summarized(function, ir.functions), function.value)
        self.assertGreater(edges, 100)

    def test_a_wanted_value_is_found_wherever_a_node_holds_it(self):
        token = Token("id", "x", 0, 1, 1, 1)
        def leaf(name): return Node("name", token, name, [], {})
        root = Node("odd", token, None, [leaf("a")], {"none": [], "deep": {"k": [(leaf("b"),)]}, "one": leaf("c"), "count": 3,
                                                      "other": Node("literal", token, "d", [], {}), "ty": Ty("i32")})
        self.assertEqual(_values_found([root], {"name"}, [*"abcde"]), {*"abc"})
        self.assertEqual(_values_found([root], {"name", "literal"}, [*"de"]), {"d"})
        asked = 0
        for program in self.parsed:
            values = {node.value for node in plain_nodes_of(program.children) if node.kind in {"name", "member"}}
            wanted = {*sorted(filter(None, values))[::7], "no such name"}
            self.assertEqual(_values_found(program.children, {"name", "member"}, wanted), wanted & values)
            asked += len(wanted)
        self.assertGreater(asked, 100)

    def test_a_body_with_a_closure_or_a_template_call_is_checked(self):
        answers = []
        for program in self.parsed:
            functions = [node for node in program.children if node.kind == "fn"]
            for templates in ({fn.value for fn in functions[::9]}, {"no such name"}):
                checker = SimpleNamespace(closure_templates=templates, _source_body_reuse=object())
                for fn in functions:
                    answers.append(plain_must_check(fn, templates))
                    self.assertEqual(closures.must_check(checker, fn), answers[-1], fn.value)
        self.assertGreater(answers.count(True), 20)
        self.assertGreater(answers.count(False), 100)
        token = Token("id", "x", 0, 1, 1, 1)
        closure, checker = Node("closure", token), SimpleNamespace(closure_templates={"t"}, _source_body_reuse=object())
        for attrs in ({"fields": {"f": closure}}, {"else": [closure]}, {"other": closure}):
            self.assertTrue(closures.must_check(checker, Node("fn", token, "f", [Node("odd", token, None, [], attrs)], {})))

    def heap(self):
        """(program, holders) of each program that makes or borrows the system heap."""
        for ir in self.lowered:
            holders = {name for name, fn in ir.functions.items()
                       if any(p.attrs["type"].name in BORROWED for p in fn.attrs["params"])
                       or any(node.kind == "call" and node.children[0].value in MAKING for node in nodes_of(fn))}
            if holders: yield ir, holders

    def test_every_statement_that_makes_an_authority_goes(self):
        def makers(ir): return sum(_makes_authority(node) for fn in ir.functions.values() for node in plain_nodes_of(fn))
        gone = 0
        for ir, holders in self.heap():
            before, text = makers(ir), ir.dump()
            direct = system_heap_only(ir, holders)
            with patch.object(allocator_lowering, "_WITHOUT_STATEMENTS", frozenset()):
                self.assertEqual(direct.dump(), system_heap_only(ir, holders).dump())
            self.assertEqual(makers(direct), 0)
            self.assertEqual(ir.dump(), text)  # the copy is written, not the program
            gone += before
        self.assertGreater(gone, 0)

    def test_a_skipped_statement_list_is_noticed(self):
        # The control: a function has its statements as children.
        ir, holders = next(self.heap())
        with patch.object(allocator_lowering, "_WITHOUT_STATEMENTS", allocator_lowering._WITHOUT_STATEMENTS | {"fn"}):
            self.assertNotEqual(system_heap_only(ir, holders).dump(), self.reference(ir, holders))

    def reference(self, ir, holders):
        with patch.object(allocator_lowering, "_WITHOUT_STATEMENTS", frozenset()): return system_heap_only(ir, holders).dump()


if __name__ == "__main__":
    unittest.main()
