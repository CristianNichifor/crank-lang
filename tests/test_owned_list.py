"""Cross-engine tests of the source library and its binary packet consumer."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.interpreter.runtime import Cell, EnumValue, Interpreter, Result
from crank_lang.frontend.error_handlers import failure_code
import test_direct_wasm as scalar
from test_packet_program import frame


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'examples/owned-packet-report.crk'
IMPORTS = 'import "core:owned_list"\n'


def packet_cases():
    golden = bytes.fromhex('01 00 00 01 03 02 00 00 ff 04 02 01 00 01 04 01 02 00 10 20 33 02 01 00 aa ad')
    yield golden, 0, b'frames 5 bytes 6 tags 2 2 1 digest 12231 lifo 49532\n'
    yield b'', 0, b'frames 0 bytes 0 tags 0 0 0 digest 1 lifo 1\n'
    # Exercise both length bytes, including NUL and non-UTF8 payload data.
    wires = [frame(2, bytes(range(256))), frame(1, b'\xff\0\n')]
    def digest(order):
        value = 1
        for wire in order:
            for byte in wire:
                value = (257 * value + byte) % 65521
        return value
    yield b''.join(wires), 0, f'frames 2 bytes 259 tags 1 1 0 digest {digest(wires)} lifo {digest(reversed(wires))}\n'.encode()
    for suffix, message in [(b'\xff\0', 'truncated frame'), (b'\x04\xff\xff', 'invalid tag'),
                            (b'\x01\xff\xff\0', 'truncated frame'), (b'\x01\0\0', 'truncated frame'),
                            (b'\x03\x01\0\xff\0', 'checksum mismatch')]:
        yield golden + suffix, 1, (message + '\n').encode()


class OwnedListTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def check_module(self, source):
        path = self.directory / 'main.crk'
        path.write_text(IMPORTS + source)
        return checked(path)

    def test_geometric_failure_exact_retry_and_both_fail_recovery(self):
        ir = self.check_module("""error ProgramError { include mem.Error, include mem.PopError }

            type Item {bytes:Buffer(u8)}
            fn blank()->ProgramError!Item { mut heap = system_allocator() return Item {bytes:try buffer(u8,mut heap,0)}}
            import "base:mem"
            fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn transfer(list:owned_list.List(Item))->owned_list.List(Item) {return move list}
            fn work()->ProgramError!i32 {
                mut heap = system_allocator()
                mut original=try owned_list.with_capacity(Item,mut heap,1000)
                mut head=try buffer(u8,mut heap,1)
                head[0]=29
                try owned_list.push(Item,mut original,Item{bytes:move head})
                mut i:usize=1
                while i<1000 {try owned_list.push(Item,mut original,try blank()) i+=1}
                mut list=transfer(move original)
                // 1000 and 1001 slots (24-byte stride) fit together; a doubled slab would fail.
                try owned_list.push(Item,mut list,try blank())
                assert_eq(buffer_capacity(list.storage),1001)
                // A 1002-slot slab cannot coexist with the committed 1001.
                let offered=Item{bytes:try buffer(u8,mut heap,1)}
                assert(owned_list.push(Item,mut list,move offered)==oom())
                assert_eq(live_allocations(),2)
                assert_eq(owned_list.len(Item,mut list),1001)
                assert_eq(buffer_capacity(list.storage),1001)
                assert_eq(list.storage[0].bytes[0],29)
                try owned_list.pop(Item,mut list)
                try owned_list.push(Item,mut list,try blank())
                return (owned_list.len(Item,mut list) as i32) + (list.storage[0].bytes[0] as i32)
            }
            export extern "C" fn probe()->i32 {
                let v=work() catch -1
                assert_eq(live_allocations(),0)
                return v
            }
            fn small()->ProgramError!i32 {
                mut heap = system_allocator()
                mut list=try owned_list.with_capacity(Item,mut heap,1)
                try owned_list.push(Item,mut list,try blank())
                try owned_list.pop(Item,mut list)
                try owned_list.push(Item,mut list,try blank())
                try owned_list.push(Item,mut list,try blank())
                try owned_list.push(Item,mut list,try blank())
                assert_eq(buffer_capacity(list.storage),4)
                return owned_list.len(Item,mut list) as i32
            }
            export extern "C" fn recover()->i32 {
                let v=small() catch -1
                assert_eq(live_allocations(),0)
                return v
            }
        """)
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                out = self.directory / engine
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True, wasm_memory_pages=2)
                else:
                    build_direct(ir, out, wasm_memory_pages=2)
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, [('probe', []), ('recover', []), ('recover', [])]),
                                 [{'value': str(v)} for v in (1030,3,3)])

    def test_growth_attempt_order_and_checked_usize_boundaries(self):
        ir = self.check_module("""import "base:mem"
