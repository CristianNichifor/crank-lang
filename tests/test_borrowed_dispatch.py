"""Private borrowed dispatch layout and execution. No public dyn syntax."""
from copy import copy
import shutil
import tempfile
import unittest

from crank_lang.frontend._borrowed_dispatch import _Layouts
from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.borrowed_dispatch_probe import _Place
from tools.checks.fuzz_differential import execute


PROGRAM = """
trait Counter: Left + Right {
    fn step(self: mut Self)
    fn limit(self: ref Self) -> i32 { return 100 }
}
trait Right: Read { fn offset(self: ref Self) -> i32 }
trait Left: Read { fn offset(self: ref Self) -> i32 }
trait Read { fn get(self: ref Self) -> i32 }
type Single { value: i32 }
type Double { value: i32 }
impl Read for Single { fn get(self: ref Self) -> i32 { return self.value } }
impl Read for Double { fn get(self: ref Self) -> i32 { return self.value * 2 } }
impl Left for Single { fn offset(self: ref Self) -> i32 { return 1 } }
impl Right for Single { fn offset(self: ref Self) -> i32 { return 2 } }
impl Left for Double { fn offset(self: ref Self) -> i32 { return 3 } }
impl Right for Double { fn offset(self: ref Self) -> i32 { return 4 } }
impl Counter for Single { fn step(self: mut Self) { self.value += 1 } }
impl Counter for Double { fn step(self: mut Self) { self.value += 2 } }
"""


class BorrowedDispatchTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source + "\nfn main() {}")
        self.assertEqual(diagnostics, [])
        return checker

    def setUp(self):
        checker = self.checked(PROGRAM)
        self.layouts = _Layouts(checker)
        self.vm = Interpreter(checker)
        self.single = self.layouts.table("Counter", Ty("Single"))
        self.double = self.layouts.table("Counter", Ty("Double"))

    def test_parent_order_diamond_and_modes(self):
        table = self.single
        self.assertIs(table, self.layouts.table("Counter", Ty("Single")))
        self.assertIsNot(table, self.double)
        self.assertEqual([s.method for s in table.slots], [
            ("Read", "get"), ("Left", "offset"), ("Right", "offset"),
            ("Counter", "step"), ("Counter", "limit")])
        self.assertEqual(table.index("Counter", "limit", mutable=False), 4)
        self.assertEqual(table.index("Counter", "limit", mutable=True), 4)
        with self.assertRaisesRegex(ValueError, "outside"):
            table.index("Counter", "get", mutable=True)

    def test_calls_update_the_original_place_and_defaults(self):
        for table, offsets, result in [(self.single, (1, 2), 8), (self.double, (3, 4), 18)]:
            place = _Place(table.concrete, {"value": 7})
            with place.borrow(table, mutable=True) as view:
                self.assertEqual(view.call(self.vm, "Counter", "limit"), 100)
                self.assertEqual(tuple(view.call(self.vm, parent, "offset")
                                       for parent in ("Left", "Right")), offsets)
                view.call(self.vm, "Counter", "step")
                self.assertEqual(view.call(self.vm, "Read", "get"), result)
            with place.borrow(table, mutable=False) as read:
                self.assertEqual(read.call(self.vm, "Read", "get"), result)

    def test_overlap_expiry_and_read_only(self):
        place = _Place(Ty("Single"), {"value": 7})
        with self.assertRaisesRegex(ValueError, "wrong receiver"):
            with place.borrow(self.double, mutable=False):
                self.fail()
        with place.borrow(self.single, mutable=False) as a, place.borrow(self.single, mutable=False) as b:
            shared = copy(a)
            self.assertEqual(shared.call(self.vm, "Read", "get"), b.call(self.vm, "Read", "get"))
            with self.assertRaisesRegex(ValueError, "mutable receiver"):
                a.call(self.vm, "Counter", "step")
            with self.assertRaisesRegex(ValueError, "overlapping"):
                with place.borrow(self.single, mutable=True):
                    self.fail()
        with place.borrow(self.single, mutable=True) as writer:
            with self.assertRaisesRegex(ValueError, "exclusive"):
                copy(writer)
            for mode in (False, True):
                with self.assertRaisesRegex(ValueError, "overlapping"):
                    with place.borrow(self.single, mutable=mode):
                        self.fail()
            with self.assertRaisesRegex(ValueError, "expired"):
                shared.call(self.vm, "Read", "get")

    def test_rejects_bad_views_and_accepts_markers(self):
        layouts = _Layouts(self.checked("""
trait Marker {}
trait Bad { fn clone(self: ref Self) -> Self }
type A { value: i32 }
impl Marker for A {}
"""))
        self.assertEqual(layouts.table("Marker", Ty("A")).slots, ())
        for name, reason in [("Bad", "object safe"), ("Unknown", "unknown trait"),
                             ("Marker", "missing implementation")]:
            with self.assertRaisesRegex(ValueError, reason):
                layouts.table(name, Ty("i32"))

    def test_generic_impl_bindings(self):
        checker = self.checked("""
trait Read { fn get(self: ref Self) -> i32 }
type Box(comptime T: Type) { value: T, count: i32 }
impl(comptime T: Type) Read for Box(T) {
    fn get(self: ref Self) -> i32 { return self.count }
}
""")
        ty = Ty("Box", args=(Ty("u8"),))
        table = _Layouts(checker).table("Read", ty)
        self.assertEqual(dict(table.slots[0].bindings), {"T": Ty("u8")})
        with _Place(ty, {"value": 2, "count": 9}).borrow(table, mutable=False) as read:
            self.assertEqual(read.call(Interpreter(checker), "Read", "get"), 9)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_indirect_slots_on_every_backend(self):
        # Ordinary Crank function values accept numeric arguments only. For
        # these one-i32 records, adapt each target to i32 -> i32. A mutating
        # thunk returns the updated state, and the caller writes it back.
        fields = ", ".join(f"slot{i}: fn(i32) -> i32" for i in range(len(self.single.slots)))
        source = PROGRAM + f"type Dispatch {{ {fields} }}\n"
        for table in (self.single, self.double):
            ty = table.concrete.name
            entries = []
            for index, slot in enumerate(table.slots):
                name = f"invoke{ty}{index}"
                entries.append(f"slot{index}: {name}")
                types = "".join(f"{bound}, " for _, bound in slot.bindings)
                source += f"fn {name}(x: i32) -> i32 {{\n"
                if slot.requires_mut:
                    source += f"    mut item = {ty} {{ value: x }}\n"
                    source += f"    {slot.function}({types}mut item)\n    return item.value\n"
                else:
                    source += f"    let item = {ty} {{ value: x }}\n"
                    source += f"    return {slot.function}({types}ref item)\n"
                source += "}\n"
            source += f"fn make{ty}() -> Dispatch {{ return Dispatch {{ {', '.join(entries)} }} }}\n"
        get = self.single.index("Read", "get", mutable=False)
        step = self.single.index("Counter", "step", mutable=True)
        limit = self.single.index("Counter", "limit", mutable=False)
        source += f"""
fn observe(table: ref Dispatch, x: ref i32) {{
    let read = table.slot{get}
    let ceiling = table.slot{limit}
    print(read(x), ceiling(x))
}}
fn advance(table: ref Dispatch, x: mut i32) {{
    let bump = table.slot{step}
    x = bump(x)
}}
fn main() {{
    let first = makeSingle()
    let second = makeDouble()
    mut x = 7
    observe(ref first, ref x)
    advance(ref first, mut x)
    observe(ref first, ref x)
    observe(ref second, ref x)
    advance(ref second, mut x)
    observe(ref second, ref x)
    print(x, live_allocations())
}}
"""
        with tempfile.TemporaryDirectory() as directory:
            results = execute(source, directory)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        for backend, result in results.items():
            with self.subTest(backend=backend):
                self.assertEqual(result, {"status": "exit:0", "output": b"7 100\n8 100\n16 100\n20 100\n10 0\n"})
