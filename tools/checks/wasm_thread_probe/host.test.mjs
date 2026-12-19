import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {once} from 'node:events';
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
function snapshot(words) {
    const values = [...words];
    values[phaseWord] &= 7;
    return values;
}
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

// The four-page fixture reserves page 0 for the caller, page 1 for state
// and observation words, and the final two pages for separate peer stacks.
// The host owns reservations even when a guest has already reported success.
function startPeer(memory, mode, token, module = threaded) {
    const reservations = new Int32Array(memory.buffer, stateAddress + 64, 2);
    for (let index = 0; index < reservations.length; ++index) {
        if (Atomics.compareExchange(reservations, index, 0, 1) !== 0) continue;
        const top = workerStackTop + index * 65536;
        let worker;
        try {
            worker = new Worker(new URL('worker.mjs', import.meta.url), {
                workerData: {module, memory, argument: stateAddress, workerStackTop: top, mode, token},
            });
        } catch (error) {
            // Construction failed synchronously. No instance can own this stack.
            Atomics.store(reservations, index, 0);
            throw error;
        }
        worker.once('exit', () => Atomics.store(reservations, index, 0));
        return worker;
    }
    return null;
}

async function runThreaded(mode, wait = timeout, memory = sharedMemory(), module = threaded) {
    const words = state(memory);
    const workers = [];
    const reports = [];
    const errors = [];
    const guest = new WebAssembly.Instance(module, {
        env: {
            memory,
            start_worker(start, argument) {
                assert.equal(start, 1);
                assert.equal(argument, stateAddress);
                if (mode === 'refused') return -1;
                let worker;
                try {
                    worker = startPeer(memory, mode, guest.generation(argument), module);
                    if (!worker) return -1;
                } catch {
                    return -1;
                }
                worker.on('error', error => errors.push(error));
                workers.push(worker);
                if (mode !== 'stall') {
                    reports.push(new Promise((resolve, reject) => {
                        worker.once('message', resolve);
                        worker.once('exit', code => reject(new Error(`Worker exited before report (${code})`)));
                    }));
                }
                if (mode === 'running' || mode === 'finishing' || mode === 'cancel-running') {
                    // Ensure the worker has actually performed its chosen effects before
                    // timing out its accepted job. The barrier is test-only.
                    assert.notEqual(Atomics.wait(words, partialReady, 0, 5000), 'timed-out');
                    assert.equal(Atomics.load(words, partialReady), 1);
                    // A second entry cannot claim an in-progress job.
                    assert.equal(guest.worker_entry(argument, guest.generation(argument), 0), 0);
                    const busy = [...words];
                    assert.equal(guest.run_jobs(argument, 9, 0n), -2);
                    assert.deepEqual([...words], busy);
                    if (mode === 'cancel-running')
                        assert.equal(guest.cancel_peer(argument, guest.generation(argument)), 1);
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
            beforeRelease = snapshot(words);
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
            } catch (error) {
                errors.push(error);
            } finally {
                clearTimeout(timer);
            }
        }
    } finally {
        await Promise.all(workers.map(worker => worker.terminate()));
    }
    assert.ok(workers.every(worker => worker.threadId === -1));
    const terminal = [...words];
    assert.equal(guest.cancel_peer(stateAddress, guest.generation(stateAddress)), 0);
    assert.equal(guest.worker_entry(stateAddress, guest.generation(stateAddress), 0), 0);
    assert.equal(guest.run_jobs(stateAddress, 9, 0n), -2);
    assert.deepEqual([...words], terminal);
    // Only the owning host knows that worker termination has finished.
    assert.equal(guest.release_slot(stateAddress, guest.generation(stateAddress)), 1);
    assert.equal(guest.__stack_pointer.value, callerStack);
    // A guest may already have published all effects when the host loses
    // its report. Only surface failure after teardown and slot retirement.
    if (errors.length) throw errors[0];
    return {result, state: snapshot(terminal), beforeRelease, workerReports, started: workers.length, callerStack, callerSlot};
}

test('threaded module executes on a real worker and caller', async () => {
    const run = await runThreaded('normal');
    assert.equal(run.result, expected);
    assert.deepEqual(run.state, [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
    assert.equal(run.started, 1);
    assert.equal(run.workerReports.length, 1);
    assert.equal(run.workerReports[0].completed, 1);
    assert.ok(run.workerReports[0].threadId > 0);
    assert.equal(run.workerReports[0].stack, workerStackTop);
    assert.notEqual(run.callerStack, workerStackTop);
    assert.ok(run.callerSlot >= run.callerStack - 16384 && run.callerSlot < run.callerStack);
    assert.ok(run.workerReports[0].slot >= workerStackTop - 16384 &&
        run.workerReports[0].slot < workerStackTop);
    assert.ok(run.callerStack < workerStackTop - 16384);
});

test('compiled Crank contribution agrees on worker, caller and scalar paths', async () => {
    const plain = new WebAssembly.Module(readFileSync(new URL('crank-scalar.wasm', output)));
    const module = new WebAssembly.Module(readFileSync(new URL('crank-threaded.wasm', output)));
    const scalarGuest = new WebAssembly.Instance(plain).exports;
    // Independent sum of i*i + 1 over the inclusive range 1..1000.
    const one = iterations * (iterations + 1) * (2 * iterations + 1) / 6 + iterations;
    assert.equal(scalarGuest.contribution(7), 50);
    assert.equal(scalarGuest.run_jobs(stateAddress, iterations, 0n), 2 * one);
    const memory = sharedMemory();
    const run = await runThreaded('normal', timeout, memory, module);
    assert.equal(run.result, 2 * one);
    assert.deepEqual(run.state, [2 * one, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
    assert.ok(run.workerReports[0].threadId > 0);
    assert.equal(run.workerReports[0].completed, 1);
    const refused = await runThreaded('refused', timeout, memory, module);
    assert.equal(refused.result, 2 * one);
    assert.deepEqual(refused.state, [2 * one, iterations, 0, 2 * iterations, 0, phase.local, 0, 0]);

    // The barrier isolates the peer's first Crank result (1*1 + 1).
    const partial = await runThreaded('cancel-running', timeout, memory, module);
    assert.equal(partial.result, -1);
    assert.deepEqual(partial.state, [one + 2, iterations, 1, iterations, 2, phase.cancelled, 1, 1]);
    assert.equal(partial.workerReports[0].completed, 0);
});

test('clean exit without a report fails after teardown without replay', async () => {
    const memory = sharedMemory();
    await assert.rejects(runThreaded('exit-before-report', timeout, memory), /Worker exited before report [(]0[)]/);
    const words = state(memory);
    assert.deepEqual(snapshot(words), [expected, iterations, iterations, iterations, 1, phase.idle, 0, 0]);
    assert.deepEqual([...new Int32Array(memory.buffer, stateAddress + 64, 2)], [0, 0]);
    // The failed submission is retired. A fresh generation may use its stack.
    const next = await runThreaded('normal', timeout, memory);
    assert.equal(next.result, expected);
    assert.equal(words[phaseWord] >>> 3, 2);
    assert.equal(next.workerReports[0].stack, workerStackTop);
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
            assert.equal(guest.worker_entry(argument, guest.generation(argument), 0), 1);
            return -1;
        },
    }}).exports;
    assert.equal(guest.worker_entry(stateAddress, guest.generation(stateAddress), 0), 0);
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), expected);
    assert.deepEqual(snapshot(state(memory)), [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
});

test('cancellation wins over a simultaneous host refusal', () => {
    const memory = sharedMemory();
    const guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, argument) {
            assert.equal(guest.cancel_peer(argument, guest.generation(argument)), 1);
            assert.equal(guest.cancel_peer(argument, guest.generation(argument)), 0);
            return -1;
        },
    }}).exports;
    assert.equal(guest.cancel_peer(stateAddress, guest.generation(stateAddress)), 0);
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), -1);
    assert.deepEqual(snapshot(state(memory)), [expected / 2, iterations, 0, iterations, 2, phase.cancelled, 1, 0]);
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