error Error { include mem.Error }

            type Item {bytes:Buffer(u8)}
            fn probe(length:usize, cap:usize)->Error!void {
                mut heap = system_allocator()
                mut list=try owned_list.with_capacity(Item, mut heap, cap)
                mut n:usize=0
                while n < length {
                    try buffer_push(mut list.storage,Item{bytes:try buffer(u8,mut heap,0)})
                    n+=1
                }
                return try owned_list.push(Item,mut list,Item{bytes:try buffer(u8,mut heap,1)})
            }
        """)
        maximum = 2**64 - 1
        for cap, length, expected in [
            (0, 0, [1]), (1, 1, [2]), (3, 2, []), (2, 2, [4, 3]),
            (3, 3, [6, 4]), (maximum//2, maximum//2, [maximum-1, maximum//2+1]),
            (maximum//2+1, maximum//2+1, [maximum//2+2]), (maximum, maximum, []),
        ]:
            with self.subTest(cap=cap, length=length):
                vm = Interpreter(ir)
                requests = []
                real_call, real_expr = vm.call, vm.expr
                # The last three descriptor sizes are unreachable in the 64 MiB
                # allocator. Inject just the observations, exercising the real
                # source arithmetic, error branches and offered-owner cleanup.
                synthetic = cap > 3
                def observe(node):
                    if synthetic and node.kind == 'member' and node.value == 'len':
                        return length
                    return real_expr(node)
                def allocate(node):
                    name, args = vm.checker.call_parts(node)
                    if synthetic and name == 'buffer_capacity':
                        return cap
                    if name == 'buffer_grow':
                        requests.append(vm.expr(args[1]))
                        return Result(error='allocation failed')
                    return real_call(node)
                vm.expr, vm.call = observe, allocate
                result = vm.invoke(ir.functions['probe'], {
                    'length': Cell(0 if synthetic else length),
                    'cap': Cell(0 if synthetic else cap),
                })
                self.assertEqual(requests, expected)
                failed = failure_code(vm.checker.records, ir.functions['probe'].attrs['return'], 'allocation failed')
                self.assertEqual(result, Result() if length < cap else Result(error=EnumValue(failed)))
                self.assertEqual(vm.live, 0)

    def test_geometric_request_above_byte_limit_retries_valid_minimum(self):
        # The zero-length outer array occupies a physical element in both
        # layouts. The interpreter can exercise the genuine byte-limit check
        # without materializing a multi-megabyte value on the guest stack.
        ir = self.check_module("""error ProgramError { include mem.Error }

            type Large {pad:[0][16][1000000]u8, bytes:Buffer(u8)}
            fn offered(mark:u8)->ProgramError!Large {
                mut heap = system_allocator()
                mut bytes=try buffer(u8,mut heap,1)
                bytes[0]=mark
                return Large{pad:[0][16][1000000]u8{}, bytes:move bytes}
            }
            import "base:mem"
            fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn probe()->ProgramError!usize {
                mut heap = system_allocator()
                mut list=try owned_list.with_capacity(Large,mut heap,3)
                mut mark:u8=0
                while mark<4 {try owned_list.push(Large,mut list,try offered(mark)) mark+=1}
                assert_eq(buffer_capacity(list.storage),4)
                assert(owned_list.push(Large,mut list,try offered(99))==oom())
                assert_eq(live_allocations(),5)
                for row in list.storage {assert_eq(row.bytes[0],mark-4) mark+=1}
                return list.storage.len
            }
        """)
        vm = Interpreter(ir)
        self.assertEqual(vm.layouts.layout(Ty('Large'),'native64').size, 16000024)
        real_call, requests = vm.call, []
        def monitor(node):
            name, args = vm.checker.call_parts(node)
            if name == 'buffer_grow':
                requests.append(vm.expr(args[1]))
            return real_call(node)
        vm.call = monitor
        self.assertEqual(vm.run('probe'), Result(4))
        self.assertEqual(requests, [6, 4, 8, 5])
        self.assertEqual(vm.live, 0)

    def test_capacity_inspection_preserves_mutable_argument_exclusion(self):
        for body, code in [
            ('return consume(mut rows,buffer_capacity(rows)+consume(mut rows,0))', 'E112'),
            ('let b=[2]u8{1,2} return buffer_capacity(b)', 'E122'),
        ]:
            with self.subTest(body=body), self.assertRaises(Fault) as err:
                self.check_module('error Error { Failed }\ntype Item {b:Buffer(u8)} '
                                  'fn consume(rows:mut Buffer(Item),cap:usize)->usize {return cap} '
                                  f'fn use(rows:mut Buffer(Item))->Error!usize {{{body}}}')
            self.assertEqual(err.exception.diagnostic.code, code)

    def test_borrow_locks_and_ownership_rejections(self):
        item = 'import "base:mem"\nerror Error { include mem.Error, include mem.PopError }\ntype Item {b:Buffer(u8)}\n'
        for body, code in [
            ('for row in list.storage {try owned_list.pop(Item,mut list)}','E172'),
            ('for row in list.storage {try owned_list.push(Item,mut list,Item{b:try buffer(u8, mut heap,1)})}','E172'),
            ('try owned_list.push(Item,mut list, incoming)','E160'),
            ('try owned_list.push(Item,mut list,move incoming) try owned_list.push(Item,mut list,move incoming)','E160'),
        ]:
            with self.subTest(body=body), self.assertRaises(Fault) as err:
                self.check_module(item + f'fn use(list:mut owned_list.List(Item), incoming:Item)->Error!void {{mut heap=system_allocator() {body} return}}')
            self.assertEqual(err.exception.diagnostic.code, code)
        # Copyable elements are admitted since the uniform capacity descriptor.
        for statement in ['let fresh=try owned_list.new(i32,mut heap)', 'let fresh=try owned_list.with_capacity(i32,mut heap,1)',
                          'try owned_list.push(i32,mut list,4)', 'try owned_list.pop(i32,mut list)']:
            with self.subTest(statement=statement):
                self.check_module(f'import "base:mem"\nerror Error {{ include mem.PopError, include mem.Error }}\nfn use(list:mut owned_list.List(i32))->Error!void {{mut heap=system_allocator() {statement} return}}')

    def test_structural_len_works_for_a_copyable_element(self):
        ir = self.check_module("""import "base:mem"
