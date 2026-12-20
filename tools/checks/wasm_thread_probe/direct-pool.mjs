// Private synchronous task-group host. One caller, a fixed number of
// workers, one ticket per worker, one terminal report per invocation.
import {once} from 'node:events';
import {performance} from 'node:perf_hooks';
import {isMainThread, parentPort, threadId, Worker, workerData} from 'node:worker_threads';

const page = 65536, event = 2, limit = 5000;
const running = 1, done = 2, cancelled = 3, trapped = 4, stop = 7;

function workerLoop({module, memory, slot}) {
    const words = new Int32Array(memory.buffer);
    const word = slot * (page / 4) + 1;
    const forbidden = () => { throw new Error('nested task submission'); };
    const guest = new WebAssembly.Instance(module, {env: {
        memory, begin_group: forbidden, join_group: forbidden,
    }}).exports;
    if (guest.claim_stack(slot) !== 1) throw new Error('worker stack claim failed');
    parentPort.postMessage({threadId, slot});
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

async function start(peer, module, memory) {
    const {slot} = peer;
    const worker = peer.worker = new Worker(new URL(import.meta.url), {workerData: {module, memory, slot}});
    peer.threadId = worker.threadId;
    worker.on('error', error => { peer.error = error; });
    const [ready] = await once(worker, 'message', {signal: AbortSignal.timeout(limit)});
    if (ready.threadId !== peer.threadId || ready.slot !== slot) throw new Error('worker startup mismatch');
}

async function shutdown(peer, words) {
    const {worker, word, last, count, threadId} = peer;
    const signal = AbortSignal.timeout(limit);
    const report = once(worker, 'message', {signal});
    const exit = once(worker, 'exit', {signal});
    Atomics.store(words, word, stop);
    Atomics.notify(words, word);
    const [[r], [code]] = await Promise.all([report, exit]);
    if (code !== 0 || r.threadId !== threadId || r.count !== count || r.last !== last)
        throw new Error('worker shutdown or completion report mismatch');
}

export async function execute(module, workers) {
    if (!Number.isInteger(workers) || workers < 1 || workers > 8)
        throw new Error('expected 1 to 8 Direct Wasm workers');
    const pages = workers + 1;
    const memory = new WebAssembly.Memory({initial: pages, maximum: pages, shared: true});
    const words = new Int32Array(memory.buffer);
    const peers = Array.from({length: workers}, (_, i) => ({
        slot: i + 1, word: (i + 1) * (page / 4) + 1, count: 0, last: 0,
    }));
    let submissions = 0, active = 0;

    function begin_group(count, stack, frames) {
        if (active || count < 1 || count > workers || stack < 1024 || (stack & 15) ||
            frames < stack || (frames & 3) || frames > page - count * 4)
            throw new Error('invalid Direct Wasm group');
        if (submissions === 65535) return 0; // No publication. Never reuse an epoch.
        const addresses = words.slice(frames / 4, frames / 4 + count);
        if (new Set(addresses).size !== count ||
            addresses.some(frame => frame < stack || (frame & 7) || frame > page - 16))
            throw new Error('invalid Direct Wasm task address');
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

    const guest = new WebAssembly.Instance(module, {env: {memory, begin_group, join_group}}).exports;
    if (guest.claim_stack(0) !== 1 || Atomics.load(words, 1) !== workers)
        throw new Error('caller stack or worker count mismatch');
    try {
        await Promise.all(peers.map(peer => start(peer, module, memory)));
        const result = guest.uni_run();
        if (!submissions || active) throw new Error('no completed parallel invocation');
        await Promise.all(peers.map(peer => shutdown(peer, words)));
        const threadIds = peers.filter(peer => peer.count).map(peer => peer.threadId);
        return {result, submissions, threadIds};
    } catch (error) {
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
