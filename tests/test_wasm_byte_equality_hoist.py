"""Independent exact-byte-slice helper and caller regressions; no timings."""
import base64
from collections import Counter
import copy
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend_layouts import BackendLayouts
from frontend import Ty, compile_source
from ir import lower
import direct_wasm_memory as memory
from runtime import Interpreter
from wasm_binary import Module, OP, const, global_get, global_set, local_get
import test_direct_wasm as execution


BYTE_SLICE = Ty('slice', Ty('u8'))
NODE = shutil.which('node')
LLVM = shutil.which('llvm-objdump')


class ByteEqualityHoistTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return lower(checker)

    def test_exact_selector_and_unchanged_other_specializations(self):
        ir = self.checked('type Pair {flag:u8,value:f64}\nenum Choice {none, value(i32)}\nfn main(){}')
        backend = SimpleNamespace(layouts=BackendLayouts(ir.records), ir=ir,
                                  helper=lambda *a, **k: 17, equality=lambda *a, **k: 23)
        other = [(Ty('str'), Ty('str')),
                 (Ty('array', Ty('u8'), 4), BYTE_SLICE),
                 (BYTE_SLICE, Ty('buffer', Ty('u8'))),
                 (Ty('buffer', Ty('u8')), Ty('buffer', Ty('u8'))),
                 (Ty('slice', Ty('bool')), Ty('slice', Ty('bool'))),
                 (Ty('slice', Ty('u32')), Ty('slice', Ty('u32'))),
                 (Ty('slice', Ty('f64')), Ty('slice', Ty('f64'))),
                 (Ty('slice', Ty('Pair')), Ty('slice', Ty('Pair'))),
                 (Ty('Pair'), Ty('Pair')), (Ty('Choice'), Ty('Choice')),
                 (Ty('error', Ty('i32')), Ty('error', Ty('i32'))),
                 (Ty('error', Ty('i32')), Ty('i32'))]
        self.assertTrue(memory.cache_byte_equality_pointers(BYTE_SLICE, BYTE_SLICE))
        for left, right in other:
            with self.subTest(left=left, right=right):
                self.assertFalse(memory.cache_byte_equality_pointers(left, right))
                actual = memory.equality_helper(backend, left, right, None)
                with patch.object(memory, 'cache_byte_equality_pointers', return_value=False):
                    baseline = memory.equality_helper(backend, left, right, None)
                self.assertEqual(actual, baseline)
        candidate = memory.equality_helper(backend, BYTE_SLICE, BYTE_SLICE, None)
        with patch.object(memory, 'cache_byte_equality_pointers', return_value=False):
            baseline = memory.equality_helper(backend, BYTE_SLICE, BYTE_SLICE, None)
        self.assertEqual(candidate[0], baseline[0] + ('i32', 'i32'))
        self.assertNotEqual(candidate[1], baseline[1])

    def helper_module(self, enabled):
        module = Module()
        compare = module.declare_function(('i32', 'i32'), 'i32')
        module.define_function(compare, (), local_get(0) + local_get(1) + OP['i32.eq'])
        backend = SimpleNamespace(layouts=BackendLayouts({}), helper=lambda *a, **k: compare)
        with patch.object(memory, 'cache_byte_equality_pointers', return_value=enabled):
            locals_, code = memory.equality_helper(backend, BYTE_SLICE, BYTE_SLICE, None)
        function = module.declare_function(('i32', 'i32'), 'i32', export='equal')
        module.define_function(function, locals_, code)
        module.declare_memory(1, 1, export='memory')
        return module, function, locals_, code

    def counted_helper(self, enabled, directory):
        module, function, locals_, original = self.helper_module(enabled)
        path = directory / ('candidate.wasm' if enabled else 'baseline.wasm')
        path.write_bytes(module.encode())
        text = subprocess.run([LLVM, '-d', path], check=True, capture_output=True, text=True).stdout
        bodies = []
        for line in text.splitlines():
            if re.fullmatch(r'[0-9a-f]+ <(?!CODE>)[^>]*>:', line): bodies.append([])
            elif bodies and re.match(r'^\s*[0-9a-f]+:', line):
                encoding, mnemonic, *args = line.strip().split('\t')
                bodies[-1].append((bytes.fromhex(encoding.split(':')[1]), mnemonic.strip()))
        decoded = bodies[function]
        self.assertEqual(b''.join(raw for raw, _ in decoded), original + OP['end'])
        counters = {op: module.declare_global('i64', 0, export=name) for op, name in
                    (('i32.load', 'pointer_loads'), ('i32.load8_u', 'byte_loads'), ('i64.load', 'length_loads'))}
        code = b''
        for raw, op in decoded[:-1]:
            if op in counters:
                handle = counters[op]
                code += global_get(handle) + const(1, 'i64') + OP['i64.add'] + global_set(handle)
            code += raw
        # Counter additions touch only private globals; payload memory and all
        # original instructions/labels remain unchanged. Never time this module.
        module._bodies.pop(function)
        module.define_function(function, locals_, code)
        self.assertEqual(Counter(op for _, op in decoded)['i32.load'], 2)
        return module.encode()

    @unittest.skipUnless(NODE and LLVM, 'Node and LLVM required for untimed opcode checks')
    def test_pointer_load_guards_and_payload_short_circuit(self):
        cases = [
            dict(name='empty-null', left=0, right=0, n=0, m=0, expect=1, compared=0),
            dict(name='empty-invalid-payload', left=65536, right=0xffffffff, n=0, m=0, expect=1, compared=0),
            dict(name='unequal-empty', left=0xffffffff, right=65536, n=0, m=1, expect=0, compared=0),
            dict(name='unequal-nonempty', left=65536, right=0xffffffff, n=1, m=2, expect=0, compared=0),
            dict(name='unequal-wide-length', left=0, right=0, n=str(2**64-1), m=0, expect=0, compared=0),
            dict(name='equal-one', left=128, right=160, n=1, m=1, data=[[128,[7]],[160,[7]]], expect=1, compared=1),
            dict(name='equal-eight', left=128, right=160, n=8, m=8, data=[[128,list(range(8))],[160,list(range(8))]], expect=1, compared=8),
            dict(name='last-mismatch', left=128, right=160, n=8, m=8, data=[[128,list(range(8))],[160,[0,1,2,3,4,5,6,9]]], expect=0, compared=8),
            dict(name='first-mismatch-unsafe-later-byte', left=65535, right=320, n=2, m=2, data=[[65535,[1]],[320,[2,3]]], expect=0, compared=1),
            dict(name='same-backing', left=128, right=128, n=8, m=8, data=[[128,list(range(8))]], expect=1, compared=8),
            dict(name='overlapping-ranges', left=128, right=130, n=4, m=4, data=[[128,[1,2,1,2,1,2]]], expect=1, compared=4),
            dict(name='unaligned-bytes', left=129, right=161, n=3, m=3, data=[[129,[0,255,1]],[161,[0,255,1]]], expect=1, compared=3),
            dict(name='left-payload-traps', left=65536, right=128, n=1, m=1, data=[[128,[1]]], expect='trap'),
            dict(name='right-payload-traps', left=128, right=65536, n=1, m=1, data=[[128,[1]]], expect='trap'),
        ]
        script = r'''
          const bytes=Buffer.from(process.argv[1],'base64'), cases=JSON.parse(process.argv[2]);
          const module=new WebAssembly.Module(bytes), results=[];
          for(const c of cases) {
            // Fresh instance for every case; no post-trap recovery assumption.
            const {exports:e}=new WebAssembly.Instance(module,{}), d=new DataView(e.memory.buffer);
            d.setUint32(64,c.left,true);d.setBigUint64(72,BigInt(c.n),true);
            d.setUint32(96,c.right,true);d.setBigUint64(104,BigInt(c.m),true);
            for(const [offset,data] of c.data??[])new Uint8Array(e.memory.buffer).set(data,offset);
            let value;try{value=e.equal(64,96)}catch(error){
              if(!(error instanceof WebAssembly.RuntimeError))throw error;value='trap';}
            results.push({name:c.name,value,pointers:String(e.pointer_loads.value),
              bytes:String(e.byte_loads.value),lengths:String(e.length_loads.value)});
          }
          console.log(JSON.stringify(results));
        '''
        with tempfile.TemporaryDirectory() as temporary:
            for enabled in (False, True):
                binary = self.counted_helper(enabled, Path(temporary))
                result = subprocess.run([NODE, '-e', script, base64.b64encode(binary).decode(), json.dumps(cases)],
                                        capture_output=True, text=True, check=True, timeout=15)
                rows = json.loads(result.stdout)
                self.assertEqual(len(rows), len(cases))
                for case, row in zip(cases, rows):
                    with self.subTest(enabled=enabled, case=case['name']):
                        self.assertEqual(row['value'], case['expect'])
                        self.assertEqual(int(row['lengths']), 2)
                        if case['expect'] != 'trap':
                            expected = (2 if case['compared'] else 0) if enabled else case['compared']*2
                            self.assertEqual(int(row['pointers']), expected)
                            self.assertEqual(int(row['bytes']), case['compared']*2)

    @unittest.skipUnless(NODE, 'Node required for source caller regressions')
    def test_eager_operand_effects_once_and_error_owner_cleanup(self):
        source = '''
            fn glimpse(b:ref Buffer(u8),calls:mut i32,want:i32)->[]u8 {
                calls+=1 assert_eq(calls,want) return b.view()
            }
            fn limit(calls:mut i32)->!usize {
                calls+=1 return fail("expected")
            }
            fn errors(calls:mut i32)->!bool {
                let b=try buffer_fill(4,7 as u8)
                defer assert_eq(b.len,4)
                return glimpse(b,mut calls,1)==b[0..try limit(mut calls)]
            }
            fn work()->!i32 {
                let b=try buffer_fill(8,7 as u8)
                defer assert_eq(b.len,8)
                mut calls=0
                assert(glimpse(b,mut calls,1)==glimpse(b,mut calls,2))
                assert_eq(calls,2)
                let bytes=b.view()
                assert(bytes[0..0]==bytes[8..8])
                assert(bytes[0..4]==bytes[2..6])
                assert(!(bytes[0..3]==bytes[0..4]))
                return 42
            }
            export fn probe()->i32 {
                assert_eq(work() catch -1,42)
                assert_eq(live_allocations(),0)
                mut calls=0 assert(!(errors(mut calls) catch false))
                assert_eq(calls,2) assert_eq(live_allocations(),0)
                return 42
            }
        '''
        ir = self.checked(source)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 42)
        self.assertEqual(vm.live, 0)
        from direct_wasm import build
        with tempfile.TemporaryDirectory() as temporary:
            for enabled in (False, True):
                destination = Path(temporary) / str(enabled)
                with patch.object(memory, 'cache_byte_equality_pointers', return_value=enabled):
                    build(copy.deepcopy(ir), destination)
                self.assertEqual(execution.DirectWasmTests.execute(self, destination, [('probe', [])]),
                                 [{'value': '42'}])


if __name__ == '__main__':
    unittest.main()
