"""Specialization copies a generic template once and updates that private copy in place.

The comparison arm copies every template with clone_ast, gives every node its own attribute
dict and asks for the reuse key at each call, as before. IR (with its aliases), C and the
first fault must match, and a warm session must match a fresh compilation after every edit.
"""
import copy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Fault, Node, Token, Ty, clone_ast
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental.incremental_functions import FunctionReuseSession
from crank_lang.ir import ir as lowering
from crank_lang.ir.ir import Lowerer, _copy_template, _lower_owned_fresh, lower
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """type Pair(comptime T: Type) { left: T, right: T }
type Reading { celsius: i32, steady: bool }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    let held = pair
    return Pair(T) { left: held.right, right: held.left }
}

fn filled(comptime T: Type, comptime N: usize, items: [N]T) -> usize {
    mut seen: usize = 0
    for item in items { if seen < N { seen += 1 } }
    return seen
}

fn same(comptime T: Type, value: T) -> T { return value }

fn leaf(x: i32) -> i32 { return same(i32, x) + 1 }

fn main() -> i32 {
    let small = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let wide = swapped(i64, Pair(i64) { left: 3, right: 4 })
    let odd = swapped(Reading, Pair(Reading) {
        left: Reading { celsius: 5, steady: true }, right: Reading { celsius: 6, steady: false } })
    let three = [3]i32 { 1, 2, 3 }
    let two = [2]u8 { 1, 2 }
    let count = filled(i32, 3, three) + filled(u8, 2, two)
    return small.left + (wide.right as i32) + odd.left.celsius + (count as i32) + leaf(2) + same(i32, 4)
}
"""


def _replaced(source, *edits):
    for old, new in edits:
        if source.count(old) != 1: raise AssertionError(f"edit anchor is not unique: {old!r}")
        source = source.replace(old, new)
    return source


# Each is one request of a session. Every one is compared with a fresh compilation.
EDITS = (
    ("unchanged", SOURCE),
    ("concrete body", _replaced(SOURCE, ("same(i32, x) + 1", "same(i32, x) + 2"))),
    ("generic body", _replaced(SOURCE, ("T { return value }", "T {\n    let kept = value\n    return kept\n}"))),
    ("layout", _replaced(SOURCE, ("steady: bool }", "steady: bool, spare: u64 }"),
                         ("steady: true }", "steady: true, spare: 1 }"),
                         ("steady: false }", "steady: false, spare: 2 }"))),
    ("generic layout", _replaced(SOURCE, ("{ left: T, right: T }", "{ right: T, left: T }"))),
    ("new instance first", _replaced(SOURCE, ("fn main() -> i32 {\n", "fn main() -> i32 {\n    let early = same(u8, 1)\n"))),
    ("restored", SOURCE),
)
# The body is legal until a type is chosen: two instances are wrong and the first one is reported.
FAULTY = """fn rest(comptime T: Type, a: T, b: T) -> T { return a % b }
fn twice(comptime T: Type, a: T) -> T { return rest(T, a, a) }

fn main() -> i32 {
    let ok = rest(i32, 7, 4)
    let first = twice(f32, 1.0)
    let second = rest(f64, 1.0, 2.0)
    return ok
}
"""


def _always_fresh(self, n, mapping, _node=Lowerer.node):
    """Lowerer.node as it was: every node gets a new attribute dict."""
    self._active_attrs_private = False
    self._active_function_keyed = True
    return _node(self, n, mapping)


def _as_before():
    return (mock.patch.object(lowering, "_copy_template", lambda original, known_tree=False: None),
            mock.patch.object(Lowerer, "node", _always_fresh))


def _shown(diagnostic):
    token = diagnostic.token
    return (diagnostic.code, diagnostic.message, diagnostic.hint, token.line, token.col, token.start, token.end)


class _Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "main.crk"

    def checked(self, source):
        self.path.write_text(source)
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(self.path)
        self.assertEqual(diagnostics, [])
        return checker

    def template(self, checker, name):
        return next(fn for key, fn in checker.functions.items() if key.endswith(name))


