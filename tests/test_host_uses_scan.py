"""The scan of semantics/host_uses.py finds what the plain walk finds, with less work.

`reference_scan` is the walk as it was written before a297: every node asks
expression_children for its operands and copies them. The scan must name the same
uses and edges, at the same nodes and in the same order, on lowered programs and on
nodes built by hand for each place a node can sit in.
"""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, TYPE_OPERAND_POSITIONS, Token, expression_children
from crank_lang.semantics import host_uses
from crank_lang.semantics.host_uses import UNKNOWN, UNOWNED, HostUses, Libraries
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ('ptr-of-elements.crk', 'borrowed-access-exits.crk', 'closure-generic-captures.crk',
            'catch-owned-values.crk', 'byte-builder.crk')
PROGRAM = '''error Error { include task.Error }
import "base:cleanup"
type Noisy {id:i32}
impl cleanup.Cleanup for Noisy {fn cleanup(self:mut Self) {print(self.id)}}
type Box(comptime T:Type) {value:T}
fn leaf()->i32 {let b=Box(Noisy) {value:Noisy {id:1}} return b.value.id}
fn spawns()->Error!void {
    try task_scope tasks=task.scope(task.sequential(),task.Policy.join_all) {
        let a=try spawn tasks, leaf()
    }
}
trait Show {fn show(self:Self)->i32}
impl Show for i32 {fn show(self:i32)->i32 {print(self) return self}}
fn shown(comptime T:Type,value:T)->i32 where T:Show {return Show.show(value)}
fn chooses()->i32 {return shown(i32,4)}
fn loud(x:i32)->i32 {print(x) return x}
fn apply(f:fn(i32)->i32,x:i32)->i32 {return f(x)}
fn names()->i32 {return apply(loud,2)}
fn each(count:i32,step:ref fn(i32)->i32)->i32 {
    mut sum=0
    for i in 0..count { if i > 1 { sum += step(i) } else { sum += 1 } }
    return sum
}
fn writes()->i32 {return each(3,fn [](x:i32)->i32 {print(x) return x})}
'''


def reference_scan(graph, function):
    """HostUses._scan before a297, for a function whose body is in the program."""
    ir, uses, edges = graph.ir, {}, []
    pending = list(reversed(function.children))
    while pending:
        node = pending.pop()
        if not isinstance(node, Node): continue
        target = None
        if node.kind not in host_uses._KNOWN_NODES or (node.kind == "simd" and node.value not in host_uses._LOCAL_SIMD):
            uses.setdefault(UNKNOWN, (node.kind, node))
        if node.kind == "unsafe": uses.setdefault("unsafe", ("unsafe", node))
        elif node.kind == "function_ref": target = node.value
        elif node.kind == "c_function": target = node.attrs["callee"]
        elif node.kind == "call" and not node.attrs.get("indirect"): target = ir.call_parts(node)[0]
        if target == "__task_parallel": uses.setdefault("threads", ("task.parallel", node))
        if target in ir.functions:
            attrs = node.attrs
            edges.append((target, node, attrs.get("supplied"), bool(attrs.get("forwards_closures")), bool(attrs.get("forwards_types"))))
            if "names_function" in attrs:
                if attrs["names_function"] in ir.functions: edges.append((attrs["names_function"], node, None, False, False))
                else: uses.setdefault(UNKNOWN, (attrs["names_function"], node))
        elif target in ir.foreign_functions: uses.setdefault("extern", (target, node))
        elif target in host_uses.HOST_FUNCTIONS: uses.setdefault(host_uses.HOST_FUNCTIONS[target], (target, node))
        elif target is not None and target not in host_uses._KNOWN_INTRINSICS: uses.setdefault(UNKNOWN, (target, node))
        nested = [*expression_children(node)]
        for key in ("body", "else", "arms"): nested.extend(node.attrs.get(key, ()))
        pending.extend(reversed(nested))
    supplied = graph.drops.supplied_to(function)
    edges += [(name, node, "type" if name in supplied else None, False, False)
              for name, node in graph.drops.of_function(function).items()]
    return uses, edges


