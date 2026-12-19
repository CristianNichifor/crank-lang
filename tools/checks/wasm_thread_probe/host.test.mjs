import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {Worker} from 'node:worker_threads';

const output = new URL('../../../outputs/wave2/wasm-thread-probe/', import.meta.url);
const pages = 4;
const stateAddress = 65536;
const workerStackTop = 3 * 65536;
const iterations = 1000;
const expected = iterations * (iterations + 1);
const timeout = 5_000_000_000n;
const phase = {idle: 0, pending: 2, running: 3, completed: 4, cancelled: 5, local: 6};
const phaseWord = 5;
const gate = 6;
const partialReady = 7;

function state(memory) {
    return new Int32Array(memory.buffer, stateAddress, 8);
}

function sharedMemory(maximum = pages) {
    return new WebAssembly.Memory({initial: pages, maximum, shared: true});
}

const threaded = new WebAssembly.Module(readFileSync(new URL('threaded.wasm', output)));
const scalar = new WebAssembly.Module(readFileSync(new URL('scalar.wasm', output)));

async function runThreaded(mode, wait = timeout, memory = sharedMemory()) {
    const words = state(memory);
    const workers = [];
    const reports = [];
    const errors = [];
    const guest = new WebAssembly.Instance(threaded, {
        env: {
            memory,
            start_worker(start, argument) {
                assert.equal(start, 1);
                assert.equal(argument, stateAddress);
                if (mode === 'refused') return -1;
                let worker;
                try {
                    worker = new Worker(new URL('worker.mjs', import.meta.url), {
                        workerData: {module: threaded, memory, argument, workerStackTop, mode},
                    });
                } catch {
                    return -1;
                }
                worker.on('error', error => errors.push(error));
                workers.push(worker);
                if (mode !== 'stall') {
                    reports.push(new Promise(resolve => {
                        worker.once('message', resolve);
                        worker.once('error', error => resolve({error: String(error)}));
                        worker.once('exit', code => resolve({error: `Worker exited before report (${code})`}));
                    }));
                }
                if (mode === 'running' || mode === 'finishing' || mode === 'cancel-running') {
                    // Ensure the worker has actually performed its chosen effects before
                    // timing out its accepted job. The barrier is test-only.
                    assert.notEqual(Atomics.wait(words, partialReady, 0, 5000), 'timed-out');
                    assert.equal(Atomics.load(words, partialReady), 1);
                    // A second entry cannot claim an in-progress job.
                    assert.equal(guest.worker_entry(argument, 0), 0);
                    const busy = [...words];
                    assert.equal(guest.run_jobs(argument, 9, 0n), -2);
                    assert.deepEqual([...words], busy);
                    if (mode === 'cancel-running')
                        assert.equal(guest.cancel_peer(argument), 1);
                }
                return worker.threadId;
            },
        },
    }).exports;
    const callerStack = guest.__stack_pointer.value;
    const callerSlotAddress = stateAddress + 8 * 4;
    guest.stack_slot(callerSlotAddress);
    const callerSlot = new Uint32Array(memory.buffer, callerSlotAddress, 1)[0];
    let result, workerReports, beforeRelease;
    try {
        result = guest.run_jobs(stateAddress, iterations, wait);
        if (mode === 'late' || mode === 'running' || mode === 'finishing') {
            beforeRelease = [...words];
            // Let the delayed worker attempt entry or finish after cancellation.
            // Keep the memory and stack regions reserved until it exits.
            Atomics.store(words, gate, 1);
            Atomics.notify(words, gate);
        }
        if (mode !== 'stall' && mode !== 'refused') {
            // A successful guest completion alone does not establish worker
            // teardown. Wait for the worker's report with a separate deadline.
            let timer;
            try {
                workerReports = await Promise.race([
                    Promise.all(reports),
                    new Promise((_, reject) => {
                        timer = setTimeout(() => reject(new Error('Worker report timed out')), 5000);
                    }),
                ]);
            } finally {
                clearTimeout(timer);
            }
        }
    } finally {
        await Promise.all(workers.map(worker => worker.terminate()));
    }
    assert.deepEqual(errors, []);
    assert.ok(workers.every(worker => worker.threadId === -1));
    const terminal = [...words];
    assert.equal(guest.cancel_peer(stateAddress), 0);
    assert.equal(guest.worker_entry(stateAddress, 0), 0);
    assert.equal(guest.run_jobs(stateAddress, 9, 0n), -2);
    assert.deepEqual([...words], terminal);
    // Only the owning host knows that worker termination has finished.
    Atomics.store(words, phaseWord, phase.idle);
    assert.equal(guest.__stack_pointer.value, callerStack);
    return {result, state: terminal, beforeRelease, workerReports, started: workers.length, callerStack, callerSlot};
}

test('threaded module executes on a real worker and caller', async () => {
    const run = await runThreaded('normal');
    assert.equal(run.result, expected);
    assert.deepEqual(run.state, [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
    assert.equal(run.started, 1);
    assert.equal(run.workerReports.length, 1);
    assert.equal(run.workerReports[0].error, undefined);
    assert.equal(run.workerReports[0].completed, 1);
    assert.ok(run.workerReports[0].threadId > 0);
    assert.equal(run.workerReports[0].stack, workerStackTop);
    assert.notEqual(run.callerStack, workerStackTop);
    assert.ok(run.callerSlot >= run.callerStack - 16384 && run.callerSlot < run.callerStack);
    assert.ok(run.workerReports[0].slot >= workerStackTop - 16384 &&
        run.workerReports[0].slot < workerStackTop);
    assert.ok(run.callerStack < workerStackTop - 16384);
});

test('refused worker startup replays both jobs on the caller', async () => {
    const run = await runThreaded('refused');
    assert.equal(run.result, expected);
    assert.deepEqual(run.state, [expected, iterations, 0, 2 * iterations, 0, phase.local, 0, 0]);
    assert.equal(run.started, 0);
});

test('claimed work is joined even if the host reports refusal', () => {
    const memory = sharedMemory();
    let guest;
    guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, argument) {
            assert.equal(guest.worker_entry(argument, 0), 1);
            return -1;
        },
    }}).exports;
    assert.equal(guest.worker_entry(stateAddress, 0), 0);
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), expected);
    assert.deepEqual([...state(memory)], [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
});

