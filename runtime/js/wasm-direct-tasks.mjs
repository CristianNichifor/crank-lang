// Synchronous Direct Wasm task groups. One caller, at most eight
// persistent workers, one ticket and one terminal report per worker.
import {fileImports} from './wasm-task-files.mjs';
import {networkImports} from './wasm-task-network.mjs';
import {once} from 'node:events';
import {performance} from 'node:perf_hooks';
import {isMainThread, parentPort, threadId, Worker, workerData} from 'node:worker_threads';

const page = 65536, event = 2, nextFrame = 3, endFrame = 4, abort = 5, limit = 5000;
const running = 1, done = 2, cancelled = 3, trapped = 4, stop = 7;

function workerLoop({module, memory, slot, grants}) {
    const words = new Int32Array(memory.buffer);
    const word = slot * (page / 4) + 1;
    const forbidden = () => { throw new Error('nested task submission'); };
    const laneCancelled = () => Atomics.load(words, abort) !== 0;
    const guest = new WebAssembly.Instance(module, {env: {
        ...fileImports(memory, grants, slot, laneCancelled),
        ...networkImports(memory, grants?.network, laneCancelled),
        memory, begin_group: forbidden, join_group: forbidden,
    }}).exports;
    if (guest.claim_stack(slot) !== 1) throw new Error('worker stack claim failed');
    // The caller can be inside synchronous Wasm during startup, so it
    // cannot service message events until all groups have returned.
    Atomics.store(words, word + 1, threadId);
    Atomics.notify(words, word + 1);
    let last = 0, count = 0;
    for (;;) {
        const ticket = Atomics.load(words, word);
        if (ticket === stop) break;
        if (!ticket || ticket === (last | done) || (ticket & 7) === cancelled) {
            Atomics.wait(words, word, ticket);
            continue;
        }
        if ((ticket & 7) || (ticket >>> 16) <= (last >>> 16))
            throw new Error('invalid worker ticket');
        try {
            if (guest.run_peer(ticket) !== 1) {
                if (Atomics.load(words, word) === (ticket | cancelled)) break;
                throw new Error('worker claim or completion failed');
            }
            last = ticket;
            ++count;
        } catch (error) {
            // Prevent new queue claims even while the caller is still in Wasm.
            Atomics.store(words, abort, 1);
            Atomics.store(words, nextFrame, page);
            // A trap leaves the instance unusable. Only its exact claim
            // can be failed. The caller might be waiting for another peer.
            if (Atomics.compareExchange(words, word, ticket | running, ticket | trapped) !== (ticket | running))
                throw error;
            break;
        } finally {
            Atomics.add(words, event, 1);
            Atomics.notify(words, event);
        }
    }
    parentPort.postMessage({threadId, count, last});
    parentPort.close();
}

if (!isMainThread) workerLoop(workerData);

function start(peer, module, memory, grants) {
    const {slot} = peer;
    const worker = peer.worker = new Worker(new URL(import.meta.url), {workerData: {module, memory, slot, grants}, trackUnmanagedFds: false});
    peer.threadId = worker.threadId;
    worker.on('error', error => { peer.error = error; });
    worker.on('message', report => {
        ++peer.reports;
        peer.report = report;
    });
}

async function shutdown(peer, words) {
    const {worker, word, last, count, threadId} = peer;
    if (Atomics.compareExchange(words, word, last | done, stop) !== (last | done))
        throw new Error('stale task completion at shutdown');
    const exit = once(worker, 'exit', {signal: AbortSignal.timeout(limit)});
    Atomics.notify(words, word);
    // Node delivers every message before exit, including a duplicate.
    const [code] = await exit;
    const r = peer.report;
    if (code !== 0 || peer.reports !== 1 || r?.threadId !== threadId || r.count !== count || r.last !== last)
        throw new Error('worker shutdown or completion report mismatch');
}