def shape(found):
    """Uses and edges with the identity of each node, in the order they were found."""
    uses, edges = found
    return ([(use, host, id(node)) for use, (host, node) in uses.items()],
            [(edge.target, id(edge.node), edge.supplied, edge.forwards_closures, edge.forwards_types) if not isinstance(edge, tuple)
             else (edge[0], id(edge[1]), *edge[2:]) for edge in edges])


TOKEN = Token("id", "x", 0, 1, 1, 1)


def node(kind, value=None, children=(), **attrs):
    return Node(kind, TOKEN, value, list(children), attrs)


def call(callee, *arguments, **attrs):
    return node("call", None, [node("name", callee), *arguments], **attrs)


def program(body, functions=(), foreign=()):
    """A lowered program of one function f, with only the parts a scan reads."""
    known = {name: node("fn", name) for name in functions}
    known["f"] = node("fn", "f", body)
    return SimpleNamespace(functions=known, foreign_functions=dict.fromkeys(foreign), imported={}, records={},
                           call_parts=lambda n: ((f"fn value {n.children[0].value}" if "indirect" in n.attrs else n.children[0].value), n.children[1:]))


class RealProgramTests(unittest.TestCase):
    def same(self, ir):
        graph, counted = HostUses(ir), 0
        for name, function in ir.functions.items():
            if name in ir.imported: continue
            self.assertEqual(shape(graph.direct(name)), shape(reference_scan(graph, function)), name)
            counted += 1
        self.assertGreater(counted, 0)
        return graph

    def test_lowered_programs_scan_as_the_plain_walk(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.crk'
            path.write_text(PROGRAM)
            graph = self.same(checked(path))
        found = {name: set(graph.direct(name)[0]) for name in ('leaf', 'loud', 'apply', 'names')}
        self.assertEqual(found, {'leaf': set(), 'loud': {'output'}, 'apply': set(), 'names': set()})
        self.assertIn('cleanup__Cleanup__Noisy__cleanup', [edge.target for edge in graph.direct('leaf')[1]])
        self.assertEqual(list(graph.charged(['names'])), ['output'])
        self.assertEqual(graph.charged(['names'])['output'][0], ['names', 'loud', 'print'])
        self.assertEqual(graph.charged(['apply']), {})
        for name in FIXTURES:
            with self.subTest(name): self.same(checked(ROOT / 'tests' / 'pass' / name))


class ScanTests(unittest.TestCase):
    def direct(self, body, **parts):
        ir = program(body, **parts)
        graph = HostUses(ir)
        found = graph.direct("f")
        self.assertEqual(shape(found), shape(reference_scan(graph, ir.functions["f"])))
        return found

    def test_every_place_a_node_sits_in_is_read_in_source_order(self):
        places = {
            "operand": lambda inner: node("binary", "+", [node("literal", 1), inner]),
            "argument": lambda inner: call("helper", node("literal", 1), inner),
            "field": lambda inner: node("record", "R", [], fields={"a": node("literal", 1), "b": inner}),
            "field of a call": lambda inner: call("helper", node("literal", 1), fields={"a": inner}),
            "body": lambda inner: node("while", None, [node("literal", True)], body=[node("expr", None, [inner])]),
            "else": lambda inner: node("if", None, [node("literal", True)], body=[], **{"else": [node("expr", None, [inner])]}),
            "arms": lambda inner: node("if", None, [node("name", "v")], arms=[node("expr", None, [inner])]),
        }
        for place, wrap in places.items():
            with self.subTest(place):
                first, second = call("print", node("literal", 1)), call("print", node("literal", 2))
                uses, edges = self.direct([node("expr", None, [wrap(first)]), node("expr", None, [wrap(second)])], functions=["helper"])
                self.assertIs(uses["output"][1], first)
                unsafe = node("unsafe", None, [], body=[node("expr", None, [call("host_random_fill")])])
                uses, _ = self.direct([node("expr", None, [wrap(unsafe)])], functions=["helper"])
                self.assertEqual(list(uses), ["unsafe", "random"])

    def test_parts_are_read_in_the_order_of_the_plain_walk(self):
        order = [call(name) for name in ("print", "read_stdin", "host_random_fill", "os.args", "os.env")]
        holder = node("record", "R", [order[0]], fields={"a": order[1]}, body=[order[2]], arms=[order[4]], **{"else": [order[3]]})
        uses, _ = self.direct([holder])
        self.assertEqual(list(uses), ["output", "input", "random", "args", "env"])

    def test_a_type_operand_is_not_an_operand(self):
        for callee, position in TYPE_OPERAND_POSITIONS.items():
            with self.subTest(callee):
                arguments = [node("literal", index) for index in range(position + 2)]
                arguments[position] = node("not a node of the language")
                uses, _ = self.direct([node("expr", None, [call(callee, *arguments)])])
                self.assertNotEqual(uses.get(UNKNOWN, ("",))[0], "not a node of the language")
                arguments[position + 1] = node("not a node of the language")
                uses, _ = self.direct([node("expr", None, [call(callee, *arguments)])])
                self.assertEqual(uses[UNKNOWN][0], "not a node of the language")
        uses, _ = self.direct([call("native_allocator", node("not a node of the language"), call("print"))])
        self.assertEqual(list(uses), ["extern", "output"])

    def test_only_known_simd_operations_are_local_and_their_operands_are_visited(self):
        for op in ("splat", "from_array", "to_array", "extract", "replace", "wrapping_add", "equal", "not_equal"):
            with self.subTest(op=op):
                uses, edges = self.direct([node("simd", op, [call("helper"), call("print")])], functions=["helper"])
                self.assertEqual(list(uses), ["output"])
                self.assertEqual([edge.target for edge in edges], ["helper"])
        uses, _ = self.direct([node("simd", "future_operation", [call("print")])])
        self.assertEqual(list(uses), [UNKNOWN, "output"])

    def test_what_is_not_known_is_named(self):
        uses, _ = self.direct([node("expr", None, [node("new syntax", None, [call("print")])])])
        self.assertEqual((uses[UNKNOWN][0], list(uses)), ("new syntax", [UNKNOWN, "output"]))
        uses, _ = self.direct([call("new_builtin")])
        self.assertEqual(uses[UNKNOWN][0], "new_builtin")
        # A call through a value names no function, also one whose mark is present and false.
        uses, edges = self.direct([call("helper", indirect=True), call("print", indirect=True)], functions=["helper"])
        self.assertEqual((uses, edges), ({}, []))
        uses, edges = self.direct([call("helper", indirect=False)], functions=["helper"])
        self.assertEqual((uses[UNKNOWN][0], edges), ("fn value helper", []))
        uses, edges = self.direct([call("helper", names_function="gone")], functions=["helper"])
        self.assertEqual((uses[UNKNOWN][0], [edge.target for edge in edges]), ("gone", ["helper"]))

    def test_edges_keep_their_marks(self):
        body = [call("helper", supplied="closure", forwards_closures=True), node("function_ref", "helper", supplied="value"),
                call("helper", names_function="other", forwards_types=True), node("c_function", None, [], callee="helper"),
                node("c_function", None, [], callee="strlen"), call("__task_parallel"), call("strlen")]
        uses, edges = self.direct(body, functions=["helper", "other", "__task_parallel"], foreign=["strlen"])
        self.assertEqual([(edge.target, edge.supplied, edge.forwards_closures, edge.forwards_types) for edge in edges],
                         [("helper", "closure", True, False), ("helper", "value", False, False),
                          ("helper", None, False, True), ("other", None, False, False), ("helper", None, False, False),
                          ("__task_parallel", None, False, False)])
        self.assertEqual([edge.node for edge in edges], [body[0], body[1], body[2], body[2], body[3], body[5]])
        self.assertEqual({use: found[0] for use, found in uses.items()}, {"extern": "strlen", "threads": "task.parallel"})
        self.assertIs(uses["extern"][1], body[4])

    def test_only_nodes_are_read_and_a_kind_of_node_is_one(self):
        class Marked(Node): pass
        marked = Marked("call", TOKEN, None, [node("name", "print")], {})
        uses, _ = self.direct([node("expr", None, ["text", None, 3, marked])])
        self.assertIs(uses["output"][1], marked)
        uses, _ = self.direct([node("record", "R", [], fields={"a": "text", "b": call("print")}), "text", None])
        self.assertEqual(list(uses), ["output"])

    def test_a_changed_table_counts_in_the_next_program(self):
        body = [node("expr", None, [node("binary", "+", [call("print"), call("live_allocations")])])]
        self.assertEqual(list(self.direct(body)[0]), ["output"])
        with patch.object(host_uses, "_KNOWN_NODES", host_uses._KNOWN_NODES - {"binary"}):
            self.assertEqual(self.direct(body)[0][UNKNOWN][0], "binary")
        with patch.object(host_uses, "_KNOWN_INTRINSICS", host_uses._KNOWN_INTRINSICS - {"live_allocations"}):
            self.assertEqual(self.direct(body)[0][UNKNOWN][0], "live_allocations")
        with patch.dict(host_uses.HOST_FUNCTIONS, {"live_allocations": "clock"}):
            self.assertEqual(list(self.direct(body)[0]), ["output", "clock"])
        self.assertEqual(list(self.direct(body)[0]), ["output"])

    def test_a_program_that_changes_is_scanned_as_it_is_then(self):
        ir = program([call("helper")])
        self.assertEqual((HostUses(ir).direct("f")[0][UNKNOWN][0], HostUses(ir).direct("f")[1]), ("helper", []))
        ir.functions["helper"] = node("fn", "helper", [call("print")])
        graph = HostUses(ir)
        self.assertEqual([edge.target for edge in graph.direct("f")[1]], ["helper"])
        self.assertEqual(graph.reachable(["f"]), {"f", "helper"})
        self.assertEqual(graph.charged(["f"])["output"][0], ["f", "helper", "print"])
        ir.imported["helper"] = SimpleNamespace(host=("files",))
        self.assertEqual(HostUses(ir).charged(["f"])["files"][0], ["f", "helper", "helper"])

    def test_plain_nodes_do_not_ask_for_their_operands(self):
        leaves = [node("binary", "+", [node("name", "a"), node("literal", index)]) for index in range(50)]
        body = [node("expr", None, [leaf]) for leaf in leaves] + [call("print", node("literal", 1)), node("record", "R", [], fields={"a": node("literal", 1)})]
        asked = []
        def counted(of): asked.append(of.kind); return expression_children(of)
        with patch.object(host_uses, "expression_children", counted):
            uses, _ = HostUses(program(body)).direct("f")
        self.assertEqual((list(uses), sorted(asked)), (["output"], ["call", "record"]))


class LibrariesTests(unittest.TestCase):
    def test_owner_answers_as_before_and_compares_a_file_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inside, outside, named = str(root / "core" / "text" / "text.crk"), str(root / "app" / "main.crk"), str(root / "lib" / "a.crk")
            owners = {named: "lib"}
            libraries = Libraries(owners, [root / "core", str(root / "base")])
            made = []
            def counted(file): made.append(file); return Path(file)
            with patch.object(host_uses, "Path", counted):
                for _ in range(3):
                    self.assertIsNone(libraries.owner(inside))
                    self.assertEqual(libraries.owner(outside), UNOWNED)
                    self.assertEqual(libraries.owner(named), "lib")
                    self.assertEqual(libraries.owner(""), UNOWNED)
                    self.assertEqual(libraries.owner(str(root / "core")), UNOWNED)  # the folder is not below itself
            self.assertEqual(made, [inside, outside, str(root / "core")])
            # The table of owners is read at every question.
            owners[inside] = "project"
            self.assertEqual(libraries.owner(inside), "project")
            del owners[inside], owners[named]
            self.assertIsNone(libraries.owner(inside))
            self.assertEqual(libraries.owner(named), UNOWNED)
            # Other bundled folders make every kept answer void.
            libraries.bundled = frozenset({root / "app"})
            self.assertEqual((libraries.owner(inside), libraries.owner(outside)), (UNOWNED, None))
            other = Libraries({}, [root / "app"])
            self.assertEqual((other.owner(inside), other.owner(outside)), (UNOWNED, None))


if __name__ == "__main__":
    unittest.main()