test('cancellation wins over a simultaneous host refusal', () => {
    const memory = sharedMemory();
    const guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, argument) {
            assert.equal(guest.cancel_peer(argument), 1);
            assert.equal(guest.cancel_peer(argument), 0);
            return -1;
        },
    }}).exports;
    assert.equal(guest.cancel_peer(stateAddress), 0);
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), -1);
    assert.deepEqual([...state(memory)], [expected / 2, iterations, 0, iterations, 2, phase.cancelled, 1, 0]);
});

test('accepted startup failure wakes the caller without replay', async () => {
    const run = await runThreaded('startup-failure');
    assert.equal(run.result, -1);
    assert.deepEqual(run.state, [expected / 2, iterations, 0, iterations, 2, phase.cancelled, 1, 0]);
    assert.equal(run.workerReports[0].completed, 0);
});

test('host cancellation wakes a running peer and survives early notification', async () => {
    const run = await runThreaded('cancel-running');
    assert.equal(run.result, -1);
    assert.deepEqual(run.state, [expected / 2 + 1, iterations, 1, iterations, 2, phase.cancelled, 1, 1]);
    assert.equal(run.workerReports[0].completed, 0);
});

test('accepted but stalled worker times out without replaying work', async () => {
    const run = await runThreaded('stall', 200_000_000n);
    assert.equal(run.result, -1);
    assert.deepEqual(run.state, [expected / 2, iterations, 0, iterations, 0, phase.cancelled, 0, 0]);
    assert.equal(run.started, 1);
});

test('late startup cannot claim a cancelled job', async () => {
    const run = await runThreaded('late', 0n);
    assert.equal(run.result, -1);
    assert.deepEqual(run.beforeRelease, [expected / 2, iterations, 0, iterations, 0, phase.cancelled, 0, 0]);
    assert.deepEqual(run.state, [expected / 2, iterations, 0, iterations, 0, phase.cancelled, 1, 0]);
    assert.equal(run.started, 1);
    assert.equal(run.workerReports[0].completed, 0);
    assert.ok(run.workerReports[0].threadId > 0);
});

test('running cancellation preserves its partial effect and rejects completion', async () => {
    const run = await runThreaded('running', 0n);
    assert.equal(run.result, -1);
    assert.deepEqual(run.beforeRelease, [expected / 2 + 1, iterations, 1, iterations, 0, phase.cancelled, 0, 1]);
    assert.deepEqual(run.state, [expected / 2 + 1, iterations, 1, iterations, 0, phase.cancelled, 1, 1]);
    assert.equal(run.started, 1);
    assert.equal(run.workerReports[0].completed, 0);
    assert.ok(run.workerReports[0].threadId > 0);
});

test('cancellation wins against delayed completion publication', async () => {
    const run = await runThreaded('finishing', 0n);
    assert.equal(run.result, -1);
    assert.deepEqual(run.beforeRelease, [expected, iterations, iterations, iterations, 0, phase.cancelled, 0, 1]);
    assert.deepEqual(run.state, [expected, iterations, iterations, iterations, 0, phase.cancelled, 1, 1]);
    assert.equal(run.started, 1);
    assert.equal(run.workerReports[0].completed, 0);
    assert.ok(run.workerReports[0].threadId > 0);
});

test('reuse a cancelled job slot only after worker teardown', async () => {
    const memory = sharedMemory();
    const cancelled = await runThreaded('running', 0n, memory);
    assert.equal(cancelled.result, -1);
    assert.equal(cancelled.workerReports[0].completed, 0);
    const fresh = await runThreaded('normal', timeout, memory);
    assert.equal(fresh.result, expected);
    assert.equal(fresh.workerReports[0].completed, 1);
    assert.deepEqual(fresh.state, [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
});

test('shared memory compatibility and scalar fallback', () => {
    assert.deepEqual(WebAssembly.Module.imports(threaded), [
        {module: 'env', name: 'memory', kind: 'memory'},
        {module: 'env', name: 'start_worker', kind: 'function'},
    ]);
    const env = {start_worker: () => -1};
    assert.throws(() => new WebAssembly.Instance(threaded, {env: {memory: sharedMemory()}}),
        WebAssembly.LinkError);
    assert.throws(() => new WebAssembly.Instance(threaded, {env: {
        ...env, memory: new WebAssembly.Memory({initial: pages, maximum: pages}),
    }}), WebAssembly.LinkError);
    assert.throws(() => new WebAssembly.Instance(threaded, {env: {
        ...env, memory: sharedMemory(pages + 1),
    }}), WebAssembly.LinkError);
    assert.deepEqual(WebAssembly.Module.imports(scalar), []);
    assert.ok(!WebAssembly.Module.exports(scalar).some(entry => entry.name === 'cancel_peer'));
    const guest = new WebAssembly.Instance(scalar).exports;
    assert.ok(guest.memory.buffer instanceof ArrayBuffer);
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), expected);
    assert.deepEqual([...state(guest.memory)], [expected, iterations, 0, 2 * iterations, 0, phase.local, 0, 0]);
});
