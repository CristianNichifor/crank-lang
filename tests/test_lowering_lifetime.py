"""What the checker, its chains and lowering hold together: freed by reference counts alone."""
import gc
from pathlib import Path
import unittest
from unittest import mock
from weakref import ref

from crank_lang.frontend import instance_chains
from crank_lang.frontend.frontend import Checker, Fault, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir import ir as lowering, pass_verify
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import Lowerer, ProgramIR, _copy_template, lower

ROOT = Path(__file__).resolve().parents[1]

GENERIC = """type Pair(comptime A: Type) { left: A, right: A }
error Low { Small = "small" }
fn swapped(comptime A: Type, pair: Pair(A)) -> Pair(A) { return Pair(A) { left: pair.right, right: pair.left } }
fn check(value: i32) -> Low!i32 {
    if value < 0 { fail Low.Small }
    return value
}
fn main() -> i32 {
    let a = swapped(i32, Pair(i32) { left: 1, right: 2 })
    let b = swapped(u8, Pair(u8) { left: 1, right: 2 })
    return check(a.left + b.right as i32) catch 0
}
"""


class LifetimeTests(unittest.TestCase):
    def setUp(self):
        self.made = {Checker: [], Lowerer: [], instance_chains.InstanceChains: [], ProgramIR: []}
        for kind, seen in self.made.items():
            original = kind.__init__

            def record(this, *arguments, _original=original, _seen=seen, **options):
                _seen.append(ref(this))
                _original(this, *arguments, **options)
            patch = mock.patch.object(kind, "__init__", record)
            patch.start()
            self.addCleanup(patch.stop)
        gc.collect()
        if gc.isenabled(): self.addCleanup(gc.enable)
        gc.disable()

    def alive(self):
        return {kind.__name__: count for kind, seen in self.made.items()
                if (count := sum(item() is not None for item in seen))}

    def fault(self, action):
        """The message of the fault that action raises; its frames are gone on return."""
        try: action()
        except Fault as fault: return fault.diagnostic.code, fault.diagnostic.message
        self.fail("no fault")

    def lowered(self, name):
        checker, diagnostics = compile_path(ROOT / name)[1:3]
        self.assertEqual([d.message for d in diagnostics], [])
        return lower(checker)

    def test_lowering_leaves_no_checker_lowerer_or_program(self):
        for name in ("examples/closures.crk", "examples/closures-escaping.crk", "examples/byte-builder-join.crk",
                     "examples/generic-data.crk"):
            with self.subTest(name):
                self.assertIn("main", self.lowered(name).functions)
                self.assertTrue(all(self.made.values()))
                self.assertEqual(self.alive(), {})

    def test_the_verified_passes_leave_no_checker_or_lowerer(self):
        # The evidence objects of the verifiers still hold the program in cycles of their own.
        with pass_verify.verification("native"):
            self.lowered("examples/byte-builder-join.crk")
        self.assertTrue(self.made[Checker] and self.made[Lowerer])
        self.assertEqual({"Checker", "Lowerer"} & self.alive().keys(), set())

    def test_a_program_outlives_its_checker(self):
        program = lower(compile_source(GENERIC)[2])
        self.assertEqual(self.alive(), {"ProgramIR": 1})
        gc.collect()
        self.assertEqual(Interpreter(program).run("main"), 3)

    def test_recursion_without_end_releases_the_lowering(self):
        for name in ("self-recursion-direct", "self-recursion-mutual", "self-recursion-try"):
            with self.subTest(name):
                self.assertTrue(self.fault(lambda: self.lowered(f"tests/reject/{name}.crk"))[0].startswith("E"))
                self.assertTrue(self.made[Lowerer])
                self.assertEqual(self.alive(), {})

    def test_a_chain_with_too_long_names_releases_the_lowering(self):
        action = lambda: self.lowered("tests/reject/endless-copies-pair.crk")
        first = self.fault(action)
        self.assertEqual(first[0], "E183")
        self.assertTrue(first[1].startswith("main starts a chain of copies of f whose type names exceed"), first[1])
        self.assertEqual(self.alive(), {})
        self.assertEqual(self.fault(action), first)

    def test_a_checker_lowers_twice_to_the_same_program(self):
        checker = compile_source(GENERIC)[2]
        first, second = lower(checker), lower(checker)
        self.assertEqual(list(first.functions), list(second.functions))
        self.assertEqual({k: repr(v) for k, v in first.functions.items()}, {k: repr(v) for k, v in second.functions.items()})
        self.assertEqual(checker.chains.spell("main"), "main")

    def test_a_copied_template_leaves_nothing_behind(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                template = compile_source(GENERIC)[2].functions["swapped"]
                if refused: template.attrs["odd"] = mock.sentinel.unknown
                while gc.collect(): pass  # garbage of an earlier test can need two (test_ir_verify_walk.py)
                self.assertEqual(_copy_template(template) is None, refused)
                self.assertEqual(gc.collect(), 0)

    def test_chains_of_a_bound_method_outlive_their_owner(self):
        class Owner:
            def spell(self, name): return name.upper()
        owner = Owner()
        chains = instance_chains.InstanceChains(None, owner.spell)
        self.assertEqual(chains.spell("f"), "F")
        del owner
        self.assertEqual(chains.spell("f"), "f")

    def test_releasing_an_owner_twice_or_without_chains(self):
        checker = compile_source(GENERIC)[2]
        checker.display_names = {"made": "written"}
        for _ in range(2):
            instance_chains.release_owner(checker)
            self.assertEqual(checker.chains.spell("made"), "written")
        chains = checker.chains
        del checker
        self.assertEqual(chains.spell("made"), "made")
        bare = type("Bare", (), {})()
        instance_chains.release_owner(bare)  # elaboration failed before it had chains
        self.assertFalse(hasattr(bare, "chains"))


if __name__ == "__main__":
    unittest.main()