error Error { include mem.Error }

            fn work()->Error!usize {
                mut heap = system_allocator()
                let storage=try buffer(i32,mut heap,2)
                mut list=owned_list.List(i32){storage:move storage}
                return owned_list.len(i32,mut list)
            }
            export extern "C" fn probe()->usize {return work() catch 0}
        """)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 2)
        self.assertEqual(vm.live, 0)

    def test_bounded_packet_failure_then_smaller_inputs_on_same_instance(self):
        ir = checked(PROGRAM)
        golden, _, summary = next(packet_cases())
        cases = [
            (golden + b'\x03\0', 1, 'truncated frame\n'),
            (frame(1, b'') * 2600, 1, 'allocation failed\n'),
            (golden + b'\x03\0\0\0', 1, 'checksum mismatch\n'),
            (golden, 0, summary.decode()),
        ]
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const dir = process.argv[2];
            const entry = JSON.parse(readFileSync(dir+'/module.json')).__run.symbol;
            let input, offset, output;
            const guest = await instantiate(readFileSync(dir+'/module.wasm'), s => {output += s}, {
                read(dest) {
                    const n = Math.min(dest.length, input.length - offset);
                    dest.set(input.subarray(offset, offset+n));
                    offset += n;
                    return n;
                },
            });
            for (const [hex, status, text] of JSON.parse(process.argv[3])) {
                input = Buffer.from(hex, 'hex');
                offset = 0;
                output = '';
                assert.equal(guest.exports[entry](), status);
                assert.equal(output, text);
                assert.equal(offset, input.length);
            }
        """
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                out = self.directory / engine
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True, wasm_memory_pages=2)
                else:
                    build_direct(ir, out, wasm_memory_pages=2)
                encoded = json.dumps([(wire.hex(), status, text) for wire, status, text in cases])
                result = subprocess.run(['node','--input-type=module','-e',script,
                                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(),out,encoded],
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_owned_packet_wire_and_exit_status(self):
        ir = checked(PROGRAM)
        native = self.directory / 'clang'
        direct = self.directory / 'direct'
        build(ir, native, optimize=True)
        build_direct(ir, direct)
        for command in ([sys.executable, ROOT/'crank','run',PROGRAM], [native/'program'],
                        ['node',ROOT/'runtime/js/wasm-call.mjs',native], ['node',ROOT/'runtime/js/wasm-call.mjs',direct]):
            for wire, status, output in packet_cases():
                with self.subTest(command=command, wire=wire.hex()[:16], expected=output):
                    result = subprocess.run(command, input=wire, capture_output=True, timeout=30)
                    self.assertEqual((result.returncode,result.stdout), (status,output), result.stderr)