test('one worker reuses a slot across cancellation and delayed messages', async () => {
    const memory = sharedMemory();
    const words = state(memory);
    const worker = startPeer(memory, 'persistent');
    const id = worker.threadId;
    const guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, address) {
            const token = guest.generation(address);
            const pauseAfter = token % 3 === 0 ? 1 : 0;
            if (token > 1) {
                // Both delayed messages precede the legitimate entry in the same queue.
                worker.postMessage({token: token - 1, cancel: true});
                worker.postMessage({token: token - 1, pauseAfter: 0});
            }
            worker.postMessage({token, pauseAfter});
            if (pauseAfter) {
                assert.notEqual(Atomics.wait(words, partialReady, 0, 5000), 'timed-out');
                assert.equal(guest.cancel_peer(address, token - 1), 0);
                assert.equal(guest.release_slot(address, token), 0);
                assert.equal(guest.cancel_peer(address, token), 1);
            }
            return id;
        },
    }}).exports;
    try {
        for (let token = 1; token <= 32; ++token) {
            const stale = [];
            const cancelled = token % 3 === 0;
            const count = 10 + token;
            const sum = count * (count + 1);
            let timer, onReport, onError;
            const report = new Promise((resolve, reject) => {
                onReport = message => {
                    if (message.token === token && !message.cancel) resolve(message);
                    else stale.push(message);
                };
                onError = reject;
                worker.on('message', onReport);
                worker.once('error', onError);
                timer = setTimeout(() => reject(new Error('Missing matching report')), 5000);
            });
            try {
                const result = guest.run_jobs(stateAddress, count, timeout);
                const reply = await report;
                assert.equal(result, cancelled ? -1 : sum);
                assert.equal(reply.threadId, id);
                assert.equal(reply.result, cancelled ? 0 : 1);
                assert.deepEqual(stale.map(m => [m.token, !!m.cancel, m.result]), token === 1 ? [] :
                    [[token - 1, true, 0], [token - 1, false, 0]]);
                assert.equal(guest.generation(stateAddress), token);
                assert.deepEqual(snapshot(words), cancelled
                    ? [sum / 2 + 1, count, 1, count, 2, phase.cancelled, 1, 1]
                    : [sum, count, count, count, 1, phase.completed, 0, 0]);
                assert.equal(guest.release_slot(stateAddress, token - 1), 0);
                assert.equal(guest.run_jobs(stateAddress, count, 0n), -2);
                assert.equal(guest.release_slot(stateAddress, token), 1);
                assert.equal(guest.release_slot(stateAddress, token), 0);
            } finally {
                clearTimeout(timer);
                worker.off('message', onReport);
                worker.off('error', onError);
            }
        }
    } finally {
        await worker.terminate();
    }
    assert.equal(worker.threadId, -1);
});

