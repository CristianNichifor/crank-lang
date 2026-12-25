"""Independent lifetime, capacity and initialized-prefix tests for ByteBuilder."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.shared.backend_cleanup import DestructionPlans, ReleaseBuffer
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.interpreter.runtime import Cell, EnumValue, Interpreter, Result, Slice
import test_direct_wasm as scalar


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/pass/byte-builder.crk'
IMPORTS = 'import "core:byte_builder"\n'

OUT_OF_MEMORY = Result(error=EnumValue(1))  # the first variant of mem.Error


class ByteBuilderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def program(self, source):
        path = self.directory / 'main.crk'
        path.write_text(IMPORTS + source)
        return checked(path)

    def wasm(self, ir, engine, **options):
        dest = self.directory / engine
        if engine == 'direct':
            build_direct(ir, dest, **options)
        else:
            build(ir, dest, target='wasm', optimize=True, **options)
        return dest

    def test_initialized_prefix_after_zero_copy_finish(self):
        ir = checked(FIXTURE)
        vm = Interpreter(ir)
        captured = []
        real_call = vm.call
        def observe(node):
            name, args = vm.checker.call_parts(node)
            if name == 'byte_builder.into_bytes':
                # Inspect the owning binding before the normal move consumes it.
                arg = args[0]
                self.assertEqual(arg.value, 'move')
                captured.append(vm.ref(arg.children[0]).get().data)
            return real_call(node)
        vm.call = observe
        result = vm.run('finish_dirty')
        self.assertIsNone(result.error)
        self.assertIs(result.value.data, captured[0])
        self.assertEqual(len(result.value), 2)
        self.assertEqual(list(result.value), [0,255])
        with self.assertRaises(IndexError):
            _ = result.value[2]
        self.assertEqual(vm.live, 1)
        vm.release(result.value, Ty('buffer',Ty('u8')))
        self.assertEqual(vm.live, 0)
        self.assertEqual(vm.run('empty_finish'), Result(0))
        self.assertEqual(vm.live, 0)
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                out = self.wasm(ir, engine)
                cases = [('probe', []), ('read_end', ['0']), ('read_end', ['1']), ('probe', []),
                         ('read_end', ['2'])]
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, cases),
                                 [{'value': str(v)} for v in (1,0,255,1)] + [{'trap': True}])

    def test_finish_writes_exact_bytes_on_repeated_calls(self):
        ir = checked(FIXTURE)
        clang = self.directory / 'clang'
        direct = self.directory / 'direct'
        build(ir, clang, optimize=True)
        build_direct(ir, direct)
        for command in ([sys.executable, ROOT/'crank','run',FIXTURE], [clang / host_target().program_name]):
            with self.subTest(command=command):
                run = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual((run.returncode,run.stdout), (0,b'\x00\xff'), run.stderr)
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const dir = process.argv[2];
            const manifest = JSON.parse(readFileSync(dir+'/module.json'));
            const actual = [];
            const guest = await instantiate(readFileSync(dir+'/module.wasm'), assert.fail, {
                write(bytes) {actual.push(...bytes); return 0;}
            });
            for (let i=0;i<3;i++) {
                assert.equal(guest.exports[manifest.__run.symbol](),0);
                assert.equal(guest.exports[manifest.probe.symbol](),1);
            }
            assert.deepEqual(actual,[0,255,0,255,0,255]);
        """
        for directory in (clang,direct):
            with self.subTest(directory=directory.name):
                result = subprocess.run(['node','--input-type=module','-e',script,
                                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(),directory],
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_bounded_growth_fallback_rollback_and_unmoved_finish(self):
        ir = self.program("""error ProgramError { include mem.Error }

            import "base:mem"
            fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn work()->ProgramError!i32 {
                mut heap = system_allocator()
                mut b=try byte_builder.with_capacity(mut heap, 24000)
                let chunk=try buffer.fill(mut heap,1000,7 as u8)
                mut n=0
                while n<24 { try byte_builder.append_slice(mut b,chunk) n+=1 }
                // A 48000-byte slab cannot coexist with the current 24000.
                // The exact 24001-byte fallback fits. The next exact one cannot.
                try byte_builder.append_byte(mut b,91)
                assert_equal(byte_builder.capacity(b),24001)
                assert(byte_builder.append_slice(mut b,chunk)==oom())
                assert_equal(byte_builder.len(b),24001)
                assert_equal(byte_builder.capacity(b),24001)
                assert_equal(chunk[999],7)
                assert_equal(live_allocations(),1)
                let output=byte_builder.into_bytes(move b)
                assert_equal(output[0],7)
                assert_equal(output[23999],7)
                return output[24000] as i32
            }
            export extern "C" fn probe()->i32 {
                let v=work() catch -1
                assert_equal(live_allocations(),0)
                return v
            }
            fn finish_full()->ProgramError!i32 {
                mut heap = system_allocator()
                mut b=try byte_builder.with_capacity(mut heap, 40000)
                let chunk=try buffer.fill(mut heap,1000,19 as u8)
                mut n=0
                while n<30 {try byte_builder.append_slice(mut b,chunk) n+=1}
                // There is no room in this guest for a copy-to-fit allocation.
                let result=byte_builder.into_bytes(move b)
                assert_equal(result.len,30000)
                return result[29999] as i32
            }
            export extern "C" fn large()->i32 {
                let v=finish_full() catch -1
                assert_equal(live_allocations(),0)
                return v
            }
            export extern "C" fn small()->i32 {
                let v=finish_small() catch -1
                assert_equal(live_allocations(),0)
                return v
            }
            fn finish_small()->ProgramError!i32 {
                mut heap = system_allocator()
                mut b=try byte_builder.new(mut heap)
                try byte_builder.append_byte(mut b,13)
                byte_builder.clear(mut b)
                try byte_builder.append_byte(mut b,8)
                let result=byte_builder.into_bytes(move b)
                return result[0] as i32
            }
        """)
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                dest = self.wasm(ir, engine, wasm_memory_pages=2)
                for name, value in [('probe',91), ('large',19)]:
                    cases = [(name, []), ('small', []), ('small', [])]
                    self.assertEqual(scalar.DirectWasmTests.execute(self, dest, cases),
                                     [{'value': str(v)} for v in (value,8,8)])

    def test_distinct_allocation_attempts_and_atomic_source_staging(self):
        ir = self.program("""import "base:mem"
error Error { include mem.Error }

            fn make(n:usize)->Error!ByteBuilder { mut heap = system_allocator() return try byte_builder.with_capacity(mut heap, n)}
            fn extend(b:mut ByteBuilder,s:[]u8)->Error!void {try byte_builder.append_slice(mut b,s) return}
            fn room(b:mut ByteBuilder,n:usize)->Error!void {try byte_builder.reserve(mut b,n) return}
            fn cleanup(b:ByteBuilder) {}
        """)
        vm = Interpreter(ir)
        b = vm.invoke(ir.functions['make'], {'n': Cell(2)}).value
        def extend(data):
            return vm.invoke(ir.functions['extend'], {'b': Cell(b), 's': Cell(Slice(data,0,len(data)))})
        self.assertEqual(extend([9,8]), Result())
        initial = b.data
        class FaultySource(list):
            def __getitem__(self, i):
                if i == 1:
                    raise MemoryError('staging second source byte')
                return super().__getitem__(i)
        source = FaultySource([7,6,5])
        self.assertEqual(extend(source), OUT_OF_MEMORY)
        self.assertIs(b.data, initial)
        self.assertEqual((list(b), list(source), vm.live), ([9,8], [7,6,5], 1))
        def room(n):
            return vm.invoke(ir.functions['room'], {'b': Cell(b), 'n': Cell(n)})
        with patch('crank_lang.interpreter.runtime.bytearray', create=True, side_effect=MemoryError) as alloc:
            self.assertEqual(extend([3]), OUT_OF_MEMORY)
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [4,3])
            alloc.reset_mock()
            self.assertEqual(room(8), OUT_OF_MEMORY)
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [10])
            alloc.reset_mock()
            self.assertEqual(room(2**64-1), OUT_OF_MEMORY)
            self.assertEqual(room(0), Result())
            self.assertEqual(extend([]), Result())
            alloc.assert_not_called()
        self.assertIs(b.data, initial)
        self.assertEqual((list(b), vm.live), ([9,8], 1))
        with patch('crank_lang.interpreter.runtime.bytearray', create=True, side_effect=[MemoryError(),bytearray(3)]) as alloc:
            self.assertEqual(extend([3]), Result())
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [4,3])
        self.assertEqual((list(b),len(b.data),vm.live), ([9,8,3],3,1))
        self.assertEqual(room(2), Result())
        self.assertEqual(len(b.data),6)
        self.assertEqual(extend(source), OUT_OF_MEMORY)
        self.assertEqual((list(b),len(b.data),vm.live), ([9,8,3],6,1))
        vm.invoke(ir.functions['cleanup'], {'b':Cell(b)})
        self.assertEqual(vm.live, 0)

    def test_zero_capacity_floor_and_allocation_limit(self):
        ir = self.program("""import "base:mem"
error Error { include mem.Error }

            fn exact(n:usize)->Error!ByteBuilder { mut heap = system_allocator() return try byte_builder.with_capacity(mut heap, n)}
            fn more(b:mut ByteBuilder,n:usize)->Error!void {try byte_builder.reserve(mut b,n) return}
            fn discard(b:ByteBuilder) {}
        """)
        cap = 64 * 1024 * 1024
        vm = Interpreter(ir)
        def exact(n):
            return vm.invoke(ir.functions['exact'], {'n': Cell(n)})
        def more(buf,n):
            return vm.invoke(ir.functions['more'], {'b': Cell(buf),'n': Cell(n)})
        self.assertEqual(exact(cap+1), OUT_OF_MEMORY)
        b = exact(0).value
        with patch('crank_lang.interpreter.runtime.bytearray', create=True, side_effect=MemoryError) as alloc:
            self.assertEqual(more(b,1), OUT_OF_MEMORY)
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [8,1])
            alloc.reset_mock()
            self.assertEqual(more(b,9), OUT_OF_MEMORY)
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [9])
        self.assertEqual(vm.live, 0)
        vm.invoke(ir.functions['discard'], {'b': Cell(b)})
        b = exact(cap//2+1).value
        backing = b.data
        with patch('crank_lang.interpreter.runtime.bytearray', create=True, side_effect=MemoryError) as alloc:
            self.assertEqual(more(b,cap), OUT_OF_MEMORY)
            self.assertEqual([c.args[0] for c in alloc.call_args_list], [cap])
            alloc.reset_mock()
            self.assertEqual(more(b,cap+1), OUT_OF_MEMORY)
            alloc.assert_not_called()
        self.assertIs(b.data, backing)
        self.assertEqual((len(b),vm.live), (0,1))
        vm.invoke(ir.functions['discard'], {'b': Cell(b)})
        self.assertEqual(vm.live, 0)

    def test_opacity_ownership_and_transitive_alias_rejections(self):
        declarations = """import "base:mem"
error Error { include mem.Error }

            type State {sink:ByteBuilder, input:[2]u8}
            fn tail(x:[]u8)->[]u8 {return x[1..x.len]}
            fn token(comptime T:Type)->i32 {return 1}
        """
        for body, code in [
            ('let copy=b', 'E160'),
            ('let result=byte_builder.into_bytes(b)', 'E160'),
            ('let result=byte_builder.into_bytes(move b) let second=byte_builder.len(b)', 'E160'),
            ('b.capacity=3', 'E107'),
            ('let first=b[0]', 'E103'),
            ('let exposed=view(b)', 'E103'),
            ('let same=b==b', 'E122'),
            ('print(b)', 'E193'),
            ('mut heap=system_allocator() let dup=try clone(mut heap, b)', 'E103'),
            ('let r=token(ByteBuilder)', 'E130'),
        ]:
            with self.subTest(body=body):
                with self.assertRaises(Fault) as err:
                    self.program(declarations + f'fn test_it(b:ByteBuilder,state:mut State)->Error!void {{{body} return}}')
                self.assertEqual(err.exception.diagnostic.code, code)
        # A call that gets one field shows that field only, and no slice can show what a builder holds.
        self.program(declarations + """fn test_it(state:mut State)->Error!void {
            try byte_builder.append_slice(mut state.sink,tail(state.input))
            let aliased=tail(state.input)
            try byte_builder.append_slice(mut state.sink,aliased)
            try byte_builder.append_slice(mut state.sink,tail(state.input)[0..0])
            return
        }""")

    def test_descriptor_layout_cleanup_and_resource_profile(self):
        byte_builder = Ty('ByteBuilder')
        plain = Ty('buffer', Ty('u8'))
        layouts = BackendLayouts({})
        for target in ('native64','wasm32'):
            layout = layouts.layout(byte_builder, target)
            self.assertEqual((layout.size,layout.offset('data'),layout.offset('len'),
                              layout.offset('capacity')), (24,0,8,16))
            self.assertEqual(layouts.layout(plain, target).size, 24)
        self.assertEqual(DestructionPlans({}).plan(byte_builder).actions, (ReleaseBuffer(),))
        ir = self.program('import "base:mem"\nerror Error { include mem.Error }\nfn main()->Error!void { mut heap = system_allocator() let b=try byte_builder.new(mut heap) return}')
        for engine in ('clang','direct'):
            with self.subTest(engine=engine), self.assertRaises(Fault) as err:
                self.wasm(ir, engine, profile='freestanding')
            self.assertEqual(err.exception.diagnostic.code, 'P001')
