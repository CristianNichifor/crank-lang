// Exercise the same import-free Direct Wasm modules whose opcodes were counted.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

for (const path of process.argv.slice(2)) {
    const module = new WebAssembly.Module(readFileSync(path));
    assert.deepEqual(WebAssembly.Module.imports(module), []);
    const {exports: guest} = new WebAssembly.Instance(module);
    for (const rounds of [0n, 1n, 17n, 1n, 0n]) {
        assert.equal(guest.verify(rounds), rounds, path);
    }
    for (const bits of [8, 16]) {
        const extract = guest[`extract_i${bits}`];
        for (const x of [-(2 ** (bits - 1)), -1, 0, 2 ** (bits - 1) - 1]) {
            assert.equal(extract(x), x, `${path} extract_i${bits}`);
        }
    }
    for (const x of [0, 0x80000000, 0x7f800001, 0x7fc00001]) {
        assert.equal(guest.extract_f32(x) >>> 0, x, `${path} extract_f32`);
    }
    for (const x of [0n, 0x8000000000000000n, 0x7ff0000000000001n, 0x7ff8000000000001n]) {
        assert.equal(BigInt.asUintN(64, guest.extract_f64(x)), x, `${path} extract_f64`);
    }
    for (const bits of [8, 16, 32, 64]) {
        const compare = guest[`compare_u${bits}`];
        const max = (1n << BigInt(bits)) - 1n;
        const lane = value => bits === 64 ? value : Number(value);
        for (const [x, y] of [[0n, 0n], [0n, max], [max, max], [max, max - 1n]]) {
            assert.equal(compare(lane(x), lane(y)), Number(x === y), `${path} compare_u${bits}`);
        }
    }
    for (const [bits, zero, sign, nan] of [
        [32, 0, 0x80000000, 0x7fc00001],
        [64, 0n, 0x8000000000000000n, 0x7ff8000000000001n],
    ]) {
        const compare = guest[`compare_f${bits}`];
        assert.equal(compare(zero, sign), 1, `${path} f${bits} signed zero`);
        assert.equal(compare(zero, nan), 0, `${path} f${bits} NaN in last lane`);
        assert.equal(compare(nan, nan), 0, `${path} f${bits} NaN self-comparison`);
    }
    const at = guest.crank_alloc(48);
    assert.notEqual(at, 0);
    for (const [View, bits] of [[Uint8Array, 8], [Uint16Array, 16],
                                [Uint32Array, 32], [BigUint64Array, 64]]) {
        const n = 128 / bits;
        const max = (1n << BigInt(bits)) - 1n;
        const lane = value => bits === 64 ? value : Number(value);
        const left = Array.from({length: n}, (_, i) => lane(i === 0 ? max : (max >> 1n) - BigInt(i - 1)));
        const right = Array.from({length: n}, (_, i) => lane(BigInt(2 * i + 1)));
        const expected = left.map((x, i) => lane((BigInt(x) + BigInt(right[i])) & max));
        const read = offset => new View(guest.memory.buffer, at + offset, n);
        for (const prefix of ['i', 'u']) {
            read(0).set(left);
            read(16).set(right);
            read(32).fill(lane(42n));
            const name = `add_${prefix}${bits}`;
            guest[name](at, n, at + 16, n, at + 32, n);
            assert.deepEqual([...read(32)], expected, `${path} ${name}`);
            assert.deepEqual([...read(0)], left);
            assert.deepEqual([...read(16)], right);
        }
    }
    guest.crank_free(at);
    console.log(`${path}: 8 integer and 2 float shapes passed`);
}
