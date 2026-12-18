"""Isolated SIMD128 encoding probe for the existing aggregate Wasm ABI."""
import base64
from collections import Counter
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_binary import Module, local_get, uleb
from crank_lang.frontend.modules import compile_path
from tools.profiling import wasm_instruction_profile as profile
from tools.profiling.simd_pricing_probe.run import body_counts


def simd_instruction(opcode):
    return b"\xfd" + uleb(opcode)


ADD = {8: 0x6e, 16: 0x8e, 32: 0xae, 64: 0xce}


def wrapping_add(bits, result, left, right):
    # Load both snapshots before writing any byte of a possibly aliased result.
    load = simd_instruction(0x00) + uleb(4) + uleb(0)
    store = simd_instruction(0x0b) + uleb(4) + uleb(0)
    return result + left + load + right + load + simd_instruction(ADD[bits]) + store


class VectorEmitter(direct_wasm_memory.MemoryEmitter):
    """Test-only lowering. The scalar optimizer may skip bodies containing 0xfd."""

    def simd(self, node):
        if node.value != "wrapping_add":
            return super().simd(node)
        bits = self.layout(node.attrs["simd_shape"].elem).size * 8
        code, operands = self.eager_slots(node.children)
        result = self.slot(node.attrs["resolved"])
        return code + wrapping_add(bits, result, *map(local_get, operands)) + result


def add_probe():
    module = Module()
    module.declare_memory(1, 1, export="memory")
    for bits in ADD:
        function = module.declare_function(("i32", "i32", "i32"), None, export=f"add{bits}")
        code = wrapping_add(bits, local_get(0), local_get(1), local_get(2))
        module.define_function(function, (), code)
    return module.encode()


ORACLE = r'''
import assert from 'node:assert/strict';
const binary = Buffer.from(process.argv[1], 'base64');
assert(WebAssembly.validate(binary));
const {instance} = await WebAssembly.instantiate(binary);
const memory = new Uint8Array(instance.exports.memory.buffer);
const lanes = new DataView(memory.buffer);
const left = 32, right = 64;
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
    for (const reverse of [false, true]) for (const result of [96, left, right, left + 1, right - 1]) {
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
        // Only the sixteen destination bytes may change.
        assert.deepEqual(memory.slice(0, result), before.slice(0, result));
        assert.deepEqual(memory.slice(result + 16), before.slice(result + 16));
    }
}
'''


def crank_case(bits, signed):
    ty = ("i" if signed else "u") + str(bits)
    count = 128 // bits
    maximum = (1 << (bits - 1 if signed else bits)) - 1
    minimum = -maximum - 1 if signed else 0
    decrement = -1 if signed else maximum
    doubled = -2 if signed else maximum - 1

    def vector(a, b):
        lanes = ", ".join(map(str, [a, b] * (count // 2)))
        return f"simd.from_array([{count}]{ty} {{ {lanes} }})"

    return f'''
export extern "C" fn check_{ty}() -> i32 {{
    mut a = {vector(maximum, minimum)}
    let b = {vector(1, decrement)}
    let original = a
    a = simd.wrapping_add(a, b)
    if a != {vector(minimum, maximum)} {{ return 1 }}
    if original != {vector(maximum, minimum)} {{ return 2 }}
    a = simd.wrapping_add(a, a)
    if a != {vector(0, doubled)} {{ return 3 }}
    return 0
}}
'''


RUN_CRANK = r'''
import assert from 'node:assert/strict';
import fs from 'node:fs';
const binary = fs.readFileSync(0);
const {instance} = await WebAssembly.instantiate(binary);
for (const bits of [8, 16, 32, 64]) {
    for (const prefix of ['i', 'u']) {
        const name = 'check_' + prefix + bits;
        assert.equal(instance.exports[name](), 0, name);
    }
}
'''


class V128AddProbeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_crank_wrapping_add(self):
        cases = "".join(crank_case(bits, signed) for bits in ADD for signed in (False, True))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text('import "base:simd"\n' + cases + 'fn main() {}\n', encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
        with patch.object(direct_wasm_memory, "MemoryEmitter", VectorEmitter):
            vector, manifest = DirectWasmBackend(checker).generate()
        scalar, original = DirectWasmBackend(checker).generate()
        self.assertEqual(manifest, original)
        with self.assertRaisesRegex(ValueError, "Unpriced SIMD instruction"):
            profile.instrument(vector)
        # Two adds per signed and unsigned shape, each with two loads and one store.
        expected = Counter({opcode: 4 for opcode in ADD.values()})
        expected.update({0x00: 32, 0x0b: 16})
        for binary, counts in ((scalar, Counter()), (vector, expected)):
            self.assertEqual(sum((ops for _, ops in body_counts(binary)), Counter()), counts)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", RUN_CRANK],
                input=binary, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())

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
