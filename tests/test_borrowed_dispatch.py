"""Private borrowed dispatch layout and execution. No public dyn syntax."""
from copy import copy
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend._borrowed_dispatch import _Layouts
from crank_lang.frontend.frontend import Fault, Ty, compile_source
from crank_lang.interpreter.runtime import EnumValue, Result
from tools.checks.borrowed_dispatch_probe import (
    _DispatchVM, _Place, _bind_record_slots, _record_adapters, _scalar_adapters,
)
from tools.checks.conformance import checked
from tools.checks.fuzz_differential import execute, execute_checked
from tools.profiling.wasm_instruction_profile import run_main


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


ARGUMENTS = """
trait Left { fn adjust(self: ref Self, amount: i32) -> i32 }
trait Right { fn adjust(self: ref Self, amount: i32) -> i32 }
trait Scale: Left + Right {
    fn apply(self: mut Self, delta: i32, twice: bool)
    fn narrow(self: ref Self, n: u8) -> u8 { return n }
    fn rounded(self: ref Self, x: f32) -> f64 { return x as f64 }
}
type Item { value: i32 }
impl Left for Item { fn adjust(self: ref Self, amount: i32) -> i32 { return self.value + amount } }
impl Right for Item { fn adjust(self: ref Self, amount: i32) -> i32 { return self.value - amount } }
impl Scale for Item {
    fn apply(self: mut Self, delta: i32, twice: bool) {
        self.value += delta
        if twice { self.value += delta }
    }
}
"""


RECORD = """
type Meter { total: i32, hits: u32 }
trait Track {
    fn add(self: mut Self, delta: i32) -> i32
    fn count(self: ref Self) -> u32
    fn reset(self: mut Self)
}
impl Track for Meter {
    fn add(self: mut Self, delta: i32) -> i32 {
        self.total += delta
        self.hits += 1
        return self.total - self.hits as i32
    }
    fn count(self: ref Self) -> u32 { return self.hits }
    fn reset(self: mut Self) { self.total = 0 self.hits = 0 }
}
"""


class BorrowedDispatchTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source + "\nfn main() {}")
        self.assertEqual(diagnostics, [])
        return checker

    def setUp(self):
        checker = self.checked(PROGRAM)
        self.layouts = _Layouts(checker)
        self.single = self.layouts.table("Counter", Ty("Single"))
        self.double = self.layouts.table("Counter", Ty("Double"))
        self.vm = _DispatchVM(self.single, self.double)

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

    def test_only_selected_tables_supply_lowered_targets(self):
        vm = _DispatchVM(self.single)
        place = _Place(self.double.concrete, {"value": 7})
        with place.borrow(self.double, mutable=True) as view:
            with self.assertRaisesRegex(ValueError, "not lowered"):
                view.call(vm, "Counter", "step")
        self.assertEqual(place.cell.get(), {"value": 7})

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

    def test_qualified_scalar_calls_and_defaults(self):
        checker = self.checked(ARGUMENTS)
        table = _Layouts(checker).table("Scale", Ty("Item"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"value": 7})
        self.assertEqual([table.index(parent, "adjust", mutable=False)
                          for parent in ("Left", "Right")], [0, 1])
        with place.borrow(table, mutable=False) as read:
            self.assertEqual(read.call(vm, "Left", "adjust", 3), 10)
            self.assertEqual(read.call(vm, "Right", "adjust", 3), 4)
            self.assertEqual(read.call(vm, "Scale", "narrow", 255), 255)
            self.assertEqual(read.call(vm, "Scale", "rounded", 16777217.0), 16777216.0)
            with self.assertRaisesRegex(ValueError, "mutable receiver"):
                read.call(vm, "Scale", "apply", 3, True)
        with place.borrow(table, mutable=True) as write:
            write.call(vm, "Scale", "apply", 3, True)
            write.call(vm, "Scale", "apply", -1, False)
            self.assertEqual(write.call(vm, "Left", "adjust", 2), 14)
        self.assertEqual(place.cell.get(), {"value": 12})

    def test_typed_failures_and_nested_success_results(self):
        checker = self.checked("""
error Input { Negative }
error Limit { Full }
error Write { include Limit, include Input }
fn checked(delta: i32) -> Input!i32 {
    if delta < 0 { fail Input.Negative }
    return delta
}
trait Writer {
    fn push(self: mut Self, delta: i32) -> Write!i32
    fn validate(self: ref Self, delta: i32) -> Write!void { let n = try checked(delta) }
    fn nested(self: ref Self, delta: i32) -> Write!Input!i32 {
        return checked(delta)
    }
}
type Item { value: i32 }
impl Writer for Item {
    fn push(self: mut Self, delta: i32) -> Write!i32 {
        let n = try checked(delta)
        if n > 10 - self.value { fail Write.Full }
        self.value += n
        return self.value
    }
}
""")
        table = _Layouts(checker).table("Writer", Ty("Item"))
        vm = _DispatchVM(table)
        with self.assertRaisesRegex(ValueError, "both state and payload"):
            _scalar_adapters(table)
        place = _Place(table.concrete, {"value": 3})
        # Propagation remaps Input.Negative (1) into Write.Negative (2).
        negative = Result(error=EnumValue(2))
        full = Result(error=EnumValue(1))
        with place.borrow(table, mutable=False) as read:
            self.assertEqual(read.call(vm, "Writer", "validate", 0), Result())
            self.assertEqual(read.call(vm, "Writer", "validate", -1), negative)
            self.assertEqual(read.call(vm, "Writer", "nested", -1), Result(Result(error=EnumValue(1))))
            self.assertEqual(read.call(vm, "Writer", "nested", 2), Result(Result(2)))
        with place.borrow(table, mutable=True) as write:
            self.assertEqual(write.call(vm, "Writer", "push", -1), negative)
            self.assertEqual(write.call(vm, "Writer", "push", 8), full)
            self.assertEqual(write.call(vm, "Writer", "push", 7), Result(10))
        self.assertEqual(place.cell.get(), {"value": 10})

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_typed_indirect_results_and_mutation_on_failure(self):
        source = """
error Input { Negative }
error Limit { Full }
error Write { include Limit, include Input }
fn checked(delta: i32) -> Input!i32 {
    if delta < 0 { fail Input.Negative }
    return delta
}
trait Writer {
    fn push(self: mut Self, delta: i32) -> Write!void
    fn read(self: ref Self, offset: i32) -> Write!i32
    fn high(self: ref Self, n: u32) -> Write!u32 { return n }
    fn validate(self: ref Self, delta: i32) -> Write!void { let n = try checked(delta) }
}
type Item { value: i32 }
impl Writer for Item {
    fn push(self: mut Self, delta: i32) -> Write!void {
        self.value += 1
        let n = try checked(delta)
        if n > 10 { fail Write.Full }
        self.value += n
    }
    fn read(self: ref Self, offset: i32) -> Write!i32 {
        return self.value + try checked(offset)
    }
}
"""
        checker = self.checked(source)
        table = _Layouts(checker).table("Writer", Ty("Item"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"value": -20})
        expected = []

        def observe(result):
            if result.error is not None:
                expected.append(vm.format(result.error, Ty("Write")))
            elif result.value is not None:
                expected.append(str(result.value))

        with place.borrow(table, mutable=True) as view:
            for delta in (-1, 11, 2):
                observe(view.call(vm, "Writer", "push", delta))
                expected.append(str(place.cell.get()["value"]))
                observe(view.call(vm, "Writer", "read", delta))
            for delta in (-1, 1):
                observe(view.call(vm, "Writer", "validate", delta))
            observe(view.call(vm, "Writer", "high", 4294967295))
        output = ("\n".join(expected) + " 0\n").encode()
        source += _scalar_adapters(table) + f"""
fn run(table: ref Dispatch, x: mut i32, delta: i32) {{
    dispatch{table.index("Writer", "push", mutable=True)}(ref table, mut x, delta) catch |err| {{ print(error_name(err)) }}
    print(x)
    let n = dispatch{table.index("Writer", "read", mutable=False)}(ref table, ref x, delta) catch |err| {{
        print(error_name(err))
        return
    }}
    print(n)
}}
fn main() {{
    let table = makeItem()
    mut x: i32 = -20
    run(ref table, mut x, -1)
    run(ref table, mut x, 11)
    run(ref table, mut x, 2)
    dispatch{table.index("Writer", "validate", mutable=False)}(ref table, ref x, -1) catch |err| {{ print(error_name(err)) }}
    dispatch{table.index("Writer", "validate", mutable=False)}(ref table, ref x, 1) catch |err| {{ print(error_name(err)) }}
    let high = dispatch{table.index("Writer", "high", mutable=False)}(ref table, ref x, 4294967295) catch 0
    print(high, live_allocations())
}}
"""
        self.assert_dispatch_output(source, output, 9)

    def test_bad_arguments_are_refused_before_mutation(self):
        checker = self.checked(ARGUMENTS)
        table = _Layouts(checker).table("Scale", Ty("Item"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"value": 7})
        with place.borrow(table, mutable=True) as write:
            for args, reason in [((1,), "expected 2 arguments"), ((1, True, 2), "expected 2 arguments"),
                                 ((True, True), "expected i32"), ((1, 1), "expected bool"),
                                 ((1 << 31, True), "expected i32"), ((place.cell, False), "expected i32")]:
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, reason):
                    write.call(vm, "Scale", "apply", *args)
            for value in (-1, 256, 1.0, False):
                with self.assertRaisesRegex(ValueError, "expected u8"):
                    write.call(vm, "Scale", "narrow", value)
            with self.assertRaisesRegex(ValueError, "expected f32"):
                write.call(vm, "Scale", "rounded", 1)
            foreign = _Layouts(self.checked(ARGUMENTS)).table("Scale", Ty("Item"))
            with self.assertRaisesRegex(ValueError, "another checked program"):
                write.call(_DispatchVM(foreign), "Scale", "apply", 1, True)
            with self.assertRaisesRegex(ValueError, "another checked program"):
                _DispatchVM(table, foreign)
            self.assertEqual(place.cell.get(), {"value": 7})
        with self.assertRaisesRegex(ValueError, "expired"):
            write.call(vm, "Scale", "apply", 1, True)

    def test_slot_target_and_signature_must_match(self):
        checker = self.checked(ARGUMENTS)
        table = _Layouts(checker).table("Scale", Ty("Item"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"value": 7})
        left, right, *_ = table.slots
        wrong = replace(table, slots=(replace(left, function=right.function),))
        with place.borrow(wrong, mutable=False) as read:
            with self.assertRaisesRegex(ValueError, "wrong slot target"):
                read.call(vm, "Left", "adjust", 1)
        checker.functions[left.function].attrs["params"][1].attrs["readonly"] = True
        with place.borrow(table, mutable=False) as read:
            with self.assertRaisesRegex(ValueError, "signature mismatch"):
                read.call(vm, "Left", "adjust", 1)

    def test_sibling_method_cannot_be_injected_into_a_parent_table(self):
        left = self.layouts.table("Left", self.single.concrete)
        right = self.single.slots[self.single.index("Right", "offset", mutable=False)]
        wrong = replace(left, slots=(*left.slots, right))
        with _Place(left.concrete, {"value": 7}).borrow(wrong, mutable=False) as read:
            with self.assertRaisesRegex(ValueError, "outside borrowed trait"):
                read.call(self.vm, "Right", "offset")

    def test_default_cannot_replace_an_explicit_override(self):
        checker = self.checked("""
trait Update { fn step(self: mut Self) { } }
type Item { value: i32 }
impl Update for Item { fn step(self: mut Self) { self.value += 1 } }
""")
        table = _Layouts(checker).table("Update", Ty("Item"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"value": 7})
        slot, = table.slots
        default = checker.trait_dispatch[slot.method]
        stale = replace(slot, function=default.value, bindings=(("Self", table.concrete),))
        with place.borrow(replace(table, slots=(stale,)), mutable=True) as write:
            with self.assertRaisesRegex(ValueError, "wrong slot target"):
                write.call(vm, "Update", "step")
        with place.borrow(table, mutable=True) as write:
            write.call(vm, "Update", "step")
        self.assertEqual(place.cell.get(), {"value": 8})

    def test_secondary_loans_and_aggregate_values_are_outside_the_probe(self):
        checker = self.checked("""
type Item { value: i32 }
error Failed { Empty }
trait Other {
    fn read(self: ref Self, n: ref i32) -> i32 { return n }
    fn change(self: ref Self, n: mut i32) { n += 1 }
    fn take(self: ref Self, n: Item) -> i32 { return n.value }
    fn consume(self: ref Self, data: Buffer(u8)) {}
    fn produce(self: ref Self) -> Item { return Item { value: 1 } }
    fn attempt(self: ref Self) -> Failed!Item { return Item { value: 1 } }
}
impl Other for Item {}
""")
        table = _Layouts(checker).table("Other", Ty("Item"))
        vm = _DispatchVM(table)
        with _Place(table.concrete, {"value": 7}).borrow(table, mutable=False) as read:
            for method in ("read", "change", "take", "consume"):
                with self.subTest(method=method), self.assertRaisesRegex(ValueError, "by-value scalar"):
                    read.call(vm, "Other", method, 1)
            for method in ("produce", "attempt"):
                with self.subTest(method=method), self.assertRaisesRegex(ValueError, "scalar or void"):
                    read.call(vm, "Other", method)

    def test_overlap_expiry_and_read_only(self):
        place = _Place(Ty("Single"), {"value": 7})
        with self.assertRaisesRegex(ValueError, "mutable must be a bool"):
            with place.borrow(self.single, mutable="false"):
                self.fail()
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

    def test_nested_receiver_loans_compare_field_paths(self):
        checker = self.checked(PROGRAM + """
type Pair { first: Single, second: Single }
type Box { pair: Pair }
impl Read for Pair { fn get(self: ref Self) -> i32 { return self.first.value + self.second.value } }
impl Read for Box { fn get(self: ref Self) -> i32 { return Read.get(ref self.pair) } }
""")
        layouts = _Layouts(checker)
        root = layouts.table("Read", Ty("Box"))
        pair = layouts.table("Read", Ty("Pair"))
        item = layouts.table("Counter", Ty("Single"))
        vm = _DispatchVM(root, pair, item)
        first, second = ("pair", "first"), ("pair", "second")
        seed = {"value": 7}
        place = _Place(root.concrete, {"pair": {"first": seed, "second": seed}})
        with place.borrow(item, mutable=True, path=first) as a:
            for table, path in [(root, ()), (pair, ("pair",)), (item, first)]:
                for mode in (False, True):
                    with self.subTest(path=path, mode=mode), self.assertRaisesRegex(ValueError, "overlapping"):
                        with place.borrow(table, mutable=mode, path=path):
                            self.fail()
            with place.borrow(item, mutable=True, path=second) as b:
                a.call(vm, "Counter", "step")
                self.assertEqual(b.call(vm, "Read", "get"), 7)
                b.call(vm, "Counter", "step")
            with place.borrow(item, mutable=False, path=second) as read:
                self.assertEqual(read.call(vm, "Read", "get"), 8)
            with self.assertRaisesRegex(ValueError, "expired"):
                b.call(vm, "Counter", "step")
        with place.borrow(root, mutable=False) as whole, place.borrow(pair, mutable=False, path=("pair",)) as part:
            self.assertEqual(whole.call(vm, "Read", "get"), 16)
            self.assertEqual(part.call(vm, "Read", "get"), 16)
            with self.assertRaisesRegex(ValueError, "overlapping"):
                with place.borrow(item, mutable=True, path=first):
                    self.fail()

    def test_field_loans_validate_the_declared_type_and_release_on_error(self):
        source = PROGRAM + "type Pair { first: Single, second: Double }"
        checker = self.checked(source)
        layouts = _Layouts(checker)
        table = layouts.table("Counter", Ty("Single"))
        place = _Place(Ty("Pair"), {"first": {"value": 7}, "second": {"value": 8}})
        for path in (("absent",), ("second",), ("first", "value"), ("first", 0), ["first"]):
            with self.subTest(path=path), self.assertRaises(ValueError):
                with place.borrow(table, mutable=True, path=path):
                    self.fail()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with place.borrow(table, mutable=True, path=("first",)) as old:
                raise RuntimeError("abort")
        foreign = _Layouts(self.checked(source))
        with place.borrow(table, mutable=True, path=("first",)) as fresh:
            with self.assertRaisesRegex(ValueError, "another checked program"):
                with place.borrow(foreign.table("Counter", Ty("Double")), mutable=True, path=("second",)):
                    self.fail()
            vm = _DispatchVM(table)
            with self.assertRaisesRegex(ValueError, "expired"):
                old.call(vm, "Counter", "step")
            fresh.call(vm, "Counter", "step")
        self.assertEqual(place.cell.get()["first"]["value"], 8)

    def test_indexed_receiver_loans_match_static_field_path_rules(self):
        source = PROGRAM + """
type Pair { first: Single, second: Single }
type Rack { items: [2]Pair, spare: [1]Single }
fn bump(a: mut Single, b: mut Single) { a.value += 1 b.value += 1 }
"""
        checker = self.checked(source)
        table = _Layouts(checker).table("Counter", Ty("Single"))
        vm = _DispatchVM(table)
        seed = {"value": 7}
        pair = {"first": seed, "second": seed}
        place = _Place(Ty("Rack"), {"items": [pair, pair], "spare": [seed]})
        first = ("items", 0, "first")
        with place.borrow(table, mutable=True, path=first) as writer:
            for field, path, conflict in [
                ("items[0].second", ("items", 0, "second"), True),
                ("items[1].first", ("items", 1, "first"), True),
                ("items[1].second", ("items", 1, "second"), True),
                ("spare[0]", ("spare", 0), False),
            ]:
                with self.subTest(field=field):
                    call = f"fn both(r: mut Rack) {{ bump(mut r.items[0].first, mut r.{field}) }}"
                    _, _, _, diagnostics = compile_source(source + call + "\nfn main() {}")
                    self.assertEqual([d.code for d in diagnostics], ["E112"] if conflict else [])
                    if conflict:
                        for mode in (False, True):
                            with self.assertRaisesRegex(ValueError, "overlapping"):
                                with place.borrow(table, mutable=mode, path=path):
                                    self.fail()
                    else:
                        with place.borrow(table, mutable=True, path=path) as sibling:
                            writer.call(vm, "Counter", "step")
                            self.assertEqual(sibling.call(vm, "Read", "get"), 7)
                            sibling.call(vm, "Counter", "step")
        with place.borrow(table, mutable=False, path=first) as a:
            with place.borrow(table, mutable=False, path=("items", 1, "first")) as b:
                self.assertEqual(a.call(vm, "Read", "get"), 8)
                self.assertEqual(b.call(vm, "Read", "get"), 7)
        self.assertEqual(place.cell.get()["spare"][0]["value"], 8)

    def test_nested_array_receiver_bounds_storage_and_expiry(self):
        row = Ty("array", Ty("Single"), 2)
        matrix = Ty("array", row, 2)
        values = [{"value": 4}, {"value": 9}]
        place = _Place(matrix, [values, values])
        for path in [(-1, 0), (0, -1), (2, 0), (1, 2), (True, 0), (0, 1.0), ("0", 1), (0,)]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                with place.borrow(self.single, mutable=True, path=path):
                    self.fail()
        for malformed in [values[:1], values + values, {"value": 4}]:
            with self.subTest(storage=malformed), self.assertRaisesRegex(ValueError, "array storage"):
                with _Place(row, malformed).borrow(self.single, mutable=True, path=(0,)):
                    self.fail()
        with self.assertRaisesRegex(ValueError, "record storage"):
            with _Place(row, [values, values]).borrow(self.single, mutable=True, path=(0,)):
                self.fail()
        with place.borrow(self.single, mutable=False, path=(0, 0)) as read:
            with self.assertRaisesRegex(ValueError, "overlapping"):
                with place.borrow(self.single, mutable=True, path=(1, 1)):
                    self.fail()
        with place.borrow(self.single, mutable=True, path=(1, 1)) as writer:
            with self.assertRaisesRegex(ValueError, "expired"):
                read.call(self.vm, "Read", "get")
            writer.call(self.vm, "Counter", "step")
        self.assertEqual(place.cell.get()[1][1]["value"], 10)
        self.assertEqual(place.cell.get()[0][1]["value"], 9)

    def test_subslice_receivers_match_checked_argument_ranges(self):
        source = PROGRAM + """
fn bump(a: mut []Single, b: mut []Single) {
    Counter.step(mut a[0])
    Counter.step(mut b[0])
}
"""
        place = _Place(Ty("array", Ty("Single"), 4), [{"value": i} for i in range(4)])
        with place.borrow(self.single, mutable=True, span=(0, 2), path=(0,)) as first:
            for start, end, conflict in [(1, 3, True), (0, 1, True), (2, 4, False), (3, 4, False)]:
                with self.subTest(start=start, end=end):
                    call = f"fn both(r: mut [4]Single) {{ bump(mut r[0..2], mut r[{start}..{end}]) }}"
                    _, _, _, diagnostics = compile_source(source + call + "\nfn main() {}")
                    self.assertEqual([d.code for d in diagnostics], ["E112"] if conflict else [])
                    if conflict:
                        # Even distinct receiver indices cannot split overlapping arguments.
                        with self.assertRaisesRegex(ValueError, "overlapping"):
                            with place.borrow(self.single, mutable=True, span=(start, end), path=(0,)):
                                self.fail()
                    else:
                        with place.borrow(self.single, mutable=True, span=(start, end), path=(0,)) as other:
                            first.call(self.vm, "Counter", "step")
                            other.call(self.vm, "Counter", "step")
            with self.assertRaisesRegex(ValueError, "overlapping"):
                with place.borrow(self.single, mutable=False, path=(3,)):
                    self.fail()
        self.assertEqual([v["value"] for v in place.cell.get()], [2, 1, 3, 4])

    def test_only_the_outer_array_can_be_split_by_subslice(self):
        row = Ty("array", Ty("Single"), 2)
        values = [{"value": 4}, {"value": 9}]
        place = _Place(Ty("array", row, 2), [values, values])
        with place.borrow(self.single, mutable=True, span=(1, 2), path=(0, 0)) as writer:
            writer.call(self.vm, "Counter", "step")
            with place.borrow(self.single, mutable=False, span=(0, 1), path=(0, 1)) as sibling:
                self.assertEqual(sibling.call(self.vm, "Read", "get"), 9)
                with self.assertRaisesRegex(ValueError, "overlapping"):
                    with place.borrow(self.single, mutable=True, span=(0, 1), path=(0, 0)):
                        self.fail()
        self.assertEqual(place.cell.get()[1], [{"value": 5}, {"value": 9}])
        with self.assertRaisesRegex(ValueError, "indexed array root"):
            with _Place(Ty("Single"), {"value": 5}).borrow(self.single, mutable=True, span=(0, 1), path=(0,)):
                self.fail()

    def test_subslice_bounds_shared_aliases_and_expiry(self):
        place = _Place(Ty("array", Ty("Single"), 4), [{"value": i} for i in range(4)])
        for span in [(-1, 2), (1, 5), (3, 2), (True, 2), (1,), [1, 3], (1, 2.0)]:
            with self.subTest(span=span), self.assertRaises(ValueError):
                with place.borrow(self.single, mutable=True, span=span, path=(0,)):
                    self.fail()
        for span, path in [((1, 3), (2,)), ((1, 3), (-1,)), ((1, 1), (0,)), ((1, 2), ())]:
            with self.subTest(span=span, path=path), self.assertRaises(ValueError):
                with place.borrow(self.single, mutable=True, span=span, path=path):
                    self.fail()
        with place.borrow(self.single, mutable=False, span=(1, 4), path=(1,)) as read:
            with place.borrow(self.single, mutable=False, span=(2, 3), path=(0,)) as alias:
                self.assertEqual(read.call(self.vm, "Read", "get"), 2)
                self.assertEqual(alias.call(self.vm, "Read", "get"), 2)
            with self.assertRaisesRegex(ValueError, "overlapping"):
                with place.borrow(self.single, mutable=True, span=(3, 4), path=(0,)):
                    self.fail()
            with place.borrow(self.single, mutable=True, span=(0, 1), path=(0,)) as before:
                before.call(self.vm, "Counter", "step")
        with place.borrow(self.single, mutable=True, path=(2,)) as writer:
            with self.assertRaisesRegex(ValueError, "expired"):
                read.call(self.vm, "Read", "get")
            writer.call(self.vm, "Counter", "step")
        self.assertEqual([v["value"] for v in place.cell.get()], [1, 1, 3, 3])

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
trait Read { fn get(self: ref Self, offset: i32) -> i32 }
type Box(comptime T: Type) { value: T, count: i32 }
impl(comptime T: Type) Read for Box(T) {
    fn get(self: ref Self, offset: i32) -> i32 { return self.count + offset }
}
""")
        ty = Ty("Box", args=(Ty("u8"),))
        table = _Layouts(checker).table("Read", ty)
        self.assertEqual(dict(table.slots[0].bindings), {"T": Ty("u8")})
        place = _Place(ty, {"value": 2, "count": 9})
        with place.borrow(table, mutable=False) as read:
            self.assertEqual(read.call(_DispatchVM(table), "Read", "get", 2), 11)
        slot, = table.slots
        duplicate = replace(slot, bindings=slot.bindings * 2)
        with place.borrow(replace(table, slots=(duplicate,)), mutable=False) as read:
            with self.assertRaisesRegex(ValueError, "signature mismatch"):
                read.call(_DispatchVM(table), "Read", "get", 2)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_indirect_slots_on_every_backend(self):
        source = PROGRAM + _scalar_adapters(self.single, self.double)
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

    def test_adapter_rejects_mismatched_and_lossy_tables(self):
        self.assertEqual(_scalar_adapters(self.single, self.single), _scalar_adapters(self.single))
        swapped = replace(self.single, slots=self.single.slots[::-1])
        with self.assertRaisesRegex(ValueError, "invalid dispatch layout"):
            _scalar_adapters(swapped)
        with self.assertRaisesRegex(ValueError, "one checked trait"):
            _scalar_adapters(self.single, self.layouts.table("Read", Ty("Double")))
        checker = self.checked("""
