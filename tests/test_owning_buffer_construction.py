"""Independent contract checks for fixed-capacity construction of owning records."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from native_exports import native_calls
from crank_lang.backends.c.backend import build
from crank_lang.backends.shared.backend_cleanup import DestructionPlans, ForEachBuffer, ReleaseBuffer
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Fault, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, EnumValue, Interpreter, Result
from crank_lang.frontend.error_handlers import failure_code
from crank_lang.backends.direct_wasm.wasm_binary import Module
import test_direct_wasm as scalar


FIXTURES = Path(__file__).parent / 'pass'
ITEM = 'import "base:mem"\nerror Error { include mem.Error, include mem.PopError }\ntype Item { id: i32, bytes: Buffer(u8) }'


class OwningBufferTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct

    def compare_exports(self, checker, name, vectors):
        ir = lower(checker)
        vm = Interpreter(ir)
        fn = ir.functions[ir.exports[name]]
        parameter = fn.attrs['params'][0].value
        for n, value in vectors:
            self.assertEqual(vm.invoke(fn, {parameter: Cell(n)}), value)
            self.assertEqual(vm.live, 0)
        cases = [(name, [str(n)]) for n, _ in vectors]
        expected = [{'value': str(v)} for _, v in vectors]
        self.assertEqual(self.direct(checker, cases), expected)
        if scalar.CLANG:
            with tempfile.TemporaryDirectory() as temp:
                build(checker, temp, target='both')
                self.assertEqual(self.execute(Path(temp), cases), expected)
                for result, (_, value) in zip(native_calls(temp, cases), vectors, strict=True):
                    self.assertEqual(result, value)

    def test_partial_construction_and_moves_on_reused_instances(self):
        for fixture, name, vectors in [
            ('owning-buffer-construction.crk', 'rollback', [(4, 45), (0, 1), (3, 34), (1, 12)]),
            ('owning-buffer-transfer.crk', 'transfer', [(7, 91), (0, 3), (3, 304), (1, 102)]),
        ]:
            with self.subTest(fixture=fixture):
                checker = self.checked((FIXTURES / fixture).read_text())
                self.compare_exports(checker, name, vectors * 3)

    def test_exact_reserve_byte_limit_has_an_empty_prefix(self):
        # Item's sole field occupies 24 bytes on both targets. An empty prefix
        # makes the check independent of element initialization or page touching.
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            type Item { bytes: Buffer(u8) }
            fn reserve(n: usize) -> Error!i32 {
                mut heap = system_allocator()
                let b = try buffer.reserve(Item, mut heap, n)
                assert_equal(b.len, 0)
                return (live_allocations() + b.len) as i32
            }
            export extern "C" fn probe(n: usize) -> i32 {
                let result = reserve(n) catch -1
                assert_equal(live_allocations(), 0)
                return result
            }
        """)
        self.compare_exports(checker, 'probe', [
            (2796203, -1), (2796202, 1), (2**60, -1), (0, 0), (1, 1),
        ])

    def test_real_growth_failure_with_committed_prefix(self):
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            type Item { bytes: Buffer(u8) }
            fn offer(n: usize) -> Error!Item {
                mut heap = system_allocator()
                mut b = try buffer(u8, mut heap, n)
                b[0] = 17
                return Item {bytes: move b}
            }
            fn insert(rows: mut Buffer(Item), n: usize) -> Error!void {
                try buffer.push(mut rows, try offer(n))
                return
            }
            fn work(cap: usize, n: usize) -> Error!i32 {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(Item, mut heap, cap)
                try insert(mut rows, n)
                let result = insert(mut rows, n)
                let len = rows.len
                assert_equal(live_allocations(), 1 + len)
                assert_equal(rows[0].bytes[0], 17)
                if len == 1 { assert(result == oom()) }
                return len as i32
            }
            fn oom() -> Error!void { fail Error.OutOfMemory }
            export extern "C" fn probe(cap: usize, n: usize) -> i32 {
                let value = work(cap, n) catch -1
                assert_equal(live_allocations(), 0)
                return value
            }
        """)
        declare = Module.declare_memory

        def bounded(module, min_pages, max_pages=None, export=None):
            return declare(module, min_pages, 2, export)

        vectors = [(5000, 1, -1), (2, 48000, 1), (2, 8, 2)] * 4
        with patch.object(Module, 'declare_memory', bounded):
            actual = self.direct(checker, [('probe', [str(c), str(n)]) for c, n, _ in vectors])
        self.assertEqual(actual, [{'value': str(v)} for _, _, v in vectors])

    def test_grow_oom_requires_old_and_new_slabs_to_coexist(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct

        checker = self.checked("""
            import "base:mem"
      error Error { include mem.ArenaError, include mem.PopError }
      type Item { bytes: Buffer(u8) }
            fn oom() -> mem.Error!void { fail mem.Error.OutOfMemory }
            fn work() -> Error!i32 {
                mut heap = system_allocator()
                // Both slabs fit separately in the heap of a two-page guest.
                // With a 16-byte stride their combined size exceeds one page.
                mut rows = try buffer.reserve(Item, mut heap, 2000)
                mut bytes = try buffer(u8, mut heap, 1)
                bytes[0] = 37
                try buffer.push(mut rows, Item {bytes: move bytes})
                let failed = buffer.grow(mut rows, 2400)
                assert(failed == oom())
                assert_equal(rows.len, 1)
                assert_equal(live_allocations(), 2)
                try buffer.grow(mut rows, 2000)
                try buffer.push(mut rows, Item {bytes: try buffer(u8, mut heap, 0)})
                try buffer.pop(mut rows)
                let owned = try buffer.pop(mut rows)
                return owned.bytes[0] as i32
            }
            export extern "C" fn probe() -> i32 {
                let value = work() catch -1
                assert_equal(live_allocations(), 0)
                return value
            }
            fn fresh() -> Error!i32 {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(Item, mut heap, 0)
                try buffer.grow(mut rows, 2400)
                try buffer.push(mut rows, Item {bytes: try buffer(u8, mut heap, 0)})
                return rows.len as i32
            }
            export extern "C" fn recovery() -> i32 {
                let value = fresh() catch -1
                assert_equal(live_allocations(), 0)
                return value
            }
        """)
        ir = lower(checker)
        for engine in ('direct', 'clang'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as temp:
                if engine == 'direct':
                    build_direct(ir, temp, wasm_memory_pages=2)
                else:
                    build(ir, temp, target='wasm', optimize=True, wasm_memory_pages=2)
                # Prime a reusable large slab so that recovery after failure
                # does not depend on heap compaction or free-block coalescing.
                cases = [('recovery', []), ('probe', []), ('recovery', [])] * 3
                self.assertEqual(self.execute(Path(temp), cases),
                                 [{'value': str(v)} for v in [1, 37, 1] * 3])

    def test_pop_grow_mutation_and_type_restrictions(self):
        for name, argument in [('buffer.pop', ''), ('buffer.grow', ', 2')]:
            mutate = f'try {name}(mut rows{argument})'
            for params, body, expected in [
                ('rows:mut Buffer(Item)', f'try {name}(rows{argument})', 'E111'),
                ('rows:Buffer(Item)', mutate, 'E110'),
                ('rows:mut [2]i32', mutate, 'E122'),
                ('rows:mut Buffer(Item)', f'for row in rows {{ {mutate} }}', 'E172'),
            ]:
                with self.subTest(name=name, params=params, body=body):
                    self.assert_rejected(ITEM + f' fn check({params})->Error!void {{ {body} return }}',
                                         expected)
        # rows.len is a plain number, settled before the buffer grows.
        self.checked(ITEM + ' fn check(rows:mut Buffer(Item))->Error!void { try buffer.grow(mut rows,rows.len) return }')
        for capacity, code in [('shrink(mut rows)', 'E172'), ('2 as i32', 'E103')]:
            with self.subTest(capacity=capacity):
                self.assert_rejected(ITEM + ' fn shrink(rows:mut Buffer(Item))->usize { return rows.len }'
                                     ' fn check(rows:mut Buffer(Item))->Error!void {'
                                     f'try buffer.grow(mut rows,{capacity}) return }}', code)

    def test_grow_uses_padded_stride_at_byte_limit(self):
        checker = self.checked(ITEM + """
            fn grow(n: usize) -> Error!i32 {
                mut heap = system_allocator()
                mut items = try buffer.reserve(Item, mut heap, 0)
                try buffer.grow(mut items, n)
                try buffer.push(mut items, Item {id: 42, bytes: try buffer(u8, mut heap, 0)})
                return items[0].id
            }
            export extern "C" fn probe(n: usize) -> i32 {
                let value = grow(n) catch -1
                assert_equal(live_allocations(), 0)
                return value
            }
        """)
        # i32 + padding + Buffer(u8) gives a 32-byte stride on either target.
        capacity = (64 * 1024 * 1024) // 32
        self.compare_exports(checker, 'probe', [(capacity, 42), (capacity + 1, -1), (1, 42)])

    def test_interpreter_staging_failure_preserves_prefix_and_allows_retry(self):
        checker = self.checked(ITEM + """
            fn make() -> Error!Buffer(Item) {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(Item, mut heap, 2)
                try buffer.push(mut rows, Item {id: 1, bytes: try buffer(u8, mut heap, 1)})
                try buffer.push(mut rows, Item {id: 2, bytes: try buffer(u8, mut heap, 2)})
                return move rows
            }
            fn grow(rows: mut Buffer(Item)) -> Error!void { return try buffer.grow(mut rows, 4) }
            fn discard(rows: Buffer(Item)) {}
        """)
        vm = Interpreter(lower(checker))
        rows = vm.run('make').value
        originals = tuple(rows)
        class FailSecondRead(list):
            def __getitem__(self, index):
                if index == 1 and self.fail:
                    self.fail = False
                    raise MemoryError('staging second owner')
                return super().__getitem__(index)

        storage = FailSecondRead(rows.data)
        storage.fail = True
        rows.data = storage
        def grow():
            return vm.invoke(vm.checker.functions['grow'], {'rows': Cell(rows)})
        failed = failure_code(vm.checker.records, vm.checker.functions['grow'].attrs['return'], 'allocation failed')
        self.assertEqual(grow(), Result(error=EnumValue(failed)))
        self.assertFalse(storage.fail)
        self.assertIs(rows.data, storage)
        self.assertEqual((len(rows), len(rows.data), vm.live), (2, 2, 3))
        self.assertEqual(grow(), Result())
        self.assertIsNot(rows.data, storage)
        self.assertEqual((len(rows), len(rows.data), vm.live), (2, 4, 3))
        for index, owner in enumerate(originals):
            self.assertIs(rows[index], owner)
            self.assertFalse(owner['bytes'].released)
        vm.invoke(vm.checker.functions['discard'], {'rows': Cell(rows)})
        self.assertEqual(vm.live, 0)
        self.assertTrue(all(owner['bytes'].released for owner in originals))

    def test_generic_pop_grow_recheck_copyable_elements(self):
        for result, body in [('T', 'buffer.pop(mut rows)'),
                             ('void', 'buffer.grow(mut rows, 0)')]:
            source = (f'import "base:mem"\nerror Error {{ include mem.Error, include mem.PopError }}\nfn apply(comptime T:Type, rows:mut Buffer(T))->Error!{result} {{ return try {body} }}'
                      ' fn main()->Error!void { mut heap = system_allocator() mut rows=try buffer(i32,mut heap,1) try apply(i32,mut rows) return }')
            # Copyable specializations are admitted by the uniform descriptor.
            lower(self.checked(source))

    def test_capacity_layout_and_typed_cleanup(self):
        checker = self.checked(ITEM + ' fn main() {}')
        layouts = BackendLayouts(checker.records)
        plans = DestructionPlans(checker.records)
        owner = Ty('buffer', Ty('Item'))
        plain = Ty('buffer', Ty('u8'))
        for target in ('native64', 'wasm32'):
            layout = layouts.layout(owner, target)
            self.assertEqual((layout.size, layout.offset('data'), layout.offset('len'),
                              layout.offset('capacity')), (24, 0, 8, 16))
            other = layouts.layout(plain, target)
            self.assertEqual((other.size, other.offset('len'), other.offset('capacity')), (24, 8, 16))
            view = layouts.layout(Ty('slice', Ty('u8')), target)
            self.assertEqual((view.size, view.offset('len')), (16, 8))
            with self.assertRaises(KeyError):
                view.offset('capacity')
        self.assertEqual(plans.plan(owner).actions,
                         (ForEachBuffer(plans.plan(Ty('Item'))), ReleaseBuffer()))
        self.assertEqual(plans.plan(plain).actions, (ReleaseBuffer(),))

    def test_projection_and_transfer_restrictions(self):
        declarations = ITEM + """
            fn touch(x: mut i32) {}
            fn use_view(x: []u8) {}
            fn use_view_with_edit(x: []u8, n: i32) {}
            fn inspect(rows: mut Buffer(Item)) -> i32 { return rows.len as i32 }
            fn check(rows: mut Buffer(Item), item: Item) -> Error!void {
        """
        for statement, code in [
            ('let a = rows[0]', 'E122'), ('let a = move rows[0]', 'E122'),
            ('let a = rows[0].bytes', 'E122'),
            ('let v = view(rows) let copied = v[0]', 'E122'),
            ('let v = rows[0..1] let copied = v[0]', 'E122'),
            ('let v = view(rows[0].bytes) try buffer.grow(mut rows,2) assert_equal(v.len,0)', 'E172'),
            ('let v = rows[0].bytes[0..1] try buffer.grow(mut rows,2) assert_equal(v.len,1)', 'E172'),
            ('use_view_with_edit(rows[0].bytes, inspect(mut rows))', 'E172'),
            ('rows[0].bytes[0] = 5', 'E110'),
            # Owning for-mut iteration is legal now; its element alias still never transfers.
            ('for mut v in rows { let t = move v }', 'E160'), ('for mut v in rows { let t = v }', 'E122'),
            ('assert_equal(rows, rows)', 'E122'), ('mut heap = system_allocator() let c = try clone(mut heap, rows)', 'E122'),
            ('mut heap = system_allocator() let c = try buffer.fill(mut heap, 2, move item)', 'E122'), ('mut heap = system_allocator() let c = try buffer(Item, mut heap, 2)', 'E108'),
            ('try buffer.push(rows, move item)', 'E111'), ('try buffer.push(mut rows, 0)', 'E103'),
            ('try buffer.push(mut rows, item)', 'E160'),
            ('buffer.push(mut rows, move item) catch print(item.id)', 'E160'),
            ('mut heap = system_allocator() try buffer.push(mut rows, Item {id: rows.len as i32, bytes: try buffer(u8, mut heap, 1)})', 'E172'),
            ('mut heap = system_allocator() try buffer.push(mut rows, Item {id: inspect(mut rows), bytes: try buffer(u8, mut heap, 1)})', 'E172'),
        ]:
            with self.subTest(statement=statement):
                self.assert_rejected(declarations + statement + ' return }', code)

    def test_readonly_owner_views_are_admitted_without_copying_elements(self):
        declarations = ITEM + """
            fn use_view(x: []u8) {}
            fn check(rows: mut Buffer(Item)) -> Error!void {
        """
        for statement in (
            'let v = view(rows) assert_equal(v.len,rows.len)',
            'let v = rows[0..1] assert_equal(v.len,1)',
            'let v = view(rows[0].bytes) assert_equal(v.len,rows[0].bytes.len)',
            'let v = rows[0].bytes[0..1] assert_equal(v.len,1)',
            'use_view(rows[0].bytes)',
        ):
            with self.subTest(statement=statement):
                lower(self.checked(declarations + statement + ' return }'))

    def test_reserve_element_admission(self):
        prefix = ITEM + ' type Data { points: [2]i32 } '
        self.checked(prefix + """
            type Leaf { values: Buffer([2]Data) }
            type Entry { enabled: bool, parts: [2]Leaf }
            fn make() -> Error!Buffer(Entry) { mut heap = system_allocator() return try buffer.reserve(Entry, mut heap, 3) }
            fn data() -> Error!Buffer(Data) { mut heap = system_allocator() return try buffer.reserve(Data, mut heap, 3) }
            fn bytes() -> Error!Buffer(u8) { mut heap = system_allocator() return try buffer.reserve(u8, mut heap, 3) }
            enum Mode { Off, Level(u8) }
            fn modes() -> Error!Buffer(Mode) { mut heap = system_allocator() return try buffer.reserve(Mode, mut heap, 3) }
            type Tagged { mode: Mode, item: Item }
            fn tagged() -> Error!Buffer(Tagged) { mut heap = system_allocator() return try buffer.reserve(Tagged, mut heap, 3) }
            // Nested owners are storable since the nested-admission stage; lifetime
            // coverage lives in tests/pass/storage-{owning-enum-elements,nested-*}.crk.
            enum Owned { None, Bytes(Buffer(u8)) }
            fn owned() -> Error!Buffer(Owned) { mut heap = system_allocator() return try buffer.reserve(Owned, mut heap, 3) }
            type Field { e: Owned }
            fn field() -> Error!Buffer(Field) { mut heap = system_allocator() return try buffer.reserve(Field, mut heap, 3) }
            type Arr { es: [2]Owned, item: Item }
            fn arr() -> Error!Buffer(Arr) { mut heap = system_allocator() return try buffer.reserve(Arr, mut heap, 3) }
            type Inner { b: Buffer(u8) }
            enum Wrap { None, Rec(Inner) }
            type Via { w: Wrap }
            fn via() -> Error!Buffer(Via) { mut heap = system_allocator() return try buffer.reserve(Via, mut heap, 3) }
            type Outer { b: Buffer(Item) }
            fn outer() -> Error!Buffer(Outer) { mut heap = system_allocator() return try buffer.reserve(Outer, mut heap, 3) }
            type Named { name: str, items: Buffer(Item) }
            fn named() -> Error!Buffer(Named) { mut heap = system_allocator() return try buffer.reserve(Named, mut heap, 3) }
        """)
        for declarations, ty in [
            ('context C { flag: bool }', 'C'),
            ('context C { flag: bool } type Plain { c: C }', 'Plain'),
            ('context C { flag: bool } type Wrap { cs: [2]C }', 'Wrap'),
            ('context C { flag: bool } enum Holds { None, Ctx(C) }', 'Holds'),
            ('type Text { item: Item, words: [0]ByteBuilder }', 'Text'),
            ('type ErrorField { item: Item, code: Error!bool }', 'ErrorField'),
            ('context C { flag: bool } type Bad { item: Item, c: C }', 'Bad'),
        ]:
            with self.subTest(ty=ty):
                self.assert_rejected(prefix + declarations +
                                     f' fn main() {{ mut heap = system_allocator() let r = buffer.reserve({ty}, mut heap, 2) }}', 'E122')

    def test_reserve_rejects_context_buffer_field(self):
        source = ('context C { flag: bool } type Rows { rows: Buffer(C) } '
                  'fn main() { mut heap = system_allocator() let r = buffer.reserve(Rows, mut heap, 2) }')
        diagnostics = compile_source(source)[-1]
        self.assertTrue(diagnostics)
        self.assertEqual({d.code for d in diagnostics}, {'E122'})

    def assert_rejected(self, source, code):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics:
            self.assertEqual([d.code for d in diagnostics], [code])
        else:
            with self.assertRaises(Fault) as caught:
                lower(checker)
            self.assertEqual(caught.exception.diagnostic.code, code)
