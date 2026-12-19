"""Real shared-memory workers with isolated Direct Wasm stack frames."""
import base64
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, STACK_TOP
from crank_lang.backends.direct_wasm.wasm_binary import (
    BLOCK_VOID, Module, OP, call, const, global_get, local_get, memory_op,
)
from crank_lang.backends.direct_wasm.wasm_worker_stack import WorkerStacks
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
