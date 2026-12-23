"""The lifetime of a Checker and the objects that a compile leaves."""
from pathlib import Path
import gc
import tempfile
import unittest
import weakref

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import clone_ast, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tests.test_ast_copy import graph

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


if __name__ == "__main__":
    unittest.main()
