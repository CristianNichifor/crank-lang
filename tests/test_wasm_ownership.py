"""Stage 4 allocator contract and source-language ownership differential tests."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from crank_lang.backends.direct_wasm.wasm_binary import Module, global_get

FIXTURES = Path(__file__).resolve().parent / 'pass'
RUNTIME = Path(__file__).resolve().parents[1] / 'runtime' / 'c'


class WasmOwnershipTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct

    def compare_fixture(self, filename, cases, values):
        checker = self.checked((FIXTURES / filename).read_text())
        typed = lower(checker)
        vm = Interpreter(typed, limit=200000)
        self.assertTrue(typed.tests)
        for test in typed.tests:
            vm.test(test)
            self.assertEqual(vm.live, 0)
        for (name, args), value in zip(cases, values, strict=True):
            fn = typed.functions[typed.exports[name]]
            bindings = {p.value: Cell(int(arg)) for p, arg in zip(fn.attrs['params'], args, strict=True)}
            self.assertEqual(vm.invoke(fn, bindings), value)
            self.assertEqual(vm.live, 0)
        # Each runner keeps one instance across the whole sequence of exports.
        cases = cases + [(f'__test_{i}', []) for i in range(len(typed.tests))]
        expected = [{'value': str(v)} for v in values] + [{'value': None}] * len(typed.tests)
        self.compare_engines(checker, cases, expected)

    def compare_engines(self, checker, cases, expected):
        if scalar.CLANG and scalar.NODE:
            with tempfile.TemporaryDirectory() as temp:
                build(checker, temp, target='wasm')
                self.assertEqual(self.execute(Path(temp), cases), expected)
        self.assertEqual(self.direct(checker, cases), expected)

    def test_size_checks_and_clone_on_reused_storage(self):
        lengths = [0, 257, 129, 8388609, 2**61 + 1, 2**64 - 1, 257]
        self.compare_fixture('wasm-owner-allocation.crk',
                             [('allocation', [str(n)]) for n in lengths],
                             [0, 42, 42, 7, 7, 7, 42])

    def test_transfer_through_result_enum_record_array(self):
        lengths = [2, 67108865, 3, 2**64 - 1] * 8
        self.compare_fixture('wasm-owner-transfer.crk',
                             [('transfer', [str(n)]) for n in lengths], [42, 17, 42, 17] * 8)

    def test_return_capture_and_lifo_defers_without_heap(self):
        checker = self.checked("""
            fn append(x: mut i32, digit: i32) { x = x * 10 + digit }
            fn inner(x: mut i32) -> i32 {
                mut digit = 8
                defer append(mut x, digit)
                defer append(mut x, 2)
                digit = 1
                return x
            }
            export extern "C" fn value() -> i32 {
                mut x = 3
                let captured = inner(mut x)
                return x * 10 + captured
            }
        """)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 3213)
        cases = [('value', [])] * 2
        expected = [{'value': '3213'}] * 2
        self.compare_engines(checker, cases, expected)

    def test_loop_and_try_unwind_without_heap(self):
        checker = self.checked("""error Error { Expected = "expected" }

            fn digit(x: mut i32, d: i32) { x = x * 10 + d }
            fn stop() -> Error!i32 { fail Error.Expected }
            fn inner(x: mut i32, fail_last: bool) -> Error!i32 {
                defer digit(mut x, 9)
                mut n = 0
                while n < 3 {
                    n += 1
                    defer digit(mut x, n)
                    if n == 1 { continue }
                    if fail_last { return try stop() }
                    break
                }
                return x
            }
            export extern "C" fn value() -> i32 {
                mut x = 0
                let captured = inner(mut x, false) catch 0
                assert_equal(x, 129)
                assert_equal(captured, 12)
                x = 0
                let recovered = inner(mut x, true) catch 7
                return x * 10 + recovered
            }
        """)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 1297)
        self.compare_engines(checker, [('value', [])], [{'value': '1297'}])

    def test_nested_defers_on_fallthrough_return_break_continue_propagation(self):
        self.compare_fixture('wasm-owner-exits.crk',
                             [('check_exits', [str(i)]) for i in list(range(5)) * 4],
                             [142491424, 1490000, 1490014, 142491424, 1490007] * 4)

    def test_owning_catch_and_shadowed_defer_bindings(self):
        cases = [('branches', [str(i)]) for i in [1, 0] * 8]
        self.compare_fixture('wasm-owner-branches.crk', cases, [3, 9] * 8)

    def test_condition_temporaries_and_pending_argument_ownership(self):
        self.compare_fixture('condition-cleanup.crk', [], [])

    def test_failed_clone_preserves_source_and_reclaims_heap(self):
        checker = self.checked("""import "base:mem"