trait Update { fn step(self: mut Self) -> i32 }
type Item { value: i32 }
impl Update for Item {
    fn step(self: mut Self) -> i32 { self.value += 1 return self.value }
}
""")
        with self.assertRaisesRegex(ValueError, "both state and a result"):
            _scalar_adapters(_Layouts(checker).table("Update", Ty("Item")))
        for payload in ("u64", "Failed!i32"):
            checker = self.checked(f"""
error Failed {{ Empty }}
trait Read {{ fn get(self: ref Self) -> Failed!{payload} }}
type Item {{ value: i32 }}
impl Read for Item {{ fn get(self: ref Self) -> Failed!{payload} {{ fail Failed.Empty }} }}
""")
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "32-bit integer"):
                _scalar_adapters(_Layouts(checker).table("Read", Ty("Item")))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_mixed_indirect_signatures_match_dispatch_vm(self):
        source = ARGUMENTS + """
type Other { count: i32 }
impl Left for Other { fn adjust(self: ref Self, amount: i32) -> i32 { return self.count - amount } }
impl Right for Other { fn adjust(self: ref Self, amount: i32) -> i32 { return self.count + amount } }
impl Scale for Other {
    fn apply(self: mut Self, delta: i32, twice: bool) {
        self.count -= delta
        if twice { self.count -= delta }
    }
    fn narrow(self: ref Self, n: u8) -> u8 { return n - 1 }
}
"""
        layouts = _Layouts(self.checked(source))
        first = layouts.table("Scale", Ty("Item"))
        second = layouts.table("Scale", Ty("Other"))
        vm = _DispatchVM(first, second)
        expected = []
        for table, field, twice in [(first, "value", True), (second, "count", False)]:
            place = _Place(table.concrete, {field: 7})
            with place.borrow(table, mutable=True) as view:
                view.call(vm, "Scale", "apply", 3, twice)
                values = (place.cell.get()[field], view.call(vm, "Left", "adjust", 4),
                          view.call(vm, "Right", "adjust", 4), view.call(vm, "Scale", "narrow", 255),
                          int(view.call(vm, "Scale", "rounded", 16777217.0)))
                expected.append(" ".join(map(str, values)))
        output = ("\n".join(expected) + "\n0\n").encode()
        source += _scalar_adapters(first, second)
        source += f"""