test('exhausted generations retire the slot instead of accepting an old token', () => {
    const memory = sharedMemory();
    const words = state(memory);
    const last = 0x1fffffff;
    Atomics.store(words, phaseWord, (last - 1) << 3);
    const guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, address) {
            assert.equal(guest.generation(address), last);
            assert.equal(guest.cancel_peer(address, 0xffffffff), 0);
            assert.equal(guest.worker_entry(address, last, 0), 1);
            return 1;
        },
    }}).exports;
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), expected);
    assert.equal(guest.release_slot(stateAddress, last), 1);
    const retired = [...words];
    assert.equal(guest.run_jobs(stateAddress, iterations, timeout), -3);
    assert.deepEqual([...words], retired);
});

test('two persistent peers reserve separate stacks until exit and claim each job once', async () => {
    const memory = sharedMemory();
    const peers = [];
    const guest = new WebAssembly.Instance(threaded, {env: {
        memory,
        start_worker(_, address) {
            const token = guest.generation(address);
            for (const peer of peers) peer.postMessage({token, pauseAfter: 0});
            return peers[0].threadId;
        },
    }}).exports;

    async function runPair() {
        const reports = peers.map(peer => once(peer, 'message', {signal: AbortSignal.timeout(10000)}));
        const result = guest.run_jobs(stateAddress, iterations, timeout);
        const replies = (await Promise.all(reports)).map(([report]) => report);
        assert.equal(result, expected);
        assert.deepEqual(replies.map(reply => reply.result).sort(), [0, 1]);
        const token = guest.generation(stateAddress);
        for (const [index, reply] of replies.entries()) {
            assert.equal(reply.threadId, peers[index].threadId);
            assert.equal(reply.token, token);
            assert.equal(reply.stack, workerStackTop + index * 65536);
            assert(reply.slot >= reply.stack - 16384 && reply.slot < reply.stack);
        }
        assert.deepEqual(snapshot(state(memory)), [expected, iterations, iterations, iterations, 1, phase.completed, 0, 0]);
        assert.equal(guest.release_slot(stateAddress, token), 1);
    }

    async function shutdown(peer) {
        const signal = AbortSignal.timeout(5000);
        const drained = once(peer, 'message', {signal});
        const exit = once(peer, 'exit', {signal});
        // A delayed request precedes shutdown on the same ordered channel.
        peer.postMessage({token: 1, pauseAfter: 0});
        peer.postMessage({shutdown: true});
        // Queueing a shutdown does not transfer stack ownership.
        const early = startPeer(memory, 'persistent');
        if (early) peers.push(early);
        assert.equal(early, null);
        const [[reply], [code]] = await Promise.all([drained, exit]);
        assert.equal(reply.token, 1);
        assert.equal(reply.result, 0);
        assert.equal(code, 0);
    }

    try {
        // A structured clone failure must return the first reservation.
        assert.throws(() => startPeer(memory, 'persistent', () => {}), {name: 'DataCloneError'});
        peers.push(startPeer(memory, 'persistent'));
        peers.push(startPeer(memory, 'persistent'));
        await runPair();
        const fallback = await runThreaded('normal', timeout, memory);
        assert.equal(fallback.started, 0);
        assert.deepEqual(fallback.state, [expected, iterations, 0, 2 * iterations, 0, phase.local, 0, 0]);
        await shutdown(peers[0]);
        peers[0] = startPeer(memory, 'persistent');
        await runPair();
        const exits = peers.map(peer => once(peer, 'exit', {signal: AbortSignal.timeout(5000)}));
        for (const peer of peers) peer.postMessage({shutdown: true});
        assert.deepEqual(await Promise.all(exits), [[0], [0]]);
    } finally {
        await Promise.all(peers.map(peer => peer.terminate()));
    }
});

