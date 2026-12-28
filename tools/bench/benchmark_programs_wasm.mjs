// Fresh process and fresh instance for each invocation. stdin/stdout of the
// guest are bytes; stdout of this driver is one JSON measurement record.
const nodeEntry = performance.now();
const {readFileSync, writeSync} = await import('node:fs');
const {instantiate, nodeRandomFill} = await import('../../runtime/js/wasm-runtime.mjs');
// MODULE -- [ARG ...] opts into the same Node file host as wasm-call.mjs.
// Use a fresh case directory and an absolute module path. The parent stages
// inputs and checks the final directory. The guest clock includes all file
// calls, including sync. Directory support follows the platform adapter.
// This mode runs once, since rewinding stdin would not undo file changes.
const fileCase = process.argv[3] === '--';
const warmups = fileCase ? 0 : Number(process.argv[3] ?? 0);
if (!Number.isSafeInteger(warmups) || warmups < 0 ||
    (!fileCase && process.argv.length !== 3 && (process.argv.length !== 6 || !Number.isInteger(Number(process.argv[4]))))) {
    throw new Error('Expected MODULE [WARMUPS STATUS BASE64] or MODULE -- [ARG ...]');
}
const files = fileCase ? (await import('../../runtime/js/wasm-node-files.mjs')).nodeFiles : undefined;
const args = fileCase ? process.argv.slice(4) : [];
const binary = readFileSync(process.argv[2]);
const input = readFileSync(0);
let offset = 0;
const output = [];
const start = performance.now();
const module = new WebAssembly.Module(binary);
const compiled = performance.now();
const instance = await instantiate(module, text => { output.push(Buffer.from(text)); }, {
    randomFill: nodeRandomFill, files, args,
    read(target) {
        const count = Math.min(input.length - offset, target.length);
        target.set(input.subarray(offset, offset + count));
        offset += count;
        return count;
    },
    write(bytes) { output.push(Buffer.from(bytes)); return 0; },
    // As for a native program, its standard error is this process's.
    error(bytes) { try { for (let n = 0; n < bytes.length;) n += writeSync(2, bytes, n); return 0; } catch { return -1; } },
});
const ready = performance.now();
// Optional warm mode uses the same module, instance, adapter and input bytes.
// Check each preliminary invocation before resetting the host stream cursors.
for (let i = 0; i < warmups; i++) {
    const status = instance.exports.uni_run();
    if (status !== Number(process.argv[4]) || offset !== input.length ||
        Buffer.concat(output).toString('base64') !== process.argv[5]) {
        throw new Error(`warmup ${i + 1} differed from the oracle`);
    }
    offset = 0;
    output.length = 0;
}
const callStart = performance.now();
const status = instance.exports.uni_run();
const finished = performance.now();
process.stdout.write(JSON.stringify({
    status, stdout_base64: Buffer.concat(output).toString('base64'), consumed_bytes: offset,
    node_start_to_entry_ms: nodeEntry, adapter_load_and_read_ms: start - nodeEntry,
    compile_ms: compiled - start, instantiate_ms: ready - compiled, guest_ms: finished - callStart,
}));
