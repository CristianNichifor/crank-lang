"""Borrowed trait views: slot validation runs once per pair, every check and diagnostic is kept."""
import dataclasses
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend import dyn_views
from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parent.parent

DECLARATIONS = """trait Base { fn tag(self: ref Self) -> i32 }
trait Shape: Base {
    fn area(self: ref Self, scale: i32) -> i32
    fn twice(self: ref Self) -> i32
}
trait Grow { fn grow(self: mut Self, by: i32) }
type Box { side: i32 }
type Disc { side: i32 }
impl Base for Box { fn tag(self: ref Self) -> i32 { return 1 } }
impl Shape for Box {
    fn area(self: ref Self, scale: i32) -> i32 { return self.side * scale }
    fn twice(self: ref Self) -> i32 { return self.side * 2 }
}
impl Grow for Box { fn grow(self: mut Self, by: i32) { self.side += by } }
impl Base for Disc { fn tag(self: ref Self) -> i32 { return 2 } }
impl Shape for Disc {
    fn area(self: ref Self, scale: i32) -> i32 { return self.side + scale }
    fn twice(self: ref Self) -> i32 { return self.side + self.side }
}
fn tagged(b: ref dyn Base) -> i32 { return Base.tag(b) }
fn measure(s: ref dyn Shape, scale: i32) -> i32 { return Shape.area(s, scale) + Shape.twice(s) + tagged(s) }
fn enlarge(g: mut dyn Grow, by: i32) { Grow.grow(mut g, by) }
"""


def program(sites):
    lines = [DECLARATIONS, "fn main() -> i32 {", "    mut a = Box { side: 2 }", "    mut b = Disc { side: 3 }",
             "    mut total = 0"]
    for index in range(sites):
        lines.append(f"    total += measure(dyn(Shape, ref a), {index}) + measure(dyn(Shape, ref b), {index})")
        lines.append(f"    enlarge(dyn(Grow, mut a), {index})")
        lines.append(f"    let local{index}: ref dyn Shape = dyn(Shape, ref a)")
        lines.append(f"    total += Shape.twice(local{index}) + tagged(dyn(Base, ref b))")
    lines += ["    return total", "}", ""]
    return "\n".join(lines)


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    return checker, diagnostics


def counted():
    """Count slot validations without changing them."""
    calls = []

    def validate(table, slot, **options):
        calls.append((table.trait, table.concrete.name, slot.method))
        return real(table, slot, **options)

    real = dyn_views._validate_target
    return calls, mock.patch.object(dyn_views, "_validate_target", validate)


class ValidationWorkTests(unittest.TestCase):
    def test_each_pair_is_validated_once_whatever_the_number_of_sites(self):
        work = {}
        for sites in (1, 8):
            calls, patch = counted()
            with patch:
                checker, diagnostics = checked(program(sites))
            self.assertEqual(diagnostics, [])
            work[sites] = calls
            # Shape has three slots on two receivers, Grow one on Box, Base one on Disc.
            self.assertEqual(len(calls), len(set(calls)))
            self.assertEqual(len(calls), 3 + 3 + 1 + 1)
        self.assertEqual(work[1], work[8])

    def test_every_site_still_reaches_the_same_maker_and_table(self):
        small, _ = checked(program(1))
        large, _ = checked(program(8))
        for checker in (small, large):
            checker.include_tests = False
        makers = lambda ir: sorted(name for name in ir.functions if "$make$" in name)
        self.assertEqual(makers(lower(small)), makers(lower(large)))
        self.assertEqual(sorted(name for name in makers(lower(large)) if "$entry" not in name),
                         ["dyn$Base$make$Disc", "dyn$Shape$make$Box", "dyn$Shape$make$Disc", "mutdyn$Grow$make$Box"])

    def test_shared_inputs_match_the_declared_trait_parameters(self):
        checker, diagnostics = checked(program(1))
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.dyn_inputs, {"Base", "Shape"})
        expected = {p.attrs["dyn_trait"] for fn in checker.functions.values() for p in fn.attrs.get("params", ())
                    if p.attrs.get("dyn_trait") and not p.attrs.get("dyn_mut")}
        self.assertEqual(checker.dyn_inputs, expected)