test('shared growth preserves a paused frame, cancellation and stack ownership', async () => {
    const module = new WebAssembly.Module(readFileSync(new URL('growable.wasm', output)));
    const memory = sharedMemory(6);
    // Keep views of the original shared prefix across growth.
    const words = state(memory);
    const reservations = new Int32Array(memory.buffer, stateAddress + 64, 2);
    const marker = new Uint32Array(memory.buffer, stateAddress + 80, 1);
    const expectedPages = new Uint32Array(memory.buffer, stateAddress + 84, 1);
    const liveSlots = [];
    const peer = startPeer(memory, 'persistent', undefined, module);
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(_, address) {
            const token = guest.generation(address);
            peer.postMessage({token, pauseAfter: 1});
            assert.notEqual(Atomics.wait(words, partialReady, 0, 5000), 'timed-out');
            assert.equal(Atomics.load(words, partialReady), 1);
            const slot = Atomics.load(marker, 0);
            assert(slot >= workerStackTop - 16384 && slot < workerStackTop);
            liveSlots.push(slot);
            if (token <= 2) {
                assert.equal(memory.grow(1), pages + token - 1);
            } else {
                assert.throws(() => memory.grow(1), RangeError);
            }
            // Existing views still point at the same bytes. Acquire a fresh
            // view for the new extent and place a sentinel in its final word.
            const extended = new Uint32Array(memory.buffer);
            assert.equal(extended.byteLength, Math.min(6, pages + token) * 65536);
            assert.equal(Atomics.load(extended, marker.byteOffset / 4), slot);
            assert.deepEqual([...reservations], [1, 0]);
            // The previous tail may already contain the next token, so
            // validate the exact guest extent independently of its sentinel.
            Atomics.store(expectedPages, 0, extended.byteLength / 65536);
            Atomics.store(extended, extended.length - 1, token);
            if (token === 2) {
                assert.equal(guest.cancel_peer(address, token), 1);
            } else {
                Atomics.store(words, gate, 1);
                Atomics.notify(words, gate);
            }
            return peer.threadId;
        },
    }}).exports;
    try {
        for (let token = 1; token <= 3; ++token) {
            const report = once(peer, 'message', {signal: AbortSignal.timeout(10000)});
            const result = guest.run_jobs(stateAddress, iterations, timeout);
            const [reply] = await report;
            const cancelled = token === 2;
            assert.equal(reply.token, token);
            assert.equal(reply.result, cancelled ? 0 : 1);
            assert.equal(reply.stack, workerStackTop);
            assert.equal(result, cancelled ? -1 : expected);
            assert.equal(words[0], cancelled ? expected / 2 + 1 : expected);
            assert.equal(new Uint32Array(memory.buffer).at(-1), token + 1);
            assert.equal(guest.release_slot(stateAddress, token), 1);
        }
        assert.equal(new Set(liveSlots).size, 1);
    } finally {
        await peer.terminate();
    }
    assert.deepEqual([...new Int32Array(memory.buffer, reservations.byteOffset, 2)], [0, 0]);
});

