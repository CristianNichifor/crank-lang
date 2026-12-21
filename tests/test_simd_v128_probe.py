"""Opt-in SIMD128 lowering over the aggregate Wasm ABI."""
import base64
from collections import Counter
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm_memory import v128_wrapping_add
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, build
from crank_lang.backends.direct_wasm.wasm_binary import Module, local_get
from crank_lang.frontend.modules import compile_path
from tools.profiling import wasm_instruction_profile as profile
from tools.profiling.simd_pricing_probe.run import body_counts, candidate_prices, coverage, inventory


ADD = {8: 0x6e, 16: 0x8e, 32: 0xae, 64: 0xce}


def add_probe():
    module = Module()
    module.declare_memory(1, 1, export="memory")
    for bits in ADD:
        function = module.declare_function(("i32", "i32", "i32"), None, export=f"add{bits}")
        code = v128_wrapping_add(bits, local_get(0), local_get(1), local_get(2))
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
fn change_{ty}(a: mut simd.Vector({ty}, {count})) -> simd.Vector({ty}, {count}) {{
    a = {vector(1, decrement)}
    return a
}}

fn lane_{ty}(a: mut simd.Vector({ty}, {count})) -> {ty} {{
    a = simd.splat({ty}, {count}, 0)
    return {minimum if signed else maximum}
}}

export extern "C" fn check_{ty}() -> i32 {{
    mut a = {vector(maximum, minimum)}
    let original = a
    let sum = simd.wrapping_add(a, change_{ty}(mut a))
    if a != {vector(1, decrement)} {{ return 4 }}
    a = sum
    if a != {vector(minimum, maximum)} {{ return 1 }}
    if original != {vector(maximum, minimum)} {{ return 2 }}
    a = simd.wrapping_add(a, a)
    if a != {vector(0, doubled)} {{ return 3 }}

    a = simd.splat({ty}, {count}, 1)
    let before = a
    let changed = simd.replace(a, {count - 1}, lane_{ty}(mut a))
    if a != simd.splat({ty}, {count}, 0) {{ return 5 }}
    if changed == before {{ return 6 }}
    if simd.extract(changed, {count - 1}) != {minimum if signed else maximum} {{ return 7 }}
    if simd.extract(changed, 0) != 1 {{ return 8 }}
    mut array = simd.to_array(changed)
    if array[{count - 1}] != {minimum if signed else maximum} {{ return 9 }}
    array[{count - 1}] = 1
    if !(simd.from_array(array) == before) {{ return 10 }}
    if changed == before {{ return 11 }}
    return 0
}}
'''


def float_case(bits):
    count = 128 // bits
    return f'''
export extern "C" fn check_f{bits}(x: u{bits}, y: u{bits}) -> i32 {{
    let a = simd.splat(f{bits}, {count}, f{bits}_from_bits(x))
    let b = simd.replace(a, {count - 1}, f{bits}_from_bits(y))
    let lanes = simd.to_array(b)
    if f{bits}_to_bits(lanes[{count - 1}]) != y {{ return 2 }}
    let c = simd.from_array(lanes)
    if f{bits}_to_bits(simd.extract(a, {count - 1})) != x {{ return 3 }}
    if f{bits}_to_bits(simd.extract(c, 0)) != x {{ return 4 }}
    if f{bits}_to_bits(simd.extract(c, {count - 1})) != y {{ return 5 }}
    if a == c {{ return 1 }}
    if a != c {{ return 0 }}
    return 6
}}
'''


RUN_FLOAT = r'''
import assert from 'node:assert/strict';
import fs from 'node:fs';
const {instance} = await WebAssembly.instantiate(fs.readFileSync(0));
for (const [check, zero, sign, one, nan, signalling] of [
    [instance.exports.check_f32, 0, 0x80000000, 0x3f800000, 0x7fc00001, 0x7f800001],
    [instance.exports.check_f64, 0n, 0x8000000000000000n, 0x3ff0000000000000n,
        0x7ff8000000000001n, 0x7ff0000000000001n],
]) {
    assert.equal(check(zero, sign), 1);
    assert.equal(check(sign, zero), 1);
    assert.equal(check(one, one), 1);
    assert.equal(check(one, zero), 0);
    for (const value of [nan, signalling]) {
        assert.equal(check(value, value), 0);
        assert.equal(check(one, value), 0);
    }
}
'''


RUN_CRANK = r'''
import assert from 'node:assert/strict';
import fs from 'node:fs';
const binary = fs.readFileSync(0);
const {instance, module} = await WebAssembly.instantiate(binary);
const features = WebAssembly.Module.customSections(module, 'target_features');
assert.deepEqual(features.map(data => Buffer.from(data)), process.argv[1] === 'vector'
    ? [Buffer.from('\x01+\x07simd128')] : []);