class ValidationKeptTests(unittest.TestCase):
    def test_a_replaced_target_is_validated_again(self):
        checker, diagnostics = checked(program(2))
        self.assertEqual(diagnostics, [])
        layouts = checker.dyn_layouts
        calls, patch = counted()
        with patch:
            table = layouts.validated("Shape", Ty("Box"))
            self.assertEqual(calls, [])
            self.assertIs(layouts.validated("Shape", Ty("Box")), table)
            self.assertIs(layouts.table("Shape", Ty("Box")), table)
            slot = table.slots[1]
            original = checker.functions[slot.function]
            checker.functions[slot.function] = dataclasses.replace(original)
            self.assertIs(layouts.validated("Shape", Ty("Box")), table)
            self.assertEqual(len(calls), len(table.slots))
            self.assertIs(layouts.validated("Shape", Ty("Box")), table)
            self.assertEqual(len(calls), len(table.slots))

    def test_a_replaced_dispatcher_is_validated_again(self):
        checker, _ = checked(program(1))
        layouts = checker.dyn_layouts
        table = layouts.validated("Grow", Ty("Box"))
        tag = table.slots[0].method
        checker.trait_dispatch[tag] = dataclasses.replace(checker.trait_dispatch[tag])
        calls, patch = counted()
        with patch:
            layouts.validated("Grow", Ty("Box"))
        self.assertEqual(calls, [("Grow", "Box", tag)])

    def test_a_failure_is_reported_each_time_and_never_remembered(self):
        checker, _ = checked(program(1))
        layouts = checker.dyn_layouts
        table = layouts.validated("Shape", Ty("Box"))
        slot = table.slots[1]
        original = checker.functions[slot.function]
        wrong = dataclasses.replace(original, attrs={**original.attrs, "return": Ty("u8")})
        checker.functions[slot.function] = wrong
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "slot signature mismatch"):
                layouts.validated("Shape", Ty("Box"))
        checker.functions[slot.function] = original
        calls, patch = counted()
        with patch:
            self.assertIs(layouts.validated("Shape", Ty("Box")), table)
        self.assertEqual(len(calls), len(table.slots))

    def test_unknown_pairs_fail_like_the_table_lookup(self):
        checker, _ = checked(program(1))
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "missing implementation"):
                checker.dyn_layouts.validated("Grow", Ty("Disc"))
            with self.assertRaisesRegex(ValueError, "unknown trait"):
                checker.dyn_layouts.validated("Absent", Ty("Box"))

    def test_each_rejected_site_keeps_its_own_diagnostic(self):
        source = DECLARATIONS + """fn first() {
    mut d = Disc { side: 1 }
    enlarge(dyn(Grow, mut d), 1)
}
fn second() -> i32 {
    mut a = Box { side: 1 }
    enlarge(dyn(Grow, mut a), 1)
    mut d = Disc { side: 1 }
    enlarge(dyn(Grow, mut d), 2)
    return measure(dyn(Shape, ref a), 1)
}
fn main() -> i32 {
    first()
    return second()
}
"""
        _, diagnostics = checked(source)
        self.assertEqual([(d.code, d.token.line) for d in diagnostics], [("E223", 25), ("E223", 31)])
        for diagnostic in diagnostics:
            self.assertIn("Cannot borrow Disc as Grow: missing implementation", diagnostic.message)

    def test_validated_tables_belong_to_one_checked_program(self):
        first, _ = checked(program(1))
        second, _ = checked(program(1))
        self.assertIsNot(first.dyn_layouts, second.dyn_layouts)
        self.assertIsNot(first.dyn_layouts._validated, second.dyn_layouts._validated)
        self.assertIs(first.dyn_layouts.checker, first)
        table = first.dyn_layouts.validated("Shape", Ty("Box"))
        self.assertIsNot(second.dyn_layouts.validated("Shape", Ty("Box")), table)
        self.assertFalse([name for name, value in vars(dyn_views).items()
                          if isinstance(value, (dict, list, set)) and not name.startswith("__")])

    def test_a_local_view_alone_uses_checked_tables(self):
        calls, patch = counted()
        source = """trait Read { fn get(self: ref Self) -> i32 }
type Cell { value: i32 }
impl Read for Cell { fn get(self: ref Self) -> i32 { return self.value } }
fn main() -> i32 {
    let cell = Cell { value: 4 }
    let first: ref dyn Read = dyn(Read, ref cell)
    let second: ref dyn Read = dyn(Read, ref cell)
    return Read.get(first) + Read.get(second)
}
"""
        with patch:
            checker, diagnostics = checked(source)
        self.assertEqual(diagnostics, [])
        self.assertIsInstance(checker.dyn_layouts, dyn_views._CheckedLayouts)
        self.assertEqual(calls, [("Read", "Cell", ("Read", "get"))])


class ProgramsWithoutViewsTests(unittest.TestCase):
    def test_no_view_module_is_loaded_or_view_state_created(self):
        script = """
import sys
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import lower
_, _, checker, diagnostics = compile_source('''type Point { x: i32, y: i32 }
trait Area { fn area(self: ref Self) -> i32 }
impl Area for Point { fn area(self: ref Self) -> i32 { return self.x * self.y } }
fn main() -> i32 {
    let p = Point { x: 2, y: 3 }
    return Area.area(ref p)
}
''')
assert diagnostics == [], diagnostics
checker.include_tests = False
lower(checker)
loaded = sorted(name for name in sys.modules if 'dyn_views' in name or 'dyn_lowering' in name or '_borrowed_dispatch' in name)
print(loaded, hasattr(checker, 'dyn_layouts'), checker.dyn_views)
"""
        done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "[] False {}")


if __name__ == "__main__":
    unittest.main()