test('two compiled Crank jobs borrow disjoint outputs across fallback and cancellation', async () => {
    const plain = new WebAssembly.Module(readFileSync(new URL('buffers-scalar.wasm', output)));
    const module = new WebAssembly.Module(readFileSync(new URL('buffers-threaded.wasm', output)));
    const scalarGuest = new WebAssembly.Instance(plain).exports;
    // Include the gap between slices and one guard word on each outer edge.
    const left = 73728, right = 77824;
    function prepare(memory) {
        const words = new Uint32Array(memory.buffer, left - 4, (right - left) / 4 + iterations + 2);
        words.fill(0x12345678);
        const first = 1, second = first + (right - left) / 4;
        for (let i = 0; i < iterations; ++i) {
            words[first + i] = 10 + i;
            words[second + i] = 20 + i;
        }
        return words;
    }
    const words = prepare(scalarGuest.memory);
    function oracle(count) {
        const output = words.slice();
        let total = 0;
        for (let i = 0; i < iterations; ++i) {
            output[1 + i] = 11 + 2 * i;
            total += output[1 + i];
            if (i < count) {
                output[1 + (right - left) / 4 + i] = 23 + 3 * i;
                total += 23 + 3 * i;
            }
        }
        return {total, output};
    }
    const full = oracle(iterations), partial = oracle(1), none = oracle(0);
    const before = words.slice();
    assert.equal(scalarGuest.run_jobs(stateAddress, iterations + 1, 0n), -4);
    assert.equal(scalarGuest.run_jobs(left, iterations, 0n), -4);
    assert.deepEqual(words, before);
    assert.equal(scalarGuest.run_jobs(stateAddress, iterations, 0n), full.total);
    assert.deepEqual(words, full.output);
    const memory = sharedMemory();
    for (const [mode, expected] of [['normal', full], ['refused', full], ['startup-failure', none],
                                    ['cancel-running', partial], ['normal', full]]) {
        const outputs = prepare(memory);
        const run = await runThreaded(mode, timeout, memory, module);
        assert.equal(run.result, expected === full ? full.total : -1);
        assert.equal(run.state[0], expected.total);
        assert.deepEqual(outputs, expected.output);
        if (mode === 'normal') assert.equal(run.workerReports[0].completed, 1);
        if (mode === 'refused') assert.equal(run.started, 0);
    }
});