for (const bits of [8, 16, 32, 64]) {
    for (const prefix of ['i', 'u']) {
        const name = 'check_' + prefix + bits;
        assert.equal(instance.exports[name](), 0, name);
    }
}
'''


class V128ProbeTests(unittest.TestCase):
    def compile_cases(self):
        cases = "".join(crank_case(bits, signed) for bits in ADD for signed in (False, True))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text('import "base:simd"\n' + cases + 'fn main() {}\n', encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
        return checker

    def test_float_operations(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text('import "base:simd"\n' + float_case(32) + float_case(64) + 'fn main() {}\n')
            _, checker, diagnostics, _ = compile_path(source)
            self.assertEqual(diagnostics, [])
            path = source.parent / "module.wasm"
            with self.assertRaisesRegex(ValueError, "must be a bool"):
                build(checker, folder, experimental_float_v128="false")
            with self.assertRaisesRegex(ValueError, "hosted core"):
                build(checker, folder, experimental_float_v128=True, wasi=True)
            _, manifest = build(checker, folder, wasm_simd=False)
            scalar = path.read_bytes()
            build(checker, folder, experimental_simd=True)
            self.assertEqual(path.read_bytes(), scalar)
            _, vector_manifest = build(checker, folder, experimental_float_v128=True, build_facts=True)
            self.assertEqual(manifest, vector_manifest)
            vector = path.read_bytes()
            facts = json.loads((source.parent / "build.json").read_text())["wasm"]
            self.assertTrue(facts["experimental_float_v128"])
            self.assertTrue(facts["simd128"])
            self.assertNotIn(b"target_features", scalar)
            self.assertIn(b"target_features", vector)
            with self.assertRaisesRegex(ValueError, "Unpriced SIMD instruction"):
                profile.instrument(vector, simd_model=None)
            counts = sum((ops for _, ops in body_counts(vector)), Counter())
            for splat, replace, extract, ne in ((0x13, 0x20, 0x1f, 0x42), (0x14, 0x22, 0x21, 0x48)):
                self.assertEqual([counts[op] for op in (splat, replace, extract, ne)], [1, 1, 3, 2])
            if shutil.which("llvm-objdump"):
                report = inventory(path, True, candidate_prices(), by_index=True)
                self.assertEqual(report["candidate_simd_static_cost"], report["static_occurrences"])
            if shutil.which("node"):
                for binary in (scalar, vector):
                    result = subprocess.run(["node", "--input-type=module", "-e", RUN_FLOAT],
                                            input=binary, capture_output=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_build_rejects_unsupported_modes_and_omits_unused_feature(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text("fn main() {}\n")
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            output = path.parent / "out"
            for options in ({"wasi": True}, {"component": True}, {"profile": "freestanding"}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "hosted core"):
                    build(checker, output, experimental_simd=True, **options)
            with self.assertRaisesRegex(ValueError, "must be a bool"):
                build(checker, output, experimental_simd="false")
            self.assertFalse(output.exists())
            build(checker, output)
            scalar = (output / "module.wasm").read_bytes()
            build(checker, output, experimental_simd=True, build_facts=True)
            self.assertEqual(scalar, (output / "module.wasm").read_bytes())
            facts = json.loads((output / "build.json").read_text())["wasm"]
            self.assertTrue(facts["experimental_simd"])
            self.assertFalse(facts["simd128"])

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_integer_operations(self):
        checker = self.compile_cases()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "module.wasm"
            _, manifest = build(checker, folder, experimental_simd=True, build_facts=True)
            vector = path.read_bytes()
            self.assertIn(b"target_features", vector)
            self.assertTrue(json.loads((path.parent / "build.json").read_text())["wasm"]["simd128"])
            _, original = build(checker, folder, wasm_simd=False)
            scalar = path.read_bytes()
            self.assertNotIn(b"target_features", scalar)
            build(checker, folder, experimental_simd=False)
            self.assertEqual(path.read_bytes(), scalar)
        with self.assertRaisesRegex(ValueError, "experimental_v128"):
            DirectWasmBackend(checker, experimental_v128="false")
        self.assertEqual(manifest, original)
        with self.assertRaisesRegex(ValueError, "Unpriced SIMD instruction"):
            profile.instrument(vector, simd_model=None)
        # Each shape has eight conversions, eight comparisons, two adds,
        # three splats, two extracts and one replacement.
        expected = Counter({0x00: 8 * 31, 0x0b: 8 * 14, 0x53: 8 * 8})
        for opcode in ADD.values():
            expected[opcode] = 4
        for opcode in (0x24, 0x2e, 0x38, 0xd7):  # ne
            expected[opcode] = 16
        for opcode in (0x0f, 0x10, 0x11, 0x12):  # splat
            expected[opcode] = 6
        for opcode in (0x17, 0x1a, 0x1c, 0x1e):  # replace_lane
            expected[opcode] = 2
        expected.update({0x15: 2, 0x16: 2, 0x18: 2, 0x19: 2, 0x1b: 4, 0x1d: 4})
        for binary, counts in ((scalar, Counter()), (vector, expected)):
            self.assertEqual(sum((ops for _, ops in body_counts(binary)), Counter()), counts)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", RUN_CRANK, "vector" if counts else "scalar"],
                input=binary, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())

    @unittest.skipUnless(shutil.which("llvm-objdump"), "LLVM objdump is not installed")
    def test_integer_disassembly(self):
        vector, _ = DirectWasmBackend(self.compile_cases(), experimental_v128=True).generate()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "vector.wasm"
            path.write_bytes(vector)
            prices = candidate_prices()
            report = inventory(path, True, prices, by_index=True)
        self.assertIn("Unpriced SIMD instruction", report["enforcement"])
        self.assertEqual(report["candidate_simd_static_cost"], report["static_occurrences"])
        self.assertEqual(coverage({"integer": report}, prices)[0], [])
        expected = {"v128.load", "v128.store", "v128.any_true"}
        for bits in ADD:
            shape = f"i{bits}x{128 // bits}"
            operations = ["splat", "replace_lane", "ne", "add"]
            operations.extend(["extract_lane_s", "extract_lane_u"] if bits < 32 else ["extract_lane"])
            expected.update(f"{shape}.{op}" for op in operations)
        self.assertEqual({key.split()[1] for key in report["opcodes"]}, expected)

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