fn run(table: ref Dispatch, twice: bool) {{
    let apply = table.slot{first.index("Scale", "apply", mutable=True)}
    let left = table.slot{first.index("Left", "adjust", mutable=False)}
    let right = table.slot{first.index("Right", "adjust", mutable=False)}
    let narrow = table.slot{first.index("Scale", "narrow", mutable=False)}
    let rounded = table.slot{first.index("Scale", "rounded", mutable=False)}
    let value = apply(7, 3, twice)
    print(value, left(value, 4), right(value, 4), narrow(value, 255), rounded(value, 16777217.0) as i32)
}}
fn main() {{
    let choices = [2]Dispatch {{ makeItem(), makeOther() }}
    for i in 0..2 {{ run(ref choices[i], i == 0) }}
    print(live_allocations())
}}
"""
        self.assert_dispatch_output(source, output, 2 * len(first.slots))

    def test_record_receiver_loans_checked_before_erasure(self):
        table = _Layouts(self.checked(RECORD)).table("Track", Ty("Meter"))
        source = 'import "base:ptr"\n' + RECORD + _record_adapters(table)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            for code, invalid in [
                ("E110", "fn bad(x: ref Meter, t: ref Dispatch) { dispatch2(ref t, mut x) }"),
                ("E112", "fn bad(x: mut Buffer(Meter), t: ref Dispatch) { "
                         "let n = dispatch0(ref t, mut x[0], dispatch0(ref t, mut x[0], 1)) }"),
            ]:
                path.write_text(source + invalid + "\nfn main() {}")
                with self.subTest(code=code), self.assertRaises(Fault) as caught:
                    checked(path)
                self.assertEqual(caught.exception.diagnostic.code, code)
            path.write_text(source + "fn main() {}")
            ir = checked(path)
        # A late mismatch must leave the entire table unbound.
        ir.functions["thunk2"].attrs["params"][0].attrs["type"] = Ty("i32")
        with self.assertRaisesRegex(ValueError, "incompatible lowered dispatch slot"):
            _bind_record_slots(ir)
        fields = ir.functions["makeDispatch"].children[0].children[0].attrs["fields"]
        self.assertEqual(fields["slot0"].value, "unbound0")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_indirect_record_receivers_write_back_live_fields(self):
        table = _Layouts(self.checked(RECORD)).table("Track", Ty("Meter"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"total": 7, "hits": 1})
        expected = []
        with place.borrow(table, mutable=True) as view:
            for delta in (5, -17):
                result = view.call(vm, "Track", "add", delta)
                count = view.call(vm, "Track", "count")
                expected.append(f"{result} {count} {place.cell.get()['total']}")
            view.call(vm, "Track", "reset")
            expected.append(f"{place.cell.get()['total']} {place.cell.get()['hits']} 0")
        source = 'import "base:ptr"\n' + RECORD + _record_adapters(table) + """
