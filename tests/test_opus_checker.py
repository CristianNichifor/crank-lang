"""The lifetime of a Checker, the objects that a compile leaves, and the copies clone_ast makes."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
import gc
import tempfile
import unittest
import weakref

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Node, Token, Ty, clone_ast, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]

GENERIC = """error Inner { Bad = "bad" }
error Outer { include Inner, Worse = "worse" }
type Shape { side: i32 }
const UNIT: Shape = Shape { side: 3 }
const LIMIT: i32 = 4 + 3
fn same(comptime T: Type, value: T) -> T { return value }
fn check(value: i32) -> Outer!i32 {
    if value > LIMIT { fail Outer.Worse }
    return same(i32, value) + UNIT.side
}
fn main() -> i32 { return check(REVISION) catch 0 }
"""
CLOSURE = """fn each(items: []i32, keep: ref fn(i32) -> bool) -> i32 {
    mut count = 0
    for x in items { if keep(x) { count += 1 } }
    return count
}
fn main() -> i32 {
    let values = [3]i32 { 1, 5, 2 }
    let limit = 2
    return each(view(values), fn [copy limit](x) { return x > limit })
}
"""
ENDLESS_CLOSURES = ("closure", "closure-two-calls", "closure-in-closure")


class without_collector:
    """Only reference counts free objects in the body."""
    def __enter__(self):
        self.enabled = gc.isenabled()
        gc.collect()
        gc.disable()
    def __exit__(self, *_):
        if self.enabled: gc.enable()


class CheckerLifetimeTests(unittest.TestCase):
    def assert_freed(self, compile_checker, *, accepted=True):
        with without_collector():
            checker, diagnostics = compile_checker()
            self.assertEqual(not diagnostics, accepted, [d.message for d in diagnostics])
            released = weakref.ref(checker)
            self.assertIs(released(), checker)
            del checker, diagnostics
            self.assertIsNone(released())

    def test_a_released_checker_is_freed_without_the_collector(self):
        for source in (GENERIC.replace("REVISION", "1"), CLOSURE):
            self.assert_freed(lambda: compile_source(source)[2:])

    def test_rejected_programs_and_own_closures_release_their_checker(self):
        self.assert_freed(lambda: compile_source("fn main() -> i32 { return true }")[2:], accepted=False)
        self.assert_freed(lambda: compile_path(ROOT / "tests/reject/endless-copies-closure.crk")[1:3], accepted=False)
        self.assert_freed(lambda: compile_path(ROOT / "examples/closures-escaping.crk")[1:3])

    def test_the_chains_of_a_live_checker_still_spell_its_functions(self):
        checker = compile_path(ROOT / "examples/closures.crk")[1]
        self.assertTrue(checker.display_names)
        gc.collect()
        for made, written in checker.display_names.items(): self.assertEqual(checker.chains.spell(made), written)
        chains = checker.chains
        del checker
        gc.collect()
        self.assertEqual(chains.spell("main"), "main")  # a caller may keep the chains alone

    def test_own_closures_leave_chains_that_ask_the_checker_of_the_caller(self):
        # The state of this checker came from another one, which is gone.
        checker = compile_path(ROOT / "examples/closures-escaping.crk")[1]
        gc.collect()
        checker.display_names = {"made": "written"}
        self.assertEqual(checker.chains.spell("made"), "written")

    def test_endless_chains_name_the_functions_of_the_source(self):
        for name in ENDLESS_CLOSURES:
            with self.subTest(name=name):
                found = compile_path(ROOT / f"tests/reject/endless-copies-{name}.crk")[2]
                self.assertEqual([d.code for d in found], ["E183"])
                self.assertTrue(found[0].message.startswith("main starts a chain of copies of "), found[0].message)
                self.assertNotIn("__closure", found[0].message)

    def test_edit_requests_do_not_accumulate_checkers(self):
        """Each request replaces the last one, as an editor does; the collector never runs."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            earlier, live = [], None
            with without_collector():
                for revision in range(6):
                    broken = revision == 3
                    path.write_text(GENERIC.replace("REVISION", "true" if broken else str(revision)))
                    program, checker, diagnostics, _ = compile_path(path)
                    self.assertEqual([d.code for d in diagnostics], ["E103"] if broken else [])
                    live = checker
                    earlier.append(weakref.ref(checker))
                    del program, checker, diagnostics
                    self.assertEqual([ref() for ref in earlier[:-1]], [None] * revision)
                    self.assertIs(earlier[-1](), live)
                del live
                self.assertIsNone(earlier[-1]())

    def test_lowered_edits_match_a_fresh_compile(self):
        """Two requests in a row lower to the same functions, whatever was released between them."""
        def lowered(revision):
            _, _, checker, diagnostics = compile_source(GENERIC.replace("REVISION", str(revision)))
            self.assertEqual(diagnostics, [])
            return {name: graph(fn) for name, fn in lower(checker).functions.items()}
        first = lowered(1)
        self.assertNotEqual(lowered(2), first)
        self.assertEqual(lowered(1), first)

    def test_frontend_helpers_leave_no_cycles(self):
        source = GENERIC.replace("REVISION", "1") + """fn stop() {}
fn pick(n: i32) -> i32 {
    defer stop()
    match n {
        1 { return 2 }
        _ { return 3 }
    }
}
"""
        with without_collector():
            flags = gc.get_debug()
            gc.set_debug(gc.DEBUG_SAVEALL)
            try:
                self.assertEqual(compile_source(source)[3], [])
                gc.collect()
                names = {f"{o.__module__}.{o.__qualname__}" for o in gc.garbage if type(o) is type(clone_ast)}
                checkers = [o for o in gc.garbage if type(o) is frontend.Checker]
            finally:
                gc.set_debug(flags)
                gc.garbage.clear()
        self.assertEqual(checkers, [])
        self.assertEqual({n for n in names if n.startswith("crank_lang.frontend.frontend.")
                          and n.rpartition(".")[2] in {"alias", "evaluate", "substitute_type", "has_try", "rename", "has_vector"}}, set())


