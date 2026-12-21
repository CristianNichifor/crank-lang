import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
import {join} from 'node:path';
import {test} from 'node:test';
import threads from 'node:worker_threads';
import {execute} from '../../../runtime/js/wasm-direct-tasks.mjs';

const page = 65536;
const load = name => new WebAssembly.Module(readFileSync(join(process.argv[2], name + '.wasm')));
const wide = load('wide');
const forbidden = () => assert.fail('unexpected reentry');

test('the compiled module requires its exact number of shared memory pages', () => {
    for (const [pages, shared] of [[9, false], [8, true], [10, true]]) {
        const memory = new WebAssembly.Memory({initial: pages, maximum: pages, shared});
        assert.throws(() => new WebAssembly.Instance(wide, {env: {
            memory, begin_group: forbidden, join_group: forbidden,
        }}), WebAssembly.LinkError);
    }
});

test('only the claimed caller can enter main and each peer must match the published ticket', () => {
    const memory = new WebAssembly.Memory({initial: 9, maximum: 9, shared: true});
    assert.deepEqual(WebAssembly.Module.imports(wide).map(i => i.module + '.' + i.name),
        ['env.begin_group', 'env.join_group', 'env.memory']);
    assert.deepEqual(WebAssembly.Module.exports(wide).map(e => e.name), ['claim_stack', 'uni_run', 'run_peer']);
    const words = new Int32Array(memory.buffer);
    function make(begin_group = forbidden, join_group = forbidden) {
        return new WebAssembly.Instance(wide, {env: {memory, begin_group, join_group}}).exports;
    }
    const peers = Array.from({length: 8}, () => make());
    let generation = 0, joined = 0;
    const owner = make((count, stack, frames) => {
        ++generation;
        assert.throws(owner.uni_run, WebAssembly.RuntimeError);
        assert.equal(count, peers.length);
        for (const [i, peer] of peers.entries()) {
            const word = (i + 1) * page / 4 + 1;
            const frame = words[frames / 4 + i];
            assert(frame >= stack && frame < page && !(frame & 7));
            const ticket = (generation << 16) | frame;
            Atomics.store(words, word, ticket);
            assert.equal(peer.run_peer(ticket - page), 0);
            assert.equal(peer.run_peer(ticket + page), 0);
            assert.equal(peer.run_peer(ticket ^ 8), 0);
            assert.equal(owner.run_peer(ticket), 0);
            assert.equal(peers[(i + 1) % count].run_peer(ticket), 0);
            assert.equal(Atomics.load(words, word), ticket);
            assert.equal(peer.run_peer(ticket), 1);
            assert.equal(peer.run_peer(ticket), 0);
            assert.equal(Atomics.load(words, word), ticket | 2);
        }
        return 1;
    }, () => { ++joined; });
    assert.equal(peers[0].claim_stack(1), 0);
    assert.throws(owner.uni_run, WebAssembly.RuntimeError);
    assert.equal(owner.claim_stack(0), 1);
    assert.equal(words[1], 8);
    words[1] = 123;
    assert.equal(owner.claim_stack(0), 0);
    assert.equal(make().claim_stack(0), 0);
    for (const [i, peer] of peers.entries()) {
        assert.equal(peer.claim_stack(i + 1), 1);
        assert.throws(peer.uni_run, WebAssembly.RuntimeError);
        assert.equal(make().claim_stack(i + 1), 0);
    }
    assert.equal(words[1], 123);
    assert.equal(owner.uni_run(), 0);
    assert.equal(generation, 32);
    assert.equal(joined, 32);
    assert.throws(owner.uni_run, WebAssembly.RuntimeError);
});

// Controlled endpoints take real instance and stack claims, then withhold
// work or corrupt the completion. Leave the production caller unchanged.
async function withHeldPeers(mode, check, expected = 8) {
    const original = threads.Worker;
    const peers = [];
    let memory;
    threads.Worker = class extends original {
        constructor(file, {workerData}) {
            super(`
                const {threadId, workerData, parentPort} = require('node:worker_threads');
                const {module, memory, slot, mode} = workerData;
                const guest = new WebAssembly.Instance(module, {env: {
                    memory, begin_group() {}, join_group() {},
                }}).exports;
                if (guest.claim_stack(slot) !== 1) throw new Error('claim failed');
                const words = new Int32Array(memory.buffer);
                const word = slot * 16384 + 1;
                Atomics.store(words, word + 1, mode === 'wrong-id' && slot === 8 ? threadId + 1 : threadId);
                Atomics.notify(words, word + 1);
                if (mode === 'stale' && slot === 1) {
                    Atomics.wait(words, word, 0, 5000);
                    const ticket = Atomics.load(words, word);
                    Atomics.store(words, word, (ticket + 65536) | 2);
                    Atomics.add(words, 2, 1);
                    Atomics.notify(words, 2);
                }
                Atomics.wait(words, word + 2, 0, 10000);
            `, {eval: true, workerData: {...workerData, mode}});
            peers.push(this);
            memory = workerData.memory;
        }
    };
    syncBuiltinESMExports();
    try {
        await check(() => new Int32Array(memory.buffer));
        assert.equal(peers.length, expected);
        assert(peers.every(worker => worker.threadId === -1));
    } finally {
        threads.Worker = original;
        syncBuiltinESMExports();
    }
}