fn main() {
    let table = makeDispatch()
    mut x = Meter { total: 7, hits: 1 }
    let changes = [2]i32 { 5, -17 }
    for delta in changes {
        let result = dispatch0(ref table, mut x, delta)
        let count = dispatch1(ref table, ref x)
        print(result, count, x.total)
    }
    dispatch2(ref table, mut x)
    print(x.total, x.hits, live_allocations())
}
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            ir = checked(path)
            _bind_record_slots(ir)
            results = execute_checked(ir, path.parent, False)
            profile = run_main((path.parent / "direct/module.wasm").read_bytes())
        self.assert_dispatch_results(results, profile, ("\n".join(expected) + "\n").encode(), 5)

    def test_record_adapter_rejects_empty_or_nested_array_storage(self):
        for shape in ("[0]i32", "[3][2]i32"):
            checker = self.checked(f"""
type Item {{ data: {shape} }}
trait Inspect {{ fn size(self: ref Self) -> usize }}
impl Inspect for Item {{ fn size(self: ref Self) -> usize {{ return self.data.len }} }}
""")
            table = _Layouts(checker).table("Inspect", Ty("Item"))
            with self.subTest(shape=shape), self.assertRaisesRegex(ValueError, "nonempty fixed array"):
                _record_adapters(table)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_one_address_for_a_fixed_array_receiver(self):
        source = """
type History { entries: [3]i32 }
trait Window {
    fn push(self: mut Self, n: i32) -> i32
    fn sum(self: ref Self) -> i32
}
impl Window for History {
    fn push(self: mut Self, n: i32) -> i32 {
        let oldest = self.entries[0]
        self.entries[0] = self.entries[1]
        self.entries[1] = self.entries[2]
        self.entries[2] = n
        return oldest
    }
    fn sum(self: ref Self) -> i32 {
        return self.entries[0] + self.entries[1] + self.entries[2]
    }
}
"""
        table = _Layouts(self.checked(source)).table("Window", Ty("History"))
        vm = _DispatchVM(table)
        place = _Place(table.concrete, {"entries": [1, 2, 3]})
        expected = []
        with place.borrow(table, mutable=True) as view:
            for n in (-5, 7, 11, 13):
                oldest = view.call(vm, "Window", "push", n)
                total = view.call(vm, "Window", "sum")
                expected.append(f"{oldest} {total} {place.cell.get()['entries']}")
        source = 'import "base:ptr"\n' + source + _record_adapters(table) + """
fn main() {
    let table = makeDispatch()
    mut x = History { entries: [3]i32 { 1, 2, 3 } }
    let changes = [4]i32 { -5, 7, 11, 13 }
    for n in changes {
        let oldest = dispatch0(ref table, mut x, n)
        let total = dispatch1(ref table, ref x)
        print(oldest, total, x.entries)
    }
    print(live_allocations())
}
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            ir = checked(path)
            _bind_record_slots(ir)
            for name, signature in [("thunk0", ["usize", "i32"]), ("thunk1", ["usize"])]:
                params = ir.functions[name].attrs["params"]
                self.assertEqual([p.attrs["type"].name for p in params], signature)
            results = execute_checked(ir, path.parent, False)
            profile = run_main((path.parent / "direct/module.wasm").read_bytes())
        self.assert_dispatch_results(results, profile, ("\n".join(expected) + "\n0\n").encode(), 8)

    def assert_dispatch_output(self, source, output, calls):
        with tempfile.TemporaryDirectory() as directory:
            results = execute(source, directory)
            profile = run_main((Path(directory) / "direct/module.wasm").read_bytes())
        self.assert_dispatch_results(results, profile, output, calls)

    def assert_dispatch_results(self, results, profile, output, calls):
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        for backend, result in results.items():
            with self.subTest(backend=backend):
                self.assertEqual(result, {"status": "exit:0", "output": output})
        self.assertEqual(profile["stdout"], output)
        # The profiler records direct calls by callee. The remaining calls
        # are the executed call_indirect instructions.
        indirect = sum(f["classes"]["call"] - sum(f["callees"].values()) for f in profile["functions"].values())
        self.assertEqual(indirect, calls)
