// Exercise the driver and real Node host without building a compiler fixture.
// Only the guest is substituted. The KV CI rows run both generated modules.
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const driver = new URL('./benchmark_programs_wasm.mjs', import.meta.url);

function run(t, guest, args, input) {
    const folder = mkdtempSync(join(tmpdir(), 'program driver '));
    t.after(() => rmSync(folder, {recursive: true, force: true}));
    const module = join(folder, 'empty.wasm');
    writeFileSync(module, Buffer.from('0061736d01000000', 'hex'));
    const cwd = mkdtempSync(join(folder, 'case '));
    writeFileSync(join(cwd, 's.kv'), 'old');
    const script = `
        import assert from 'node:assert/strict';
        WebAssembly.instantiate = (module, {env}) => {
            const memory = new WebAssembly.Memory({initial: 1});
            return {exports: {memory, uni_run: () => (${guest})(env)}};
        };
        await import(process.argv[1]);
    `;
    const result = spawnSync(process.execPath, ['--input-type=module', '--eval', script, '--',
                                               driver.href, module, ...args], {cwd, input, timeout: 10000});
    assert.ifError(result.error);
    return {cwd, ...result};
}

function record(result) {
    assert.equal(result.status, 0, result.stderr.toString());
    const row = JSON.parse(result.stdout);
    for (const key of ['node_start_to_entry_ms', 'adapter_load_and_read_ms', 'compile_ms', 'instantiate_ms', 'guest_ms']) {
        assert.ok(Number.isFinite(row[key]) && row[key] >= 0, key);
    }
    return row;
}

test('guest arguments and appends use the case directory and preserve stderr and consumption', {
    skip: process.platform !== 'linux' && process.platform !== 'darwin',
}, t => {
    const result = run(t, env => {
        const size = env.args(0, 100);
        assert.equal(env.write_bytes(0, size), 0);
        const file = env.dir_create(-1, 0, 4, 2);
        assert.ok(file >= 0);
        const read = env.read(128, 2);
        assert.equal(env.file_write(file, 128, read), 0);
        assert.equal(env.file_sync(file), 0);
        assert.equal(env.file_close(file), 0);
        assert.equal(env.write_error(128, read), 0);
        return 2;
    }, ['--', 's.kv', 'batch', 'two words', ''], Buffer.from([255, 0, 7]));
    const row = record(result);
    assert.equal(row.status, 2);
    assert.equal(row.consumed_bytes, 2);
    assert.deepEqual(Buffer.from(row.stdout_base64, 'base64'), Buffer.from('s.kv\0batch\0two words\0\0'));
    assert.deepEqual(result.stderr, Buffer.from([255, 0]));
    assert.deepEqual(readdirSync(result.cwd), ['s.kv']);
    assert.deepEqual(readFileSync(join(result.cwd, 's.kv')), Buffer.concat([Buffer.from('old'), result.stderr]));
});

test('legacy cold and warm runs reset streams and have no file adapter', t => {
    const input = Buffer.from([0, 97, 255]);
    const expected = input.toString('base64');
    function echo(env) {
        assert.equal(env.args(0, 10), 0);
        assert.equal(env.dir_create(-1, 0, 0, 0), -2);
        return env.write_bytes(0, env.read(0, 100));
    }
    for (const args of [[], ['2', '0', expected]]) {
        const row = record(run(t, echo, args, input));
        assert.equal(row.status, 0);
        assert.equal(row.consumed_bytes, input.length);
        assert.equal(row.stdout_base64, expected);
    }
    const wrong = run(t, echo, ['1', '0', 'wrong'], input);
    assert.notEqual(wrong.status, 0);
    assert.match(wrong.stderr.toString(), /warmup 1 differed/);
});

test('an omitted separator cannot silently drop guest arguments', t => {
    const result = run(t, () => 0, ['s.kv', 'batch'], '');
    assert.notEqual(result.status, 0);
    assert.match(result.stderr.toString(), /Expected MODULE/);
});