test('a late startup mismatch leaves every ticket unpublished', () =>
    withHeldPeers('wrong-id', async snapshot => {
        await assert.rejects(execute(wide, 8), /worker startup mismatch/);
        const words = snapshot();
        for (let slot = 1; slot <= 8; ++slot) assert.equal(words[slot * page / 4 + 1], 0);
    }));

test('caller trap cancels every pending ticket, then joins actual thread exits', () =>
    withHeldPeers('hold', async snapshot => {
        await assert.rejects(execute(load('owner-trap'), 8), WebAssembly.RuntimeError);
        const words = snapshot();
        for (let slot = 1; slot <= 8; ++slot) {
            const ticket = words[slot * page / 4 + 1];
            assert.equal(ticket >>> 16, 1);
            assert.equal(ticket & 7, 3);
        }
    }));

test('a caller trap in the queue closes outstanding claims and cancels the peer', () =>
    withHeldPeers('hold', async snapshot => {
        await assert.rejects(execute(load('queued-trap'), 1), WebAssembly.RuntimeError);
        const words = snapshot();
        assert.equal(words[page / 4 + 1] & 7, 3);
        assert(words[4] > 0 && words[4] <= page);
        assert.equal(words[3], page);
    }, 1));

test('completion from a different generation never releases the group', () =>
    withHeldPeers('stale', async snapshot => {
        await assert.rejects(execute(wide, 8), /stale task completion/);
        const words = snapshot();
        assert.equal(words[page / 4 + 1] >>> 16, 2);
        for (let slot = 2; slot <= 8; ++slot) assert.equal(words[slot * page / 4 + 1] & 7, 3);
    }));

test('a worker trap after writing a borrowed slice cannot replay the write', async () => {
    const module = load('peer-trap');
    const memory = new WebAssembly.Memory({initial: 9, maximum: 9, shared: true});
    const words = new Int32Array(memory.buffer);
    const word = page / 4 + 1;
    const peer = new WebAssembly.Instance(module, {env: {
        memory, begin_group: forbidden, join_group: forbidden,
    }}).exports;
    let observed = false;
    const owner = new WebAssembly.Instance(module, {env: {
        memory, join_group: forbidden,
        begin_group(width, stack, frames) {
            assert.equal(width, 8);
            const frame = words[frames / 4];
            const ticket = page | frame;
            // Last spawn runs with step nine. Its first argument addresses
            // the two-word slice descriptor in the owning frame.
            const descriptor = words[(frame + 16) / 4];
            const data = words[descriptor / 4] / 4;
            assert.equal(words[data], 0);
            Atomics.store(words, word, ticket);
            assert.throws(() => peer.run_peer(ticket), WebAssembly.RuntimeError);
            assert.equal(words[data], 18);
            assert.equal(Atomics.load(words, word), ticket | 1);
            assert.equal(peer.run_peer(ticket), 0);
            Atomics.store(words, word, ticket + page);
            assert.equal(peer.run_peer(ticket + page), 0);
            assert.equal(words[data], 18);
            observed = true;
            throw new Error('retire');
        },
    }}).exports;
    assert.equal(owner.claim_stack(0), 1);
    assert.equal(peer.claim_stack(1), 1);
    assert.throws(owner.uni_run, /retire/);
    assert(observed);
    assert.throws(owner.uni_run, WebAssembly.RuntimeError);
    await assert.rejects(execute(module, 8), /worker trapped in task group 1/);
});

test('a join timeout cancels all still-pending tickets without a retry', () =>
    withHeldPeers('hold', async snapshot => {
        await assert.rejects(execute(wide, 8), /join timed out/);
        const words = snapshot();
        for (let slot = 1; slot <= 8; ++slot) {
            const ticket = words[slot * page / 4 + 1];
            assert.equal(ticket >>> 16, 1);
            assert.equal(ticket & 7, 3);
        }
    }));

test('a completed invocation requires exactly one terminal report per worker', async () => {
    const original = threads.Worker;
    for (const copies of [0, 2]) {
        const peers = [];
        threads.Worker = class extends original {
            constructor(file, options) {
                super(file, options);
                this.slot = options.workerData.slot;
                peers.push(this);
            }
            emit(event, ...args) {
                if (event === 'message' && this.slot === 1) {
                    for (let i = 0; i < copies; ++i) super.emit(event, ...args);
                    return true;
                }
                return super.emit(event, ...args);
            }
        };
        syncBuiltinESMExports();
        try {
            await assert.rejects(execute(wide, 8), /completion report mismatch/);
            assert.equal(peers.length, 8);
            assert(peers.every(worker => worker.threadId === -1));
        } finally {
            threads.Worker = original;
            syncBuiltinESMExports();
        }
    }
});
