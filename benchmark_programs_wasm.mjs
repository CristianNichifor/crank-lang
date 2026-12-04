// Fresh process and fresh instance for each invocation. stdin/stdout of the
// guest are bytes; stdout of this driver is one JSON measurement record.
const nodeEntry = performance.now();
const {readFileSync} = await import('node:fs');
const {instantiate} = await import('./wasm-runtime.mjs');
const binary = readFileSync(process.argv[2]);
const input = readFileSync(0);
let offset = 0;
const output = [];
const start = performance.now();
const module = new WebAssembly.Module(binary);
const compiled = performance.now();
const instance = await instantiate(module, text => { output.push(Buffer.from(text)); }, {
    read(target) {
        const count = Math.min(input.length - offset, target.length);
        target.set(input.subarray(offset, offset + count));
        offset += count;
        return count;
    },
    write(bytes) { output.push(Buffer.from(bytes)); return 0; },
});
const ready = performance.now();
const status = instance.exports.uni_run();
const finished = performance.now();
process.stdout.write(JSON.stringify({
    status, stdout_base64: Buffer.concat(output).toString('base64'), consumed_bytes: offset,
    node_start_to_entry_ms: nodeEntry, adapter_load_and_read_ms: start - nodeEntry,
    compile_ms: compiled - start, instantiate_ms: ready - compiled, guest_ms: finished - ready,
}));
