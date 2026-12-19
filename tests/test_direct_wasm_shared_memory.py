"""Private W3 encoder experiment. No production scheduler or allocator involved."""
import base64
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import Module, OP, call, const, global_get, global_set
from crank_lang.backends.shared.resource_profile import verify_wasm_memory
from tools.profiling import wasm_instruction_profile as profile


def counter_module():
    module = Module()
    module.declare_memory(1, 2, export='memory', experimental_shared_import=True)
    step = module.import_function('env', 'step', (), 'i32')
    counter = module.declare_global('i32', 0)
    inc = module.declare_function((), 'i32', export='inc')
    # i32.atomic.rmw.add, natural alignment and zero offset. Keep this
    # instruction local to the fixture until atomic lowering is supported.
    code = (global_get(counter) + const(1, 'i32') + OP['i32.add'] + global_set(counter)
            + const(0, 'i32') + call(step) + b'\xfe\x1e\x02\x00')
    module.define_function(inc, (), code)
    getter = module.declare_function((), 'i32', export='local_count')
    module.define_function(getter, (), global_get(counter))
    return module


class SharedMemoryTests(unittest.TestCase):
    def test_import_needs_valid_memory32_limits(self):
        for low, high in ((1, None), (2, 1), (-1, 2), (1, 65537), (False, 1), (1, True)):
            with self.subTest(low=low, high=high):
                module = Module()
                with self.assertRaises(ValueError):
                    module.declare_memory(low, high, export='memory', experimental_shared_import=True)
                self.assertEqual(module.encode(), Module().encode())
                module.declare_memory(1, 1, export='memory')
        with self.assertRaisesRegex(ValueError, 'bool'):
            Module().declare_memory(1, 1, experimental_shared_import='false')

    def test_import_preserves_function_indices_and_feature_order(self):
        module = counter_module()
        with self.assertRaisesRegex(ValueError, 'Only one memory'):
            module.declare_memory(1)
        binary = module.encode()
        self.assertEqual(binary, module.encode())
        sections = dict(profile.sections(binary))
        self.assertNotIn(5, sections)
        self.assertEqual(sections[2], b'\x02\x03env\x04step\x00\x00\x03env\x06memory\x02\x03\x01\x02')
        self.assertEqual(sections[0], b'\x0ftarget_features\x01+\x07atomics')
        module.uses_simd128 = True
        self.assertEqual(dict(profile.sections(module.encode()))[0],
                         b'\x0ftarget_features\x02+\x07atomics+\x07simd128')

    def test_active_initialization_cannot_overwrite_another_worker(self):
        module = Module()
        module.add_data(0, b'initial')
        module.declare_memory(1, 1, experimental_shared_import=True)
        with self.assertRaisesRegex(ValueError, 'active data'):
            module.encode()

    def test_private_import_does_not_satisfy_production_gates(self):
        binary = counter_module().encode()
        with self.assertRaisesRegex(ValueError, 'imported memory'):
            verify_wasm_memory(binary, 1)
        with self.assertRaisesRegex(ValueError, 'Unsupported Wasm opcode 0xfe'):
            profile.instrument(binary)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_worker_shares_atomic_counter_and_keeps_private_globals(self):
        binary = base64.b64encode(counter_module().encode()).decode()
        subprocess.run(['node', '-e', NODE_TEST, binary], timeout=15, check=True)


NODE_TEST = r"""
const assert = require('node:assert/strict');
const {Worker} = require('node:worker_threads');
const moduleBytes = Buffer.from(process.argv[1], 'base64');
const guest = new WebAssembly.Module(moduleBytes);
const make = memory => new WebAssembly.Instance(guest, {env: {memory, step: () => 1}}).exports;
for (const options of [{initial: 1, maximum: 2}, {initial: 1, maximum: 3, shared: true},
                       {initial: 0, maximum: 2, shared: true}]) {
    assert.throws(() => make(new WebAssembly.Memory(options)), WebAssembly.LinkError);
}
const memory = new WebAssembly.Memory({initial: 1, maximum: 2, shared: true});
const local = make(memory);
assert.equal(local.memory, memory);
assert.equal(local.inc(), 0);
const worker = new Worker(`
    const {workerData: {memory, guest}, parentPort} = require('node:worker_threads');
    const remote = new WebAssembly.Instance(guest, {env: {memory, step: () => 2}}).exports;
    parentPort.postMessage([remote.inc(), remote.local_count()]);
`, {eval: true, workerData: {memory, guest}});
let received = false;
worker.once('message', result => {
    assert.deepEqual(result, [1, 1]);
    assert.equal(local.local_count(), 1);
    assert.equal(local.inc(), 3);
    assert.equal(Atomics.load(new Int32Array(memory.buffer), 0), 4);
    received = true;
});
worker.once('exit', code => {
    assert.equal(code, 0);
    assert(received);
});
"""