test('compiler-emitted groups reuse one peer and join in order across refusals', async () => {
    const plain = new WebAssembly.Module(readFileSync(new URL('spawn-scalar.wasm', output)));
    const module = new WebAssembly.Module(readFileSync(new URL('spawn-threaded.wasm', output)));
    assert.deepEqual(WebAssembly.Module.imports(plain), []);
    const scalarGuest = new WebAssembly.Instance(plain).exports;
    assert.equal(scalarGuest.uni_run(), 0);
    for (const mode of ['refuse', 'accept', 'mixed']) {
        const memory = sharedMemory();
        const join = new Uint32Array(memory.buffer, stateAddress, 1);
        const worker = mode === 'refuse' ? null : startPeer(memory, 'spawn-group', undefined, module);
        const replies = [], requests = [], frames = new Map();
        const id = worker?.threadId;
        worker?.on('message', reply => replies.push(reply));
        let submissions = 0, stale = 0;
        function enqueue(ticket, completed) {
            requests.push({threadId: id, ticket, completed, duplicate: 0, stack: workerStackTop});
            worker.postMessage({ticket});
        }
        const guest = new WebAssembly.Instance(module, {env: {
            memory,
            start_worker(selector, ticket) {
                ++submissions;
                const frame = ticket & 65535;
                assert.equal(selector, 1);
                assert.equal(ticket >>> 16, submissions);
                assert.equal(Atomics.load(join, 0), ticket >>> 0);
                assert(frame >= guest.__stack_pointer.value && frame < top);
                const old = frames.get(frame);
                frames.set(frame, ticket);
                if (!worker || (mode === 'mixed' && submissions % 3 === 2)) return -1;
                // Deliver a stale request while the same address is pending.
                // A failed claim must leave all task arguments untouched.
                if (old !== undefined) {
                    enqueue(old, 0);
                    ++stale;
                }
                enqueue(ticket, 1);
                return id;
            },
        }}).exports;
        const top = guest.__stack_pointer.value;
        try {
            for (let call = 1; call <= 2; ++call) {
                // Crank checks both joined results after every group, then
                // checks the final slices and both untouched guard elements.
                assert.equal(guest.uni_run(), 0);
                assert.equal(submissions, 16 * call);
                assert.equal(guest.__stack_pointer.value, top);
                assert.equal(Atomics.load(join, 0), submissions * 65536 + 2);
            }
            if (worker) {
                const exited = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
                worker.postMessage({shutdown: true});
                assert.deepEqual(await exited, [0]);
                assert(stale > 0);
                assert.equal(requests.filter(request => request.completed).length, mode === 'mixed' ? 21 : 32);
                assert.deepEqual(replies, requests);
            }
        } finally {
            await worker?.terminate();
        }
    }
});

test('exhausted generated groups stay serial after either acceptance or refusal', async () => {
    const module = new WebAssembly.Module(readFileSync(new URL('spawn-threaded.wasm', output)));
    for (const refuse of [false, true]) {
        const memory = sharedMemory();
        const join = new Uint32Array(memory.buffer, stateAddress, 1);
        Atomics.store(join, 0, 0xfffe0002);
        const worker = startPeer(memory, 'spawn-group', undefined, module);
        const replies = [];
        worker.on('message', reply => replies.push(reply));
        let lastTicket;
        const guest = new WebAssembly.Instance(module, {env: {
            memory,
            start_worker(_, ticket) {
                assert.equal(lastTicket, undefined);
                assert.equal(ticket >>> 16, 65535);
                lastTicket = ticket;
                if (refuse) return -1;
                worker.postMessage({ticket});
                return worker.threadId;
            },
        }}).exports;
        try {
            // The final ticket is used once. All subsequent pairs, including
            // those in the same entry, must finish both tasks on the caller.
            assert.equal(guest.uni_run(), 0);
            assert.notEqual(lastTicket, undefined);
            assert.equal(Atomics.load(join, 0), 0xffff0002);
            worker.postMessage({ticket: lastTicket});
            worker.postMessage({ticket: (1 << 16) | (lastTicket & 65535)});
            assert.equal(guest.uni_run(), 0);
            const exited = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
            worker.postMessage({shutdown: true});
            assert.deepEqual(await exited, [0]);
            assert.deepEqual(replies.map(r => r.completed), refuse ? [0, 0] : [1, 0, 0]);
            assert(replies.every(r => r.duplicate === 0));
            assert.equal(Atomics.load(join, 0), 0xffff0002);
        } finally {
            await worker.terminate();
        }
    }
});

test('the last generation cannot fall back while still claimed', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 1);
    Atomics.store(join, 0, 0xffff0001);
    const guest = new WebAssembly.Instance(module, {env: {
        memory, start_worker() { assert.fail('Unexpected submission'); },
    }}).exports;
    assert.throws(() => guest.uni_run(), WebAssembly.RuntimeError);
    assert.equal(Atomics.load(join, 0), 0xffff0001);
});

test('refused groups use every ticket once and continue beyond a full counter cycle', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 1);
    let submissions = 0;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(_, ticket) {
            assert.equal(ticket >>> 16, ++submissions);
            return -1;
        },
    }}).exports;
    // 16 groups per call, 65,535 refused submissions and 65,537 serial groups.
    for (let call = 0; call < 8192; ++call) assert.equal(guest.uni_run(), 0);
    assert.equal(submissions, 65535);
    assert.equal(Atomics.load(join, 0), 0xffff0002);
});

