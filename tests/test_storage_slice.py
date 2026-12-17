"""Independent checks for the uniform-capacity storage slice (docs/reference/operational-contract.md)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import error_messages
from crank_lang.interpreter.runtime import Cell, Interpreter, Result
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]


class StorageSliceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def module(self, source):
        path = self.directory / 'main.crk'
        path.write_text('import "core:owned_list"\n' + source)
        return checked(path)

    def test_storage_collections_example_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'examples/storage-collections.crk'],
                             capture_output=True, timeout=60)
        self.assertEqual((run.returncode, run.stdout), (0, b'123\n'), run.stderr.decode())
        lines = []
        vm = Interpreter(checked(ROOT / 'examples/storage-collections.crk'), lambda text: lines.append(text))
        vm.run('main')
        self.assertEqual((lines, vm.live), (['123'], 0))

    def test_owning_rows_example_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'examples/owning-rows.crk'],
                             capture_output=True, timeout=60)
        self.assertEqual((run.returncode, run.stdout), (0, (
            b'rows 3 capacity 4 live 4\npass 1 score 40\npass 2 score 40\nrefused, live 0\n'
            b'popped live 4\npopped group cells 3 name 7\nremaining rows 1 capacity 4\n')),
            run.stderr.decode())

    def test_copyable_growth_oom_recovers_on_a_two_page_instance(self):
        # A 4100-slot i64 slab fits a fresh two-page instance; any second slab of
        # 4101 slots cannot coexist with it (fresh-instance boundary is 4000..4100),
        # so both the doubled and the exact retry fail. The prefix survives, values stay intact, and repeated calls on
        # the same instance return to zero live allocations.
        ir = self.module("""import "base:mem"
            error Error { include mem.Error, include mem.PopError }
            fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn fill()->Error!i32 {
                mut heap = system_allocator()
                mut list=try owned_list.with_capacity(i64,mut heap,4100)
                mut i:i64=0
                while i<4100 {try owned_list.push(i64,mut list,i) i+=1}
                if owned_list.push(i64,mut list,7)!=oom() {return 1}
                if owned_list.len(i64,list)!=4100 {return 2}
                if buffer_capacity(list.storage)!=4100 {return 3}
                if list.storage[4099]!=4099 {return 4}
                if (try owned_list.pop(i64,mut list))!=4099 {return 5}
                try owned_list.push(i64,mut list,-4)
                if live_allocations()!=1 {return 6}
                return (try owned_list.pop(i64,mut list)) as i32
            }
            export extern "C" fn probe()->i32 {
                let v=fill() catch -100
                if live_allocations()!=0 {return -200}
                return v
            }
        """)
        for engine in ('clang', 'direct'):
            with self.subTest(engine=engine):
                out = self.directory / engine
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True, wasm_memory_pages=2)
                else:
                    build_direct(ir, out, wasm_memory_pages=2)
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, [('probe', [])] * 3),
                                 [{'value': '-4'}] * 3)

    def test_copyable_pop_returns_values_not_addresses(self):
        # Regression for a direct-Wasm scalar pop that returned an address.
        ir = self.module("""import "base:mem"
            error Error { include mem.Error, include mem.PopError }
            fn pops()->Error!i64 {
                mut heap = system_allocator()
                mut b=try buffer_reserve(i64,mut heap,2)
                try buffer_push(mut b,4294967297)
                try buffer_push(mut b,-9)
                let top=try buffer_pop(mut b)
                let low=try buffer_pop(mut b)
                return top*1000+(low-4294967297)
            }
            export extern "C" fn probe()->i64 {return pops() catch -1}
        """)
        for engine in ('clang', 'direct'):
            with self.subTest(engine=engine):
                out = self.directory / engine
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True)
                else:
                    build_direct(ir, out)
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, [('probe', [])]),
                                 [{'value': '-9000'}])


    def test_interpreter_adoption_keeps_the_slab_and_fails_without_mutation(self):
        # Adopting a legacy buffer is metadata-only: no-op grow, pop, push and a
        # failed grow keep the same backing object and its committed values.
        path = self.directory / 'adopt.crk'
        path.write_text("""
            import "base:mem"
            error Error { include mem.Error, include mem.PopError }
            import "core:byte_builder"
            fn legacy()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut b=try buffer(u8,mut heap,3)
                b[0]=1 b[1]=2 b[2]=3
                return move b
            }
            fn finished()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut builder=try byte_builder.with_capacity(mut heap, 8)
                try byte_builder.append_byte(mut builder,4)
                try byte_builder.append_byte(mut builder,5)
                return byte_builder.into_bytes(move builder)
            }
            fn noop(b:mut Buffer(u8))->Error!void {return try buffer_grow(mut b,0)}
            fn huge(b:mut Buffer(u8))->Error!void {return try buffer_grow(mut b,18446744073709551615)}
            fn take(b:mut Buffer(u8))->Error!u8 {return try buffer_pop(mut b)}
            fn put(b:mut Buffer(u8),v:u8)->Error!void {return try buffer_push(mut b,v)}
            fn cap(b:mut Buffer(u8))->usize {return buffer_capacity(b)}
            fn discard(b:Buffer(u8)) {}
        """)
        vm = Interpreter(checked(path))
        def call(name, buffer, *extra):
            fn = vm.checker.functions[name]
            args = {fn.attrs['params'][0].value: Cell(buffer)}
            for param, value in zip(fn.attrs['params'][1:], extra):
                args[param.value] = Cell(value)
            result = vm.invoke(fn, args)
            if not isinstance(result, Result) or result.error is None: return result
            return Result(error=error_messages(vm.checker.records, fn.attrs['return'])[result.error.tag - 1])
        for make, values in (('legacy', [1, 2, 3]), ('finished', [4, 5])):
            with self.subTest(make=make):
                buffer = vm.run(make).value
                slab = buffer.data
                self.assertEqual(call('cap', buffer), len(values))
                self.assertEqual(call('noop', buffer), Result())
                self.assertIs(buffer.data, slab)
                self.assertEqual(call('huge', buffer), Result(error='allocation failed'))
                self.assertIs(buffer.data, slab)
                self.assertEqual((list(buffer), call('cap', buffer)), (values, len(values)))
                self.assertEqual(call('take', buffer), Result(values[-1]))
                self.assertIs(buffer.data, slab)
                if isinstance(slab, bytearray):
                    # The vacated byte of a shared byte slab is cleared.
                    self.assertEqual(slab[len(values) - 1], 0)
                self.assertEqual(call('put', buffer, 7), Result())
                self.assertIs(buffer.data, slab)
                self.assertEqual((list(buffer), call('cap', buffer)), (values[:-1] + [7], len(values)))
                self.assertEqual(call('put', buffer, 9), Result())
                self.assertIsNot(buffer.data, slab)
                self.assertEqual((list(buffer), call('cap', buffer)), (values[:-1] + [7, 9], len(values) * 2))
                call('discard', buffer)
        self.assertEqual(vm.live, 0)


if __name__ == '__main__':
    unittest.main()
