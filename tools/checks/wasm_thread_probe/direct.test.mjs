import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {test} from 'node:test';
import {isMainThread, parentPort, threadId, Worker, workerData} from 'node:worker_threads';

const page = 65536;
const timeout = 5_000_000_000n;
const count = 1, arrivals = 2, sum = 3, callerTicket = 4, workerTicket = page / 4 + 4, gate = 5;
const pending = 1, running = 2, done = 3;
const ticket = (generation, phase) => generation * 4 + phase;

if (!isMainThread) {
    const {module, memory} = workerData;
    const words = new Int32Array(memory.buffer);
    const guest = new WebAssembly.Instance(module, {env: {memory}}).exports;
    assert.equal(guest.claim_stack(0), 0);
    assert.equal(guest.claim_stack(1), 1);
    parentPort.postMessage(threadId);
    parentPort.on('message', ({generation, first, stall}) => {
        if (stall) assert.notEqual(Atomics.wait(words, gate, 0, 5000), 'timed-out');
        try {
            const result = guest.entry(generation, first, timeout);
            parentPort.postMessage({generation, result});
        } catch (error) {
            if (!(error instanceof WebAssembly.RuntimeError)) throw error;
            parentPort.postMessage({generation, result: 'trap'});
            parentPort.close();
        }
    });
} else {
    const load = name => new WebAssembly.Module(readFileSync(join(process.argv[2], name)));
    const scalar = load('direct-scalar.wasm');
    const module = load('direct-threaded.wasm');
    const framed = process.argv[3] === 'framed';
    const job = {name: 'contribution', kind: 'function'};
    assert.deepEqual(WebAssembly.Module.imports(scalar), []);
    assert.deepEqual(WebAssembly.Module.exports(scalar), framed ? [{name: 'memory', kind: 'memory'}, job] : [job]);
    if (framed) {
        // No public reset wrapper can send a worker back onto page zero.
        assert.deepEqual(WebAssembly.Module.exports(module), [
            {name: 'claim_stack', kind: 'function'}, {name: 'entry', kind: 'function'},
        ]);
    }
    assert.deepEqual(WebAssembly.Module.imports(module), [{module: 'env', name: 'memory', kind: 'memory'}]);
    const {contribution} = new WebAssembly.Instance(scalar).exports;
    function sequential(first, n) {
        let total = 0;
        for (let i = first; i < first + n; i++) {
            const value = contribution(i);
            assert.equal(value >>> 0, framed && i % 31 === 0 ? 1 : i * i + 1);
            total += value;
        }
        return total;
    }

    async function pair(check) {
        const memory = new WebAssembly.Memory({initial: 2, maximum: 2, shared: true});
        const words = new Int32Array(memory.buffer);
        const guest = new WebAssembly.Instance(module, {env: {memory}}).exports;
        assert.equal(guest.entry(1, 0, timeout), 0);
        assert.equal(guest.claim_stack(1), 0);
        assert.equal(guest.claim_stack(0), 1);
        assert.equal(words[count], 256);
        // A late instantiation or losing claim must not restore the passive image.
        words[count] = 257;
        const worker = new Worker(new URL(import.meta.url), {workerData: {module, memory}});
        const message = () => once(worker, 'message', {signal: AbortSignal.timeout(6000)});
        let previous = 0;
        function submit(generation) {
            assert(generation > previous && generation <= 65535);
            for (const slot of [callerTicket, workerTicket]) {
                assert.equal(Atomics.load(words, slot), previous ? ticket(previous, done) : 0);
            }
            Atomics.store(words, arrivals, 0);
            Atomics.store(words, sum, 0);
            for (const slot of [callerTicket, workerTicket]) {
                Atomics.store(words, slot, ticket(generation, pending));
            }
            previous = generation;
        }
        async function peer(generation, first, stall = false) {
            const reply = message();
            worker.postMessage({generation, first, stall});
            const [report] = await reply;
            assert.equal(report.generation, generation);
            return report.result;
        }
        try {
            const [id] = await message();
            assert(id > 0 && id === worker.threadId);
            assert.equal(words[count], 257);
            await check({words, guest, submit, peer});
        } finally {
            await worker.terminate();
            assert.equal(worker.threadId, -1);
        }
    }

    test('Direct Wasm pairs keep disjoint live frames and reject old and duplicate jobs', () =>
        pair(async ({words, guest, submit, peer}) => {
            const n = words[count];
            let previous = 0;
            for (const generation of [...Array.from({length: 32}, (_, i) => i + 1), 65535]) {
                submit(generation);
                if (!previous) {
                    assert.equal(guest.entry(generation, 0, -1n), 0);
                    assert.equal(guest.entry(generation, 0, timeout + 1n), 0);
                    for (const invalid of [0, 1, 1025]) {
                        words[count] = invalid;
                        assert.equal(guest.entry(generation, 0, 0n), 0);
                    }
                    words[count] = n;
                }
                assert.equal(await peer(previous, 0), 0);
                assert.equal(guest.entry(generation + 2 ** 30, 0, timeout), 0);
                assert.equal(words[sum], 0);
                const start = generation % 37;
                const right = peer(generation, start + n);
                assert.equal(guest.entry(generation, start, timeout), page - 16);
                assert.equal(await right, 2 * page - 16);
                assert.equal(await peer(generation, 0), 0);
                assert.equal(words[arrivals], 2);
                assert.equal(words[sum], sequential(start, 2 * n));
                if (framed) {
                    // Inspect after both replies. The last call left three
                    // 64-word arrays below the ticket wrapper on each page.
                    for (const [top, last] of [[page, start + n - 1], [2 * page, start + 2 * n - 1]]) {
                        const stack = words.subarray((top - page + 1024) / 4, (top - 16) / 4);
                        let end = stack.lastIndexOf(last + 2) + 1;
                        assert(end >= 3 * 64);
                        for (let depth = 2; depth >= 0; depth--, end -= 64) {
                            assert(stack.subarray(end - 64, end).every(x => x === last + depth));
                        }
                    }
                }
                previous = generation;
            }
            assert.equal(words[callerTicket], ticket(65535, done));
            assert.equal(words[workerTicket], ticket(65535, done));
            assert.throws(() => submit(65536));
        }));

    test('Direct Wasm timeout retires a delayed job without replay', () =>
        pair(async ({words, guest, submit, peer}) => {
            submit(1);
            const delayed = peer(1, 17, true);
            assert.equal(guest.entry(1, 7, 10_000_000n), -1);
            assert.equal(Atomics.compareExchange(words, workerTicket, ticket(1, pending), 0), ticket(1, pending));
            Atomics.store(words, gate, 1);
            Atomics.notify(words, gate);
            assert.equal(await delayed, 0);
            assert.equal(words[arrivals], 1);
            assert.equal(words[sum], contribution(7));
        }));

    const traps = [['overflow', 65536]];
    if (framed) traps.push(['bounds', 61000], ['stack exhaustion', 60000]);
    for (const [kind, bad] of traps) {
        for (const trapOn of ['caller', 'worker']) {
            test(`Direct Wasm checked ${kind} on the ${trapOn} preserves partial effects`, () =>
                pair(async ({words, guest, submit, peer}) => {
                    // Both jobs publish one effect before either attempts
                    // its second call. Failure retires the whole pair.
                    assert.throws(() => contribution(bad), WebAssembly.RuntimeError);
                    const onWorker = trapOn === 'worker';
                    const base = onWorker ? page / 4 : 0;
                    words.fill(-1, base + 6, base + 1024 / 4);
                    submit(1);
                    const right = peer(1, onWorker ? bad - 1 : 7);
                    if (onWorker) {
                        assert.equal(guest.entry(1, 7, timeout), page - 16);
                        assert.equal(await right, 'trap');
                    } else {
                        assert.throws(() => guest.entry(1, bad - 1, timeout), WebAssembly.RuntimeError);
                        assert.equal(await right, 2 * page - 16);
                    }
                    assert.equal(words[onWorker ? workerTicket : callerTicket], ticket(1, running));
                    assert.equal(words[onWorker ? callerTicket : workerTicket], ticket(1, done));
                    assert.throws(() => submit(2));
                    assert.equal(words[sum], (sequential(7, words[count]) + contribution(bad - 1)) | 0);
                    assert(words.subarray(base + 6, base + 1024 / 4).every(x => x === -1));
                    if (kind === 'stack exhaustion') {
                        // The guard stopped the next 256-byte array. Recursion
                        // really did reach the last complete frame on this page.
                        assert(words[base + 1280 / 4] > bad);
                    }
                }));
        }
    }
}