export async function execute(module, workers, grants) {
    if (!Number.isInteger(workers) || workers < 1 || workers > 8)
        throw new Error('expected 1 to 8 Direct Wasm workers');
    const [layout] = WebAssembly.Module.customSections(module, 'crank.worker.static-pages');
    const pages = workers + 1 + (layout ? new DataView(layout).getUint32(0, true) : 0);
    const memory = new WebAssembly.Memory({initial: pages, maximum: pages, shared: true});
    const words = new Int32Array(memory.buffer);
    const peers = [];
    let submissions = 0, active = 0;

    function ensureWorkers(count) {
        const first = peers.length;
        const deadline = performance.now() + limit;
        for (let slot = first + 1; slot <= count; ++slot) {
            const peer = {slot, word: slot * (page / 4) + 1, count: 0, last: 0, reports: 0};
            peers.push(peer);
            start(peer, module, memory, grants);
        }
        // No ticket can be claimed until every new stack is ready.
        for (let i = first; i < count; ++i) {
            const {word, threadId} = peers[i];
            const left = deadline - performance.now();
            if (left <= 0 || Atomics.wait(words, word + 1, 0, left) === 'timed-out')
                throw new Error('Direct Wasm worker startup timed out');
            if (Atomics.load(words, word + 1) !== threadId || Atomics.load(words, word - 1) !== 1)
                throw new Error('worker startup mismatch');
        }
    }

    function begin_group(count, stack, frames, queued) {
        if (active || count < 1 || count > workers || stack < 1024 || (stack & 15) ||
            queued < 0 || frames < stack || (frames & 3) || frames > page - (count + queued) * 4)
            throw new Error('invalid Direct Wasm group');
        if (submissions === 65535) return 0; // No publication. Never reuse an epoch.
        const addresses = words.slice(frames / 4, frames / 4 + count + queued);
        if (new Set(addresses).size !== count + queued ||
            addresses.some(frame => frame < stack || (frame & 7) || frame > page - 16))
            throw new Error('invalid Direct Wasm task address');
        if (count > peers.length) ensureWorkers(count);
        // All participants keep their first task. The guest atomically
        // claims surplus pointers before publishing its ticket completion.
        Atomics.store(words, nextFrame, frames + count * 4);
        words[endFrame] = queued ? frames + (count + queued) * 4 : 0;
        ++submissions;
        active = count;
        for (let i = 0; i < count; ++i) {
            const peer = peers[i];
            const previous = peer.last ? peer.last | done : 0;
            const ticket = (submissions << 16) | addresses[i];
            if (Atomics.compareExchange(words, peer.word, previous, ticket) !== previous)
                throw new Error('attempt to reuse a live task frame');
            peer.last = ticket;
            ++peer.count;
            Atomics.notify(words, peer.word);
        }
        return 1;
    }

    function join_group() {
        if (!active) throw new Error('join without a submission');
        const deadline = performance.now() + limit;
        for (;;) {
            // Sample before scanning all slots. A completion after that
            // sample prevents the wait from missing its notification.
            const observed = Atomics.load(words, event);
            let finished = 0;
            for (let i = 0; i < active; ++i) {
                const {word, last} = peers[i];
                const state = Atomics.load(words, word);
                if (state === (last | done)) ++finished;
                else if (state === (last | trapped)) throw new Error('Wasm worker trapped in task group ' + submissions);
                else if (state !== last && state !== (last | running)) throw new Error('stale task completion');
            }
            if (finished === active) {
                active = 0;
                return;
            }
            const left = deadline - performance.now();
            if (left <= 0) throw new Error('Direct Wasm task join timed out');
            Atomics.wait(words, event, observed, left);
        }
    }

    const laneCancelled = () => Atomics.load(words, abort) !== 0;
    const guest = new WebAssembly.Instance(module, {env: {
        ...fileImports(memory, grants, 0, laneCancelled),
        ...networkImports(memory, grants?.network, laneCancelled),
        memory, begin_group, join_group,
    }}).exports;
    if (guest.claim_stack(0) !== 1 || Atomics.load(words, 1) !== workers)
        throw new Error('caller stack or worker count mismatch');
    try {
        const result = guest.uni_run();
        if (!submissions || active) throw new Error('no parallel group executed');
        await Promise.all(peers.map(peer => shutdown(peer, words)));
        const threadIds = peers.map(peer => peer.threadId);
        return {result, submissions, threadIds};
    } catch (error) {
        Atomics.store(words, abort, 1);
        Atomics.store(words, nextFrame, page);
        // Pending work loses its claim. A running peer can still write:
        // discard the entire invocation and await actual termination.
        for (const {word, last} of peers) {
            if (last) Atomics.compareExchange(words, word, last, last | cancelled);
        }
        throw error;
    } finally {
        await Promise.all(peers.map(peer => peer.worker?.terminate()));
        const failed = peers.find(peer => peer.error);
        if (failed) throw failed.error;
    }
}