class SameLowering(_Folder):
    def lowered(self, source, lower_program):
        try: ir = lower_program(self.checked(source), stable_bindings=True)
        except Fault as fault: return _shown(fault.diagnostic)
        names = [(name, fn.attrs.get("specialization_identity"), fn.attrs.get("function_instance_id"))
                 for name, fn in ir.functions.items()]
        return names, canonical_ir_sha256(ir), CBackend(ir, profile="hosted").generate()

    def both(self, source, lower_program=_lower_owned_fresh):
        found = self.lowered(source, lower_program)
        one, two = _as_before()
        with one, two: self.assertEqual(found, self.lowered(source, lower_program))
        return found

    def test_names_order_identities_aliases_and_c_are_unchanged(self):
        for lower_program in (_lower_owned_fresh, lower):
            for name, source in EDITS:
                with self.subTest(edit=name, lower=lower_program.__name__):
                    names, _, _ = self.both(source, lower_program)
                    self.assertGreaterEqual(sum(identity is not None for _, identity, _ in names), 6)

    def test_the_first_wrong_instance_is_the_one_reported(self):
        shown = self.both(FAULTY)
        self.assertIsInstance(shown[0], str)
        self.assertEqual(shown[3], 1)  # the operator in the body of rest

    def test_a_template_with_one_dict_in_two_nodes_is_lowered_as_before(self):
        # Such a tree is copied by clone_ast, which keeps the two nodes on one dict.
        def lowered():
            checker = self.checked(SOURCE)
            pending, named = [self.template(checker, "swapped")], []
            while pending:
                node = pending.pop()
                if node.kind == "name" and node.value == "held": named.append(node)
                pending.extend(node.children)
                pending.extend(child for child in node.attrs.get("fields", {}).values())
            self.assertEqual(len(named), 2)
            named[1].attrs = named[0].attrs
            worker = Lowerer(checker)
            worker.token = checker.program.token
            swapped = checker.functions[self.template(checker, "swapped").value]
            data = next(ty for ty in checker.data.instances if ty[0].endswith("Pair"))
            key = worker.specialize(swapped.value, {"T": data[1][0]})
            self.assertNotIn(key, worker._copied_templates)
            return canonical_ir_sha256(lower(checker, stable_bindings=True))
        found = lowered()
        one, two = _as_before()
        with one, two: self.assertEqual(found, lowered())

    def test_the_owned_and_the_copying_entry_agree(self):
        self.assertEqual(self.both(SOURCE), self.both(SOURCE, lower))

    def test_the_checked_program_is_not_changed_by_lowering_it(self):
        checker = self.checked(SOURCE)
        before = {name: fn.dump() for name, fn in checker.functions.items()}
        first = canonical_ir_sha256(lower(checker, stable_bindings=True))
        self.assertEqual({name: fn.dump() for name, fn in checker.functions.items()}, before)
        self.assertEqual(canonical_ir_sha256(lower(checker, stable_bindings=True)), first)


class TemplateCopy(_Folder):
    def parts(self, root):
        """Every mutable object of a tree by identity."""
        found, pending = {}, [root]
        while pending:
            value = pending.pop()
            if type(value) not in (Node, Token, list, dict, tuple) or id(value) in found: continue
            if type(value) is not tuple: found[id(value)] = value
            pending.extend(vars(value).values() if type(value) in (Node, Token)
                           else value.values() if type(value) is dict else value)
        return found

    def test_a_copy_equals_clone_ast_and_shares_nothing_mutable(self):
        checker = self.checked(SOURCE)
        for name in ("swapped", "filled", "same"):
            original = self.template(checker, name)
            one, two, cloned = _copy_template(original), _copy_template(original, True), clone_ast(original)
            self.assertEqual(one, cloned)
            self.assertEqual(two, cloned)
            self.assertEqual(canonical_ir_sha256(lowering.ProgramIR(functions={"f": one})),
                             canonical_ir_sha256(lowering.ProgramIR(functions={"f": cloned})))
            self.assertFalse(self.parts(one).keys() & self.parts(original).keys())
            self.assertFalse(self.parts(one).keys() & self.parts(two).keys())

    def test_a_repeated_container_or_an_unknown_value_is_left_to_clone_ast(self):
        token = Token("name", "x", 0, 1, 1, 1)
        leaf = Node("name", token, "x", attrs={"resolved": Ty("T")})
        body = [leaf]
        class Other: pass
        refused = {
            "node twice": Node("fn", token, "f", [leaf, leaf]),
            "attributes twice": Node("fn", token, "f", [leaf, Node("name", token, "x", attrs=leaf.attrs)]),
            "list twice": Node("fn", token, "f", attrs={"body": body, "else": body}),
            "empty list twice": Node("fn", token, "f", [Node("name", token, "x", body[1:]), Node("name", token, "y")]),
            "node in a tuple": Node("fn", token, "f", attrs={"held": (leaf,)}),
            "token in a tuple": Node("fn", token, "f", attrs={"held": (token,)}),
            "unknown value": Node("fn", token, "f", attrs={"held": Other()}),
            "set": Node("fn", token, "f", attrs={"held": {1}}),
        }
        empty = refused["empty list twice"].children
        empty[1].children = empty[0].children
        for name, tree in refused.items():
            with self.subTest(name): self.assertIsNone(_copy_template(tree))
        shared_token = _copy_template(Node("fn", token, "f", [copy.deepcopy(leaf), Node("name", token, "y")]))
        self.assertIs(shared_token.token, shared_token.children[1].token)
        self.assertIsNot(shared_token.token, token)


