// A single untimed check of representative operations in each probe binary.
import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
for (const path of process.argv.slice(2)) {
    const binary = readFileSync(path);
    assert(WebAssembly.validate(binary), path);
    const {exports: guest} = new WebAssembly.Instance(new WebAssembly.Module(binary));
    const start = 1024;
    const inputA = new Uint32Array(guest.memory.buffer, start, 4);
    const inputB = new Uint32Array(guest.memory.buffer, start + 16, 4);
    const output = new Uint32Array(guest.memory.buffer, start + 32, 4);
    inputA.set([0xffffffff, 0, 1, 123]);
    inputB.set([1, 2, 0xffffffff, 456]);
    guest.u32x4_wrapping_add(start + 32, start, start + 16);
    assert.deepEqual([...output], [0, 2, 0, 579], path);
    guest.u32x4_replace(start + 32, start, 7);
    assert.deepEqual([...output], [0xffffffff, 0, 1, 7], path);
    assert.equal(inputA[3], 123, path);
    assert.equal(guest.u32x4_extract(start + 32), 7, path);
    const floatA = new Float32Array(guest.memory.buffer, start, 4);
    const floatB = new Float32Array(guest.memory.buffer, start + 16, 4);
    floatA.set([0, 1, 2, 3]);
    floatB.set([-0, 1, 2, 3]);
    assert.equal(guest.f32x4_equal(start, start + 16), 1, path);
    assert.equal(guest.f32x4_unequal(start, start + 16), 0, path);
    floatA[2] = NaN;
    floatB[2] = NaN;
    assert.equal(guest.f32x4_equal(start, start + 16), 0, path);
    assert.equal(guest.f32x4_unequal(start, start + 16), 1, path);
    // Enough independent lanes to exercise the vectorized body of ordinary loops.
    const n = 64;
    for (const [View, operation, result] of [
        [Uint32Array, guest.ambient_u32_add, i => 4 * (i + 1) + 2],
        [Float32Array, guest.ambient_f32_div, i => 2 * (i + 1)],
        [Float64Array, guest.ambient_f64_div, i => 2 * (i + 1)],
    ]) {
        const bytes = n * View.BYTES_PER_ELEMENT;
        const a = new View(guest.memory.buffer, start, n);
        const b = new View(guest.memory.buffer, start + bytes, n);
        const out = new View(guest.memory.buffer, start + 2 * bytes, n);
        for (let i = 0; i < n; ++i) {
            a[i] = 4 * (i + 1);
            b[i] = 2;
        }
        operation(out.byteOffset, a.byteOffset, b.byteOffset, n);
        assert.deepEqual([...out], Array.from({length: n}, (_, i) => result(i)), path);
    }
    console.log(`${path}: validation, wrap, replacement/extract, signed-zero, NaN equality and ordinary loops passed`);
}