def graph(value, seen=None):
    """The shape of a tree with every shared object numbered, so aliases count."""
    seen = {} if seen is None else seen
    if value is None or isinstance(value, (str, int, float, bytes, Ty)): return type(value).__name__, value
    if id(value) in seen: return "again", seen[id(value)]
    seen[id(value)] = len(seen)
    if isinstance(value, (Node, Token)): return type(value).__name__, graph(vars(value), seen)
    if isinstance(value, dict): return "dict", [(graph(k, seen), graph(v, seen)) for k, v in value.items()]
    if isinstance(value, (list, tuple)): return type(value).__name__, [graph(v, seen) for v in value]
    return type(value).__name__, repr(value)


class CloneTests(unittest.TestCase):
    def node(self, name="x"):
        return Node("name", Token("id", name, 0, 1, 1, 1), name)

    def assert_copies(self, value):
        expected, copied = deepcopy(value), clone_ast(value)
        self.assertEqual(graph(copied), graph(expected))
        self.assertEqual(graph(copied), graph(value))
        return copied

    def test_shared_containers_and_states_stay_shared(self):
        first, second = self.node("a"), self.node("b")
        second.token = first.token
        second.children = first.children
        second.attrs = first.attrs
        first.attrs["self"] = first
        first.attrs["children"] = first.children
        for order in ([first, second], [second, first]):
            copied = self.assert_copies(order)
            self.assertIs(copied[0].children, copied[1].children)
            self.assertIs(copied[0].attrs, copied[1].attrs)
            self.assertIs(copied[0].token, copied[1].token)
            self.assertIsNot(copied[0].attrs, first.attrs)
        for held in (vars(first), vars(first.token)):
            for order in ([first, held], [held, first]):
                copied = self.assert_copies(order)
                node, state = copied if order[0] is first else copied[::-1]
                self.assertIs(state, vars(node) if held is vars(first) else vars(node.token))
        third = self.node("c")
        third.__dict__ = vars(first)
        copied = self.assert_copies([first, third])
        self.assertIs(vars(copied[0]), vars(copied[1]))

    def test_extensions_and_unusual_shapes_keep_the_general_copy(self):
        extended = self.node(); extended.extra = [extended]
        reordered = self.node(); kind = reordered.kind; del reordered.kind; reordered.kind = kind
        odd = self.node(); odd.attrs = None; odd.children = (self.node(),)
        token = self.node(); token.token.note = ["mutable"]
        for value in (extended, reordered, odd, token): self.assert_copies([value, value])

    def test_programs_copy_alike_with_and_without_reference_counts(self):
        program = compile_source(GENERIC.replace("REVISION", "1"))[0]
        lean = self.assert_copies(program)
        with patch.object(frontend, "_PRIVATE_REFERENCES", 0): general = clone_ast(program)
        self.assertEqual(graph(lean), graph(general))
        lean.children[0].attrs["mark"] = True
        self.assertNotIn("mark", program.children[0].attrs)

    @unittest.skipUnless(frontend._PRIVATE_REFERENCES, "needs CPython reference counts")
    def test_a_plain_copy_registers_only_nodes_and_tokens(self):
        root = self.node("root")
        root.children = [self.node(str(i)) for i in range(20)]
        lean, general = {}, {}
        frontend._copy_owned(root, lean)
        frontend._copy_value(root, general)
        self.assertEqual(len(lean), 2 * 21)
        self.assertEqual(len(general), 6 * 21)


if __name__ == "__main__":
    unittest.main()