class ReplacedAttributes(_Folder):
    def worker(self):
        checker = self.checked("fn main() {}")
        worker = Lowerer(checker)
        worker.token = checker.program.token
        return worker, checker.program.token

    def test_two_nodes_never_leave_with_one_dict(self):
        for concrete in (Ty("i32"), Ty("T")):  # unchanged and substituted
            worker, token = self.worker()
            attrs = {"resolved": concrete}
            one, two = Node("name", token, "x", attrs=attrs), Node("name", token, "x", attrs=attrs)
            worker.node(Node("expr", token, None, [one, two]), {"T": Ty("u8")})
            self.assertIsNot(one.attrs, two.attrs)
            self.assertEqual(one.attrs, two.attrs)
            self.assertEqual(one.attrs["resolved"], Ty("i32") if concrete == Ty("i32") else Ty("u8"))
            self.assertEqual(attrs, {"resolved": concrete})  # the dict itself was not written to

    def test_only_a_copied_template_is_updated_in_place(self):
        for private in (False, True):
            for kind, given in (("name", {"resolved": Ty("i32")}),
                                ("bind", {"a": 1, "type": Ty("T"), "resolved": Ty("T"), "z": True})):
                worker, token = self.worker()
                worker._active_attrs_private = private
                node, before = Node(kind, token, "x", attrs=given), dict(given)
                worker.node(node, {"T": Ty("buffer", Ty("u8"))})
                self.assertEqual(node.attrs is given, private)
                expected = before.copy()
                if kind == "bind":
                    expected.update(type=Ty("buffer", Ty("u8")), resolved=Ty("buffer", Ty("u8")),
                                    supplied_type=True)
                self.assertEqual(list(node.attrs.items()), list(expected.items()))
                if not private: self.assertEqual(given, before)


class WarmSession(unittest.TestCase):
    """A session needs the strict source bootstrap and an interpreter of its own: one process per test."""
    def in_a_session(self, name):
        result = subprocess.run([sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                                 str(Path(__file__).resolve()), "--warm", name], capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def test_edits_ir(self): self.in_a_session("test_every_edit_gives_the_fresh_ir")
    def test_edits_c(self): self.in_a_session("test_every_edit_gives_the_fresh_c")
    def test_failure(self): self.in_a_session("test_a_failed_request_reports_as_fresh_and_keeps_the_session")
    def test_operand_types(self): self.in_a_session("test_operands_that_need_concrete_types_are_checked_on_every_request")


class _WarmRequests:
    def fresh(self, source):
        ir = lower(self.checked(source), stable_bindings=True)
        return ir, CBackend(ir, profile="hosted").generate()

    def test_every_edit_gives_the_fresh_ir(self):
        session, hits = FunctionReuseSession(), {}
        self.addCleanup(session.close)
        for name, source in (("cold", SOURCE), *EDITS):
            with self.subTest(edit=name):
                ir, _ = self.fresh(source)
                warm = session.compile(self.path)
                hits[name] = warm.lowered_body_hits
                self.assertEqual(list(warm.ir.functions), list(ir.functions))
                self.assertEqual(canonical_ir_sha256(warm.ir), canonical_ir_sha256(ir))
        self.assertEqual(hits["cold"], 0)
        self.assertGreater(hits["unchanged"], 0)
        # The body that leaf calls changed, so its recipe no longer holds.
        self.assertLess(hits["generic body"], hits["unchanged"])

    def test_every_edit_gives_the_fresh_c(self):
        session = CEmissionSession(reuse_unchanged_bundle=False)
        self.addCleanup(session.close)
        for name, source in (("cold", SOURCE), *EDITS):
            with self.subTest(edit=name):
                _, expected = self.fresh(source)
                emitted = session.emit(self.path, profile="hosted")
                self.assertEqual((emitted.source, emitted.manifest), expected)

    def test_a_failed_request_reports_as_fresh_and_keeps_the_session(self):
        session = FunctionReuseSession()
        self.addCleanup(session.close)
        self.path.write_text(SOURCE)
        session.compile(self.path)
        with self.assertRaises(Fault) as fresh: lower(self.checked(FAULTY), stable_bindings=True)
        with self.assertRaises(Fault) as warm: session.compile(self.path)
        self.assertEqual(_shown(warm.exception.diagnostic), _shown(fresh.exception.diagnostic))
        ir, _ = self.fresh(SOURCE)
        again = session.compile(self.path)
        self.assertGreater(again.lowered_body_hits, 0)
        self.assertEqual(canonical_ir_sha256(again.ir), canonical_ir_sha256(ir))

    def test_operands_that_need_concrete_types_are_checked_on_every_request(self):
        session = CEmissionSession(reuse_unchanged_bundle=False)
        self.addCleanup(session.close)
        for name in ("return-void-call", "map-dense", "iteration-for-mut", "map-errors"):
            _, expected = self.fresh((ROOT / "tests/pass" / f"{name}.crk").read_text())
            session.clear()
            for request in ("cold", "warm", "warm again"):
                with self.subTest(fixture=name, request=request):
                    emitted = session.emit(self.path, profile="hosted")
                    self.assertEqual((emitted.source, emitted.manifest), expected)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--warm"]:
        WarmRequests = type("WarmRequests", (_WarmRequests, _Folder), {})
        unittest.main(argv=sys.argv[:1], defaultTest="WarmRequests." + sys.argv[2])
    else: unittest.main()
