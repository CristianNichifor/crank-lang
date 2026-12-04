"""Cross-engine tests of the source library and its binary packet consumer."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from backend import build
from conformance import checked
from direct_wasm import build as build_direct
from frontend import Fault
from runtime import Interpreter
import test_direct_wasm as scalar
from test_packet_program import frame


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'examples/owned-packet-report.uni'
IMPORTS = 'import core.owned_list.{List,new,with_capacity,push,pop,len}\n'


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
        path = self.directory / 'main.uni'
        path.write_text(IMPORTS + source)
        return checked(path)

    def test_exact_growth_oom_and_noop_recovery(self):
        ir = self.check_module("""
            type Item {bytes:Buffer(u8)}
            fn blank()->!Item {return Item {bytes:try buffer(u8,0)}}
            fn oom()->!void {return fail("allocation failed")}
            fn transfer(list:List(Item))->List(Item) {return move list}
            fn work()->!i32 {
                mut original=try with_capacity(Item,1500)
                mut head=try buffer(u8,1)
                head[0]=29
                try push(Item,mut original,Item{bytes:move head})
                mut i:usize=1
                while i<1500 {try push(Item,mut original,try blank()) i+=1}
                mut list=transfer(move original)
                // 1500 and 1501 slots fit together; a doubled slab would fail.
                try push(Item,mut list,try blank())
                // A 1502-slot slab cannot coexist with the committed 1501.
                let offered=Item{bytes:try buffer(u8,1)}
                assert(push(Item,mut list,move offered)==oom())
                assert_eq(live_allocations(),2)
                assert_eq(len(Item,mut list),1501)
                assert_eq(list.storage[0].bytes[0],29)
                try pop(Item,mut list)
                try push(Item,mut list,try blank())
                return (len(Item,mut list) as i32) + (list.storage[0].bytes[0] as i32)
            }
            export fn probe()->i32 {
                let v=work() catch -1
                assert_eq(live_allocations(),0)
                return v
            }
            fn small()->!i32 {
                mut list=try with_capacity(Item,1)
                try push(Item,mut list,try blank())
                try pop(Item,mut list)
                try push(Item,mut list,try blank())
                return len(Item,mut list) as i32
            }
            export fn recover()->i32 {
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
                                 [{'value': str(v)} for v in (1530,1,1)])

    def test_borrow_locks_and_ownership_rejections(self):
        item = 'type Item {b:Buffer(u8)}\n'
        for body, code in [
            ('for row in list.storage {try pop(Item,mut list)}','E172'),
            ('for row in list.storage {try push(Item,mut list,Item{b:try buffer(u8,1)})}','E172'),
            ('try push(Item,mut list, incoming)','E160'),
            ('try push(Item,mut list,move incoming) try push(Item,mut list,move incoming)','E160'),
        ]:
            with self.subTest(body=body), self.assertRaises(Fault) as err:
                self.check_module(item + f'fn use(list:mut List(Item), incoming:Item)->!void {{{body} return}}')
            self.assertEqual(err.exception.diagnostic.code, code)
        for statement in ['let fresh=try new(i32)', 'let fresh=try with_capacity(i32,1)',
                          'try push(i32,mut list,4)', 'try pop(i32,mut list)']:
            with self.subTest(statement=statement), self.assertRaises(Fault) as err:
                self.check_module(f'fn use(list:mut List(i32))->!void {{{statement} return}}')
            self.assertEqual(err.exception.diagnostic.code, 'E122')

    def test_structural_len_works_for_a_copyable_element(self):
        ir = self.check_module("""
            fn work()->!usize {
                let storage=try buffer(i32,2)
                mut list=List(i32){storage:move storage}
                return len(i32,mut list)
            }
            export fn probe()->usize {return work() catch 0}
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
                                         (ROOT/'wasm-runtime.mjs').as_uri(),out,encoded],
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_owned_packet_wire_and_exit_status(self):
        ir = checked(PROGRAM)
        native = self.directory / 'clang'
        direct = self.directory / 'direct'
        build(ir, native, optimize=True)
        build_direct(ir, direct)
        for command in ([sys.executable, ROOT/'uni.py','run',PROGRAM], [native/'program'],
                        ['node',ROOT/'wasm-call.mjs',native], ['node',ROOT/'wasm-call.mjs',direct]):
            for wire, status, output in packet_cases():
                with self.subTest(command=command, wire=wire.hex()[:16], expected=output):
                    result = subprocess.run(command, input=wire, capture_output=True, timeout=30)
                    self.assertEqual((result.returncode,result.stdout), (status,output), result.stderr)
