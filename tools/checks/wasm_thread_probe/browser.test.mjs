// Exercise the browser modules offline with real Node workers and MessagePorts.
// The adapter simulates browser globals. It cannot verify browser header policy.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {Worker as NodeWorker, isMainThread, parentPort, workerData} from 'node:worker_threads';
import {runBrowserBatch, runBrowserProbe} from './browser.mjs';

if (!isMainThread) {
    globalThis.DedicatedWorkerGlobalScope = class {
        static [Symbol.hasInstance](object) { return object === globalThis; }
    };
    globalThis.crossOriginIsolated = workerData.isolated;
    globalThis.isSecureContext = true;
    globalThis.postMessage = value => parentPort.postMessage(value);
    await import(workerData.entry);
    parentPort.on('message', data => globalThis.onmessage?.({data}));
} else {
    const output = new URL('../../../outputs/wave2/wasm-thread-probe/', import.meta.url);
    const scalar = readFileSync(new URL('scalar.wasm', output));
    const threaded = readFileSync(new URL('threaded.wasm', output));
    const expected = 1001000;

    async function probe(t, mode, scalarBytes = scalar, threadedBytes = threaded, jobs) {
        const workers = [], exits = [];
        class BrowserWorker {
            constructor(url, options) {
                assert.equal(options.type, 'module');
                if (mode === 'refuse' && workers.length) throw new Error('Second worker refused');
                this.worker = new NodeWorker(new URL(import.meta.url), {
                    workerData: {entry: url.href, isolated: mode !== 'worker-unisolated'},
                });
                workers.push(this.worker);
                this.worker.on('message', data => {
                    if (mode === 'stale' && data.token > 1)
                        this.onmessage?.({data: {...data, token: data.token - 1, result: 99}});
                    if (mode === 'future' && data.token === 2) data.token++;
                    this.onmessage?.({data});
                });
                this.worker.on('error', error => this.onerror(error));
            }
            postMessage(data, transfer) {
                if (mode === 'clone-failure') throw new Error('Cannot clone module');
                if (data.run && (mode === 'run-clone-failure' ||
                    (mode === 'second-clone-failure' && data.token === 2)))
                    return this.worker.postMessage({...data, uncloneable: () => {}});
                if (data.run && mode === 'after-start') {
                    this.worker.postMessage(data, transfer);
                    this.onerror(new Error('Lost worker after submission'));
                    return;
                }
                this.worker.postMessage(data, transfer);
            }
            terminate() { exits.push(this.worker.terminate()); }
        }
        const shared = globalThis.SharedArrayBuffer;
        if (mode === 'no-shared-memory') globalThis.SharedArrayBuffer = undefined;
        globalThis.isSecureContext = mode !== 'insecure';
        globalThis.crossOriginIsolated = mode !== 'unisolated';
        globalThis.Worker = mode === 'no-worker' ? undefined : BrowserWorker;
        t.after(async () => {
            globalThis.SharedArrayBuffer = shared;
            await Promise.all(exits);
            assert.equal(exits.length, workers.length);
            if (jobs && mode !== 'unisolated') assert.equal(workers.length, 2);
            assert(workers.every(worker => worker.threadId === -1));
            if (['unisolated', 'insecure', 'no-worker', 'no-shared-memory'].includes(mode)) assert.equal(workers.length, 0);
        });
        if (jobs) return runBrowserBatch(scalarBytes, threadedBytes, jobs);
        return runBrowserProbe(scalarBytes, threadedBytes);
    }

    test('endpoint rejects entry outside a dedicated worker', async () => {
        await assert.rejects(import('./browser-worker.mjs'), /requires a dedicated Worker/);
    });

    test('browser endpoints use distinct workers and shared memory', async t => {
        const run = await probe(t, 'normal');
        assert.equal(run.mode, 'threaded');
        assert.equal(run.result, expected);
        assert.deepEqual(run.state, [expected, 1000, 1000, 1000, 1, (1 << 3) | 4, 0, 0]);
        assert(run.caller.slot < run.caller.top && run.caller.top < run.peer.slot);
        assert.equal(run.peer.top, 3 * 65536);
    });

    for (const mode of ['unisolated', 'insecure', 'no-worker', 'no-shared-memory', 'refuse',
                        'worker-unisolated', 'clone-failure', 'run-clone-failure']) {
        test('browser scalar fallback on ' + mode, async t => {
            const run = await probe(t, mode);
            assert.equal(run.mode, 'scalar');
            assert.equal(run.result, expected);
        });
    }

    test('browser scalar fallback when thread module cannot compile', async t => {
        const run = await probe(t, 'unsupported', scalar, new Uint8Array());
        assert.equal(run.mode, 'scalar');
        assert.equal(run.result, expected);
    });

    test('browser caller failure after submission never replays', async t => {
        await assert.rejects(probe(t, 'after-start'), /caller worker failed/);
    });

    test('browser batch reuses both workers and ignores stale reports across cancellation', async t => {
        const jobs = Array.from({length: 32}, (_, i) => i % 3 === 1 ? 'cancel-peer' : 'run');
        const runs = await probe(t, 'stale', scalar, threaded, jobs);
        assert.equal(runs.length, jobs.length);
        for (const [i, run] of runs.entries()) {
            const token = i + 1;
            const cancelled = jobs[i] === 'cancel-peer';
            assert.equal(run.mode, 'threaded');
            assert.equal(run.caller.token, token);
            assert.equal(run.peer.token, token);
            assert.equal(run.result, cancelled ? -1 : expected);
            assert.deepEqual(run.state, cancelled
                ? [expected / 2, 1000, 0, 1000, 2, (token << 3) | 5, 1, 0]
                : [expected, 1000, 1000, 1000, 1, (token << 3) | 4, 0, 0]);
        }
    });

    test('batch refuses a future report after a successful job', async t => {
        await assert.rejects(probe(t, 'future', scalar, threaded, ['run', 'run']), /Unexpected worker generation/);
    });

    test('second clone failure cannot replay the batch', async t => {
        await assert.rejects(probe(t, 'second-clone-failure', scalar, threaded, ['run', 'run']),
            {name: 'DataCloneError'});
    });

    test('batch falls back before first submission only', async t => {
        const runs = await probe(t, 'run-clone-failure', scalar, threaded, ['run', 'run']);
        assert.deepEqual(runs.map(run => [run.mode, run.result]), [['scalar', expected], ['scalar', expected]]);
    });

    test('batch requires a peer for explicit cancellation', async t => {
        await assert.rejects(probe(t, 'unisolated', scalar, threaded, ['run', 'cancel-peer']),
            /cancellation requires workers/);
    });
}
