import {readFileSync} from "node:fs";

const request = JSON.parse(readFileSync(0, "utf8"));
const bytes = readFileSync(process.argv[2]);
const measured = request.mode === "measure";
const now = process.hrtime.bigint;
const started = measured ? now() : 0n;
const module = new WebAssembly.Module(bytes);
const compiled = measured ? now() : 0n;
const imports = WebAssembly.Module.imports(module);
if (imports.length !== 0) throw new Error(`unexpected Wasm imports: ${JSON.stringify(imports)}`);
const instantiateStarted = measured ? now() : 0n;
const instance = new WebAssembly.Instance(module);
const instantiated = measured ? now() : 0n;
const checksum = instance.exports.uni_checksum;
if (typeof checksum !== "function") throw new Error("missing Wasm uni_checksum function");

function check(actual, seed, count, expected) {
    if (actual !== expected) {
        throw new Error(`checksum(${seed}, ${count}) = ${actual}; expected ${expected}`);
    }
}

function clockStepNs() {
    let before = now();
    let smallest = Infinity;
    for (let i = 0; i < 256; ++i) {
        const after = now();
        if (after > before) smallest = Math.min(smallest, Number(after - before));
        before = after;
    }
    return smallest;
}

if (request.mode === "verify") {
    if (instance.exports.uni_run() !== 0) throw new Error("kernel self-check failed");
    for (const [seed, count, expected] of request.vectors) {
        check(checksum(seed, count) >>> 0, seed, count, expected);
    }
    console.log(JSON.stringify({checked: request.vectors.length, imports}));
} else if (measured) {
    const [seed, count, expected] = request.vector;
    const firstStarted = now();
    const first = checksum(seed, count) >>> 0;
    const firstFinished = now();
    check(first, seed, count, expected);
    for (let i = 0; i < request.warmups; ++i) {
        check(checksum(seed, count) >>> 0, seed, count, expected);
    }
    const outputs = new Uint32Array(request.calls);
    const warmStarted = now();
    for (let i = 0; i < outputs.length; ++i) {
        outputs[i] = checksum(seed, count);
    }
    const warmFinished = now();
    for (const actual of outputs) check(actual, seed, count, expected);

    console.log(JSON.stringify({
        node_compile_ns: Number(compiled - started),
        node_instantiate_ns: Number(instantiated - instantiateStarted),
        first_call_ns: Number(firstFinished - firstStarted),
        warm_batch_ns: Number(warmFinished - warmStarted),
        warm_calls: outputs.length,
        checksum: first,
        observed_clock_step_ns: clockStepNs(),
    }));
} else {
    throw new Error(`unknown runner mode: ${request.mode}`);
}
