"""Real shared-memory workers with isolated Direct Wasm stack frames."""
import base64
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM
from crank_lang.backends.shared.resource_profile import STACK_TOP
from crank_lang.backends.shared.wasm_binary import (
    BLOCK_VOID, Module, OP, call, const, global_get, local_get, memory_op,
)
from crank_lang.backends.direct_wasm.wasm_code import Unsupported, decode, decode_structure
from crank_lang.backends.direct_wasm.wasm_worker_stack import WorkerStacks
from crank_lang.frontend.frontend import Fault
from tools.checks.wasm_thread_probe import direct
from tools.profiling import wasm_instruction_profile as profile


def stack_module():
    module = Module()
    hold = module.import_function('env', 'hold', ('i32',), None)
    stacks = WorkerStacks(module, 2)
    probe = module.declare_function(('i32', 'i32'), 'i32', export='probe')
    # Two frames fit exactly after rounding. Keep the outer marker live
    # across recursion and pause the innermost frame in the host callback.
    sp = global_get(stacks.pointer)
    code = stacks.enter((STACK_TOP - STACK_BOTTOM) // 2 - 1, saved=2)
    code += sp + local_get(1) + memory_op('i32.store')
    code += local_get(0) + OP['if'] + BLOCK_VOID
    code += local_get(0) + const(1, 'i32') + OP['i32.sub']
    code += local_get(1) + const(1, 'i32') + OP['i32.add'] + call(probe) + OP['drop']
    code += OP['else'] + sp + call(hold) + OP['end']
    code += sp + memory_op('i32.load') + stacks.leave(saved=2)
    module.define_function(probe, ('i32',), code)
    return module.encode()


class WorkerStackTests(unittest.TestCase):
    def test_stack_region_and_frame_limits(self):
        for slots in (0, -1, True, 1.5, 65536):
            module = Module()
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                WorkerStacks(module, slots)
            self.assertEqual(module.encode(), Module().encode())
        stacks = WorkerStacks(Module(), 65535)
        stacks.enter(STACK_TOP - STACK_BOTTOM, 0)
        for size in (-1, True, STACK_TOP - STACK_BOTTOM + 1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                stacks.enter(size, 0)

    def test_initial_image_stays_below_frames_and_above_claim(self):
        for initial in (bytearray(4), None, bytes(STACK_BOTTOM - 3)):
            module = Module()
            with self.subTest(initial=type(initial)), self.assertRaisesRegex(ValueError, 'image'):
                WorkerStacks(module, 2, initial=initial)
            self.assertEqual(module.encode(), Module().encode())
        module = Module()
        WorkerStacks(module, 2, initial=bytes(STACK_BOTTOM - 4))
        sections = dict(profile.sections(module.encode()))
        self.assertEqual(sections[12], b'\x01')
        self.assertEqual(sections[11][:2], b'\x01\x01')  # one passive segment

    def test_worker_refuses_a_job_with_its_own_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            source = output / 'contribution.crk'
            source.write_text('export extern "C" fn contribution(index: u32) -> u32 {\n'
                              '    let data = [2]u32 { 3, 5 }\n'
                              '    return data[index as usize]\n}\n')
            with self.assertRaisesRegex(ValueError, 'memory-free'):
                direct.build(output, source)
            self.assertFalse((output / 'direct-threaded.wasm').exists())

    def test_atomic_structure_renumbering_and_scalar_isolation(self):
        module = Module()
        dead = module.declare_function((), None)
        status = module.declare_function(('i32',), 'i32')
        caller = module.declare_function((), None, 'caller')
        module.declare_memory(1, 1, experimental_shared_import=True)
        module.define_function(dead, (), b'')
        module.define_function(status, (), local_get(0))
        prefix = const(0, 'i32') + b'\xfe\x10\x02\x00'  # atomic.load includes a call opcode byte
        suffix = OP['if'] + BLOCK_VOID + OP['end']
        module.define_function(caller, (), prefix + call(status) + suffix)
        mapping = module.remove_functions({dead})
        module.failure_status_functions = frozenset({mapping[status]})
        binary = module.encode()
        self.assertIn(prefix + call(0) + suffix, binary)
        self.assertIn(b'metadata.code.branch_hint\x01\x01\x01\x09\x01\x00', binary)
        code = prefix + b'\xfe\x17\x02\x00' + direct.NOTIFY + direct.WAIT + direct.ADD + direct.CAS
        instructions = decode_structure(code)
        self.assertEqual([op for op, _, _ in instructions],
                         [0x41, 0xfe10, 0xfe17, 0xfe00, 0xfe01, 0xfe1e, 0xfe48])
        self.assertEqual(b''.join(raw for _, _, raw in instructions), code)
        with self.assertRaises(Unsupported):
            decode(code)
        for malformed in (b'\xfe', b'\xfe\x10', b'\xfe\x10\x02', b'\xfe\x10\x01\x00',
                          b'\xfe\x10\x02\x01', b'\xfe\x11\x02\x00', b'\xfe\x12\x03\x00',
                          b'\xfe\x49\x03\x01', b'\xfe\xff\x02\x00'):
            with self.subTest(malformed=malformed), self.assertRaises(Unsupported):
                decode_structure(malformed)

    def test_full_width_worker_atomics_are_structural_only(self):
        for op in (0x10, 0x17, 0x1e, 0x41, 0x48):
            for width in (0, 1):
                raw = bytes([0xfe, op + width, 2 + width, 0])
                with self.subTest(op=op, width=width):
                    self.assertEqual([x[0] for x in decode_structure(raw + call(0))],
                                     [0xfe00 + op + width, 0x10])
                    with self.assertRaises(Unsupported):
                        decode(raw)
                    with self.assertRaises(Unsupported):
                        decode_structure(raw[:2] + bytes([3 - width, 0]))

    def test_framed_jobs_require_one_scalar_entry_and_only_stack_storage(self):
        cases = [
            ('fn main() {}', 'return index', ValueError, 'only a u32 contribution'),
            ('', 'return index', ValueError, 'stack storage only'),
            ('const DATA: [2]u32 = [2]u32 { 3, 5 }', 'return DATA[index as usize]', ValueError, 'stack storage only'),
            ('', 'print(index) return index', Fault, 'host intrinsic print'),
            ('', 'mut heap = system_allocator() let b = buffer.reserve(u32, mut heap, 5) catch return 1 '
                 'return b.len as u32', Fault, 'Buffer storage'),
            ('', 'let a = [8192]u64 { repeat 7 } return a[index as usize] as u32', ValueError, 'exceeds one stack'),
            ('type Item { align(64) value: u32 }',
             'let a = [2]Item { Item { value: 1 }, Item { value: 2 } } return a[index as usize].value',
             Fault, 'over-aligned worker frame'),
        ]
        for declarations, body, error, message in cases:
            with self.subTest(reason=message), tempfile.TemporaryDirectory() as folder:
                output = Path(folder)
                source = output / 'contribution.crk'
                source.write_text(declarations + '\nexport extern "C" fn contribution(index: u32) -> u32 { '
                                  + body + ' }\n')
                with self.assertRaisesRegex(error, message):
                    direct.build(output, source, framed=True)
                self.assertFalse(list(output.glob('*.wasm')))

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_compiled_recursive_worker_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            probe = Path(direct.__file__).parent
            direct.build(output, probe / 'framed.crk', framed=True)
            with self.assertRaisesRegex(ValueError, 'Unsupported Wasm opcode 0xfe'):
                profile.instrument((output / 'direct-threaded.wasm').read_bytes())
            result = subprocess.run(['node', probe / 'direct.test.mjs', folder, 'framed'],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_direct_caller_worker_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            direct.build(Path(folder))
            script = Path(direct.__file__).with_name('direct.test.mjs')
            result = subprocess.run(['node', script, folder], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_atomic_claim_still_requires_profiler_support(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported Wasm opcode 0xfe'):
            profile.instrument(stack_module())

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_two_live_stacks_and_overflow(self):
        binary = base64.b64encode(stack_module()).decode()
        subprocess.run(['node', '-e', WORKERS, binary], timeout=15, check=True)


WORKERS = r"""
const assert = require('node:assert/strict');
const {Worker} = require('node:worker_threads');
const guest = new WebAssembly.Module(Buffer.from(process.argv[1], 'base64'));
const memory = new WebAssembly.Memory({initial: 2, maximum: 2, shared: true});
const data = new Int32Array(memory.buffer);
const ready = new Int32Array(new SharedArrayBuffer(4));
const local = new WebAssembly.Instance(guest, {env: {memory, hold(at) {
    assert.equal(at, 1024);
    assert.equal(data[at / 4], 12);
}}}).exports;
assert.throws(() => local.probe(0, 0), WebAssembly.RuntimeError);
for (const slot of [-1, 2, 65536]) assert.equal(local.claim_stack(slot), 0);
assert.equal(local.claim_stack(0), 1);
assert.equal(local.claim_stack(1), 0);
const worker = new Worker(`
    const assert = require('node:assert/strict');
    const {parentPort, workerData: {guest, memory, ready}} = require('node:worker_threads');
    const remote = new WebAssembly.Instance(guest, {env: {memory, hold(at) {
        assert.equal(remote.claim_stack(1), 0);
        parentPort.postMessage(at);
        assert.notEqual(Atomics.wait(ready, 0, 0, 5000), 'timed-out');
        assert.equal(new Int32Array(memory.buffer)[at / 4], 23);
    }}}).exports;
    assert.equal(remote.claim_stack(0), 0);
    assert.equal(remote.claim_stack(1), 1);
    assert.equal(remote.probe(1, 22), 22);
    assert.throws(() => remote.probe(2, 33), WebAssembly.RuntimeError);
`, {eval: true, workerData: {guest, memory, ready}});
let checked = false;
worker.once('message', at => {
    assert.equal(at, 65536 + 1024);
    assert.equal(data[at / 4], 23);
    assert.equal(local.probe(1, 11), 11);
    assert.equal(local.probe(1, 11), 11);
    // A third worker frame would descend into this live page.
    data[(at - 32256) / 4] = 1234;
    checked = true;
    Atomics.store(ready, 0, 1);
    Atomics.notify(ready, 0);
});
worker.once('exit', code => {
    assert.equal(code, 0);
    assert(checked);
    assert.equal(data[(65536 + 1024 - 32256) / 4], 1234);
    assert.equal(data[0], 1);
    assert.equal(data[65536 / 4], 1);
});
"""
