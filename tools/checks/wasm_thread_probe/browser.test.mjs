// Exercise the browser modules offline with real Node workers and MessagePorts.
// The adapter simulates browser globals. It cannot verify browser header policy.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {Worker as NodeWorker, isMainThread, parentPort, workerData} from 'node:worker_threads';
import {runBrowserProbe} from './browser.mjs';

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

    async function probe(t, mode, scalarBytes = scalar, threadedBytes = threaded) {
        const workers = [], exits = [];
        class BrowserWorker {
            constructor(url, options) {
                assert.equal(options.type, 'module');
                if (mode === 'refuse' && workers.length) throw new Error('Second worker refused');
                this.worker = new NodeWorker(new URL(import.meta.url), {
                    workerData: {entry: url.href, isolated: mode !== 'worker-unisolated'},
                });
                workers.push(this.worker);
                this.worker.on('message', data => this.onmessage?.({data}));
                this.worker.on('error', error => this.onerror(error));
            }
            postMessage(data, transfer) {
                if (mode === 'clone-failure') throw new Error('Cannot clone module');
                if (data.run && mode === 'run-clone-failure')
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
            assert(workers.every(worker => worker.threadId === -1));
            if (['unisolated', 'insecure', 'no-worker', 'no-shared-memory'].includes(mode)) assert.equal(workers.length, 0);
        });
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
}