test('cancel a pending three-task group without replay or late claims', async () => {
    const module = new WebAssembly.Module(readFileSync(new URL('triple/spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 1);
    const worker = startPeer(memory, 'spawn-group', undefined, module);
    const replies = [], tickets = [];
    worker.on('message', reply => replies.push(reply));
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(_, ticket) {
            tickets.push(ticket);
            if (tickets.length === 2) {
                // Both stale and malformed cancellation requests must leave
                // the new submission intact. Cancel before peer delivery.
                assert.equal(guest.cancel_peer(tickets[0]), 0);
                assert.equal(guest.cancel_peer(0x20001), 0);
                assert.equal(guest.cancel_peer(ticket), 1);
                assert.equal(guest.cancel_peer(ticket), 0);
            }
            worker.postMessage({ticket});
            return worker.threadId;
        },
    }}).exports;
    try {
        assert.throws(() => guest.uni_run(), WebAssembly.RuntimeError);
        assert.equal(tickets.length, 2);
        const exited = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
        worker.postMessage({shutdown: true});
        assert.deepEqual(await exited, [0]);
        assert.deepEqual(replies.map(r => [r.ticket, r.completed, r.duplicate]),
                         [[tickets[0], 1, 0], [tickets[1], 0, 0]]);
        assert.equal(Atomics.load(join, 0), 0x20003);
    } finally {
        await worker.terminate();
    }
});

test('a timed-out generated group rejects late deliveries even at the last generation', async () => {
    const module = new WebAssembly.Module(readFileSync(new URL('spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 1);
    Atomics.store(join, 0, 0xfffe0002);
    const worker = startPeer(memory, 'spawn-group', undefined, module);
    const replies = [];
    worker.on('message', reply => replies.push(reply));
    let pending;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(_, ticket) {
            assert.equal(pending, undefined);
            assert.equal(ticket >>> 16, 65535);
            pending = ticket;
            // Accept the request but hold delivery until after the real join timeout.
            return worker.threadId;
        },
    }}).exports;
    try {
        assert.throws(() => guest.uni_run(), WebAssembly.RuntimeError);
        assert.notEqual(pending, undefined);
        assert.equal(Atomics.load(join, 0), 0xffff0003);
        assert.equal(guest.cancel_peer(pending), 0);
        const exited = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
        for (let i = 0; i < 256; ++i) worker.postMessage({ticket: pending});
        worker.postMessage({shutdown: true});
        assert.deepEqual(await exited, [0]);
        assert.equal(replies.length, 256);
        assert(replies.every(r => r.ticket === pending && r.completed === 0 && r.duplicate === 0));
        assert.equal(Atomics.load(join, 0), 0xffff0003);
    } finally {
        await worker.terminate();
    }
});

test('two slots tolerate independent refusal, stale tickets and wrong-slot delivery', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('two-peers/spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 2);
    const last = [0, 0];
    let submissions = 0;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(selector, ticket) {
            const index = selector - 1;
            const generation = ticket >>> 16;
            assert.equal(index, submissions % 2);
            assert.equal(generation, 1 + Math.floor(submissions++ / 2));
            const run = [guest.run_peer, guest.run_peer_second];
            const cancel = [guest.cancel_peer, guest.cancel_peer_second];
            assert.equal(run[1 - index](ticket), 0);
            assert.equal(cancel[1 - index](ticket), 0);
            assert.equal(run[index](last[index]), 0);
            assert.equal(cancel[index](last[index]), 0);
            assert.equal(Atomics.load(join, index), ticket >>> 0);
            last[index] = ticket;
            // Each four-group entry tries all refusal combinations. Accepted
            // deliveries run synchronously to control ordering at publication.
            if (generation & (1 << index)) return -1;
            assert.equal(run[index](ticket), 1);
            assert.equal(run[index](ticket), 0);
            return selector;
        },
    }}).exports;
    const top = guest.__stack_pointer.value;
    for (let i = 1; i <= 256; ++i) {
        assert.equal(guest.uni_run(), 0);
        assert.equal(guest.__stack_pointer.value, top);
        assert.equal(submissions, 8 * i);
        const done = 4 * i * 65536 + 2;
        assert.deepEqual([...join], [done, done]);
    }
});

