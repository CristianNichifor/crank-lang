"""Isolated SIMD128 encoding probe for the existing aggregate Wasm ABI."""
import base64
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import Module, local_get, uleb


def simd_instruction(opcode):
    return b"\xfd" + uleb(opcode)


def add_probe():
    module = Module()
    module.declare_memory(1, 1, export="memory")
    # v128.load/store, with the 16-byte alignment hint and no displacement.
    load = simd_instruction(0x00) + uleb(4) + uleb(0)
    store = simd_instruction(0x0b) + uleb(4) + uleb(0)
    for bits, opcode in ((8, 0x6e), (16, 0x8e), (32, 0xae), (64, 0xce)):
        function = module.declare_function(("i32", "i32", "i32"), None, export=f"add{bits}")
        # Hidden result address, then two addresses of input snapshots. No
        # vector travels across a function signature.
        code = (local_get(0)
                + local_get(1) + load
                + local_get(2) + load
                + simd_instruction(opcode) + store)
        module.define_function(function, (), code)
    return module.encode()


ORACLE = r'''
import assert from 'node:assert/strict';
const binary = Buffer.from(process.argv[1], 'base64');
assert(WebAssembly.validate(binary));
const {instance} = await WebAssembly.instantiate(binary);
const memory = new Uint8Array(instance.exports.memory.buffer);
const lanes = new DataView(memory.buffer);
const left = 32, right = 64, result = 96;
for (const bits of [8, 16, 32, 64]) {
    const width = bits / 8;
    const mask = (1n << BigInt(bits)) - 1n;
    const sign = 1n << BigInt(bits - 1);
    const write = (address, value) => {
        if (bits === 64) lanes.setBigUint64(address, value, true);
        else lanes['setUint' + bits](address, Number(value), true);
    };
    const read = address => bits === 64
        ? lanes.getBigUint64(address, true)
        : BigInt(lanes['getUint' + bits](address, true));

    // Vary lanes and exercise unsigned and signed boundaries. The second
    // case also uses the exact same inputs in reverse operand order.
    for (const reverse of [false, true]) {
        memory.fill(0xa5);
        for (let lane = 0; lane < 16 / width; ++lane) {
            const offset = lane * width;
            const a = lane === 0 ? mask : lane === 1 ? sign - 1n : BigInt(lane * 13 + 7);
            const b = lane < 2 ? 1n : (mask - BigInt(lane * 5));
            write(left + offset, reverse ? b : a);
            write(right + offset, reverse ? a : b);
        }
        const before = memory.slice();
        const expected = [];
        for (let offset = 0; offset < 16; offset += width) {
            expected.push((read(left + offset) + read(right + offset)) & mask);
        }
        instance.exports['add' + bits](result, left, right);
        for (let lane = 0; lane < expected.length; ++lane) {
            assert.equal(read(result + lane * width), expected[lane],
                         `i${bits} lane ${lane}`);
        }
        // Every input byte, canary and unrelated byte remains unchanged.
        assert.deepEqual(memory.slice(0, result), before.slice(0, result));
        assert.deepEqual(memory.slice(result + 16), before.slice(result + 16));
    }
}
'''


class V128AddProbeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_v128_integer_lane_addition_with_aggregate_addresses(self):
        encoded = base64.b64encode(add_probe()).decode("ascii")
        result = subprocess.run(
            ["node", "--input-type=module", "-e", ORACLE, encoded],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