error Error { include mem.Error }

            fn copy_head(data: mut Buffer(u8)) -> Error!i32 {
                mut heap = system_allocator()
                let fresh = try clone(mut heap, data)
                return fresh[0] as i32
            }
            fn expected_error() -> Error!i32 { fail Error.OutOfMemory }
            fn probe(length: usize) -> Error!i32 {
                mut heap = system_allocator()
                mut data = try buffer(u8, mut heap, length)
                data[0] = 23
                let result = copy_head(mut data)
                if length > 32000 { assert(result == expected_error()) }
                assert(live_allocations() == 1)
                return (result catch 7) + (data[0] as i32)
            }
            export extern "C" fn value(length: usize) -> i32 {
                let result = probe(length) catch 0
                assert(live_allocations() == 0)
                return result
            }
        """)
        # Give the emitted program one heap page so the first clone really
        # fails at memory.grow, independently of the per-allocation limit.
        declare_memory = Module.declare_memory

        def bounded(module, min_pages, max_pages=None, export=None):
            return declare_memory(module, min_pages, 2, export)

        cases = [('value', [str(n)]) for n in [48000, 256] * 4]
        with patch.object(Module, 'declare_memory', bounded):
            actual = self.direct(checker, cases)
        self.assertEqual(actual, [{'value': str(v)} for v in [30, 46] * 4])

    @unittest.skipUnless(scalar.NODE, 'Node required for bounded-memory allocator harness')
    def test_allocator_under_actual_memory_growth_failure(self):
        from crank_lang.backends.direct_wasm.wasm_allocator import install_allocator

        module = Module()
        module.declare_memory(2, max_pages=3, export='memory')
        marker = bytes(range(32))
        module.add_data(65536, marker)
        heap_base = 65536 + len(marker)
        handles = install_allocator(module, heap_base)
        module.export_function('alloc', handles.allocate)
        module.export_function('free', handles.release)
        live = module.declare_function((), 'i64', export='live')
        module.define_function(live, (), global_get(handles.live))
        script = """
        import assert from 'node:assert/strict';
        import {readFileSync} from 'node:fs';
        const {instance} = await WebAssembly.instantiate(readFileSync(process.argv[1]));
        const {alloc, free, live, memory} = instance.exports;
        const heap = Number(process.argv[2]);
        assert.equal(alloc(0n), 0);
        free(0);
        assert.equal(live(), 0n);
        const first = alloc(65000n);
        assert.ok(first >= heap && first % 16 === 0);
        new Uint8Array(memory.buffer)[first + 64999] = 123;
        const second = alloc(4096n);
        assert.ok(second >= first + 65000 && second % 16 === 0);
        assert.equal(memory.buffer.byteLength, 3 * 65536);
        for (const size of [65536n, 67108865n, -1n]) {
            assert.equal(alloc(size), 0);
            assert.equal(live(), 2n);
        }
        // A failed bump must leave the usable tail of the heap intact.
        const tail = alloc(128n);
        assert.ok(tail >= second + 4096 && tail % 16 === 0);
        free(second);
        free(tail);
        assert.equal(live(), 1n);
        assert.throws(() => free(second), WebAssembly.RuntimeError);
        assert.equal(live(), 1n);
        for (let i = 0; i < 128; i++) {
            const reused = alloc(4096n);
            assert.ok(reused >= heap && reused % 16 === 0);
            assert.equal(live(), 2n);
            new Uint8Array(memory.buffer).fill(91, reused, reused + 4096);
            free(reused);
        }
        // A smaller reuse retains the full capacity for the next request.
        const small = alloc(256n);
        assert.equal(small, second);
        free(small);
        assert.equal(alloc(4096n), second);
        const tiny = alloc(128n);
        assert.equal(tiny, tail);
        assert.notEqual(tiny, second);
        free(tiny);
        free(second);
        const bytes = new Uint8Array(memory.buffer);
        assert.equal(bytes[first + 64999], 123);
        assert.deepEqual([...bytes.slice(65536, heap)], JSON.parse(process.argv[3]));
        free(first);
        assert.equal(live(), 0n);
        """
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'allocator.wasm'
            path.write_bytes(module.encode())
            result = subprocess.run([scalar.NODE, '--input-type=module', '-e', script,
                                     str(path), str(heap_base), json.dumps(list(marker))],
                                    text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    @staticmethod
    def direct_allocator():
        from crank_lang.backends.direct_wasm.wasm_allocator import install_allocator

        module = Module()
        module.declare_memory(2, export='memory')
        handles = install_allocator(module, 65536)
        module.export_function('alloc', handles.allocate)
        module.export_function('free', handles.release)
        live = module.declare_function((), 'i64', export='live')
        module.define_function(live, (), global_get(handles.live))
        return module.encode()

    @staticmethod
    def c_allocator(directory, arena):
        header = (RUNTIME / 'c_runtime.h').read_text()
        if arena:
            # The same cut as the C backend makes for a program with arenas.
            start = header.index('#define UNI_ALLOCATION_LIMIT')
            end = header.index('#ifdef __wasm__\n__attribute__((import_module("env"), import_name("read")))', start)
            header = header[:start] + (RUNTIME / 'c_arena_runtime.h').read_text() + '\n' + header[end:]
        source, output = directory / 'allocator.c', directory / 'c-allocator.wasm'
        source.write_text(header + """
        uni_u32 alloc(uni_u64 bytes) { return (uni_u32)(unsigned long)uni_allocate(bytes); }
        void release(uni_u32 block) { uni_release((void *)(unsigned long)block); }
        uni_u64 live(void) { return uni_live_allocations; }
        """)
        subprocess.run([scalar.CLANG, '-std=c11', '-O2', '--target=wasm32', '-ffreestanding', '-fno-builtin', '-nostdlib',
                        '-Wl,--no-entry', '-Wl,--export-memory', '-Wl,--export=alloc', '-Wl,--export=release',
                        '-Wl,--export=live', str(source), '-o', str(output)], check=True, capture_output=True, text=True)
        return output.read_bytes()

    @unittest.skipUnless(scalar.NODE, 'Node required for the allocator harness')
    def test_released_blocks_are_reused_by_size(self):
        script = """
        import assert from 'node:assert/strict';
        import {readFileSync} from 'node:fs';
        const module = new WebAssembly.Module(readFileSync(process.argv[1]));
        const start = () => {
            const exports = new WebAssembly.Instance(module, {}).exports;
            return {...exports, free: exports.free ?? exports.release};
        };
        {
            const {alloc, free, live, memory} = start();
            // One block for each of some lists, the first and the last among them.
            const sizes = [16, 32, 240, 256, 512, 1024, 8192, 65536, 1 << 20, 64 << 20];
            const blocks = sizes.map(size => alloc(BigInt(size)));
            assert.ok(blocks.every(block => block && block % 16 === 0));
            const pages = memory.buffer.byteLength;
            blocks.forEach(free);
            // Each request finds the block of its own size again, in any order.
            for (const order of [[...sizes.keys()], [...sizes.keys()].reverse()]) {
                for (const i of order) assert.equal(alloc(BigInt(sizes[i])), blocks[i]);
                for (const i of order) free(blocks[i]);
            }
            // Without a block of its size a request takes the next larger one,
            // also past lists that became empty.
            for (const block of blocks) assert.equal(alloc(16n), block);
            assert.equal(live(), BigInt(sizes.length));
            blocks.forEach(free);
            // 512 to 1008 bytes share a list: a block that is too small is passed over.
            const large = alloc(1000n), small = alloc(528n);
            assert.equal(large, blocks[5]);
            assert.equal(small, blocks[6]);
            const pair = [alloc(1000n), alloc(1000n)];
            assert.deepEqual(pair, [blocks[7], blocks[8]]);
            assert.equal(memory.buffer.byteLength, pages);
            [large, small, ...pair].forEach(free);
            assert.equal(live(), 0n);
        }
        {
            const {alloc, free} = start();
            const large = alloc(1000n), small = alloc(528n);
            free(large);
            free(small);
            assert.equal(alloc(800n), large);
            assert.equal(alloc(800n) > small, true);
            assert.equal(alloc(512n), small);
            free(small);
            const blocks = [small];
            assert.throws(() => free(blocks[0]), WebAssembly.RuntimeError);
        }
        {
            // Only a few blocks that are too small are looked at before the next
            // list, and all of them before memory grows.
            const {alloc, free} = start();
            const fits = alloc(1000n), small = Array.from({length: 20}, () => alloc(528n));
            const next = alloc(2048n), newest = alloc(16n);
            small.forEach(free);
            // Sorting turns the order round, so the block that fits is the last of its list.
            free(fits);
            assert.equal(alloc(528n), small[19]);
            for (const block of [small[19], next]) free(block);
            assert.equal(alloc(900n), next);
            assert.equal(alloc(900n), fits);
            assert.ok(alloc(900n) > newest);
            assert.ok(small.includes(alloc(512n)));
        }
        // Random sizes: blocks never overlap and memory stays within a bound of the live bytes.
        let state = 12345;
        const random = limit => {
            state = (Math.imul(state, 1103515245) + 12345) >>> 0;
            return Math.floor(state / 4294967296 * limit);
        };
        const {alloc, free, live, memory} = start();
        const before = memory.buffer.byteLength;
        const blocks = [];
        let bytes = 0, peak = 0;
        const check = ([block, size, mark]) => {
            const view = new Uint8Array(memory.buffer);
            assert.ok(view[block] === mark && view[block + size - 1] === mark && view[block + (size >> 1)] === mark);
        };
        for (let i = 0; i < 40000; i++) {
            if (blocks.length < 1000 && random(8) < 5) {
                const size = 1 + random(16 << random(13)), block = alloc(BigInt(size)), mark = 1 + i % 255;
                new Uint8Array(memory.buffer).fill(mark, block, block + size);
                blocks.push([block, size, mark]);
                peak = Math.max(peak, bytes += size);
            } else if (blocks.length) {
                const at = random(blocks.length), block = blocks[at];
                check(block);
                free(block[0]);
                bytes -= block[1];
                blocks[at] = blocks.at(-1);
                blocks.pop();
            }
        }
        blocks.forEach(check);
        assert.equal(live(), BigInt(blocks.length));
        assert.ok(memory.buffer.byteLength - before < 3 * peak, `${memory.buffer.byteLength - before} for ${peak}`);
        """
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            modules = {'direct': self.direct_allocator()}
            if scalar.CLANG:
                modules['clang'] = self.c_allocator(directory, False)
                modules['clang with arenas'] = self.c_allocator(directory, True)
            for name, binary in modules.items():
                with self.subTest(name):
                    path = directory / 'allocator.wasm'
                    path.write_bytes(binary)
                    result = subprocess.run([scalar.NODE, '--input-type=module', '-e', script, str(path)],
                                            text=True, capture_output=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