test('cancelling either pending peer retires both tickets without replay', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('two-peers/spawn-threaded.wasm', output)));
    for (const cancelFirst of [true, false]) {
        const memory = sharedMemory();
        const join = new Uint32Array(memory.buffer, stateAddress, 2);
        // The second peer skipped a pair and is one generation behind.
        join.set([0xfffe0002, 0xfffd0002]);
        const tickets = [];
        const guest = new WebAssembly.Instance(module, {env: {
            memory,
            start_worker(selector, ticket) {
                tickets.push(ticket);
                assert.equal(ticket >>> 16, 65535);
                if (selector === 2) {
                    const cancelled = cancelFirst ? guest.cancel_peer(tickets[0]) : guest.cancel_peer_second(ticket);
                    assert.equal(cancelled, 1);
                }
                return selector;
            },
        }}).exports;
        assert.throws(() => guest.uni_run(), WebAssembly.RuntimeError);
        assert.equal(tickets.length, 2);
        assert.deepEqual([...join], [0xffff0003, 0xffff0003]);
        assert.equal(guest.run_peer(tickets[0]), 0);
        assert.equal(guest.run_peer_second(tickets[1]), 0);
    }
});

test('an unfinished second peer prevents serial fallback at counter exhaustion', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('two-peers/spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 2);
    const guest = new WebAssembly.Instance(module, {env: {
        memory, start_worker() { assert.fail('Unexpected submission'); },
    }}).exports;
    join.set([0xffff0002, 0xffff0001]);
    assert.throws(() => guest.uni_run(), WebAssembly.RuntimeError);
    assert.deepEqual([...join], [0xffff0002, 0xffff0001]);
});

test('eight slots accept all 256 combinations of worker refusal without replay', () => {
    const module = new WebAssembly.Module(readFileSync(new URL('wide/spawn-threaded.wasm', output)));
    const memory = sharedMemory();
    const join = new Uint32Array(memory.buffer, stateAddress, 8);
    const previous = Array(8).fill(0);
    let deliveries = 0;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(selector, ticket) {
            const slot = selector - 1;
            const mask = (ticket >>> 16) - 1;
            assert.equal(slot, deliveries % 8);
            assert.equal(mask, Math.floor(deliveries++ / 8));
            // An out-of-range slot must never address the host's adjacent
            // memory, even with the currently pending ticket.
            assert.equal(guest.run_peer_at(-1, ticket), 0);
            assert.equal(guest.cancel_peer_at(8, ticket), 0);
            assert.equal(guest.run_peer_at((slot + 1) % 8, ticket), 0);
            assert.equal(guest.run_peer_at(slot, previous[slot]), 0);
            assert.equal(guest.cancel_peer_at(slot, previous[slot]), 0);
            previous[slot] = ticket;
            if (mask & (1 << slot)) return -1;
            assert.equal(guest.run_peer_at(slot, ticket), 1);
            assert.equal(guest.cancel_peer_at(slot, ticket), 0);
            return selector;
        },
    }}).exports;
    assert.equal(guest.worker_count(), 8);
    const top = guest.__stack_pointer.value;
    for (let i = 1; i <= 8; ++i) {
        assert.equal(guest.uni_run(), 0);
        assert.equal(guest.__stack_pointer.value, top);
        assert.deepEqual([...join], Array(8).fill(i * 32 * 65536 + 2));
    }
    assert.equal(deliveries, 256 * 8);
});

test('shared cell updates agree on scalar, refused and three-worker builds', async () => {
    const {execute} = await import('../../../runtime/js/wasm-tasks.mjs');
    const scalar = new WebAssembly.Module(readFileSync(new URL('atomic/spawn-scalar.wasm', output)));
    const module = new WebAssembly.Module(readFileSync(new URL('atomic/spawn-threaded.wasm', output)));
    assert.equal(new WebAssembly.Instance(scalar).exports.uni_run(), 0);
    for (const threaded of [false, true]) {
        const run = await execute(module, threaded, 3);
        assert.equal(run.result, 0);
        assert.equal(run.submissions, 8);
        assert.equal(run.threadIds.length, threaded ? 3 : 0);
    }
});
