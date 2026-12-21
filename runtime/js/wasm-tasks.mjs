// One caller and up to eight persistent Node workers share fresh memory per invocation.
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {Worker} from 'node:worker_threads';
import {fileImports} from './wasm-task-files.mjs';
import {networkImports} from './wasm-task-network.mjs';

export function load(directory, mode) {
    return new WebAssembly.Module(readFileSync(join(directory, 'spawn-' + mode + '.wasm')));
}

export function checkLayout(guest) {
    if (guest.__stack_pointer.value >= 65536 || guest.__heap_base.value > 65536)
        throw new Error('module overlaps the reserved join words');
}

// Tickets and terminal states share the high 16 bits. Use unsigned
// generations even when Wasm passes a negative i32 to start_worker.
function lastGroup(peer) {
    return peer.tickets.length ? peer.tickets.at(-1) >>> 16 : 0;
}

async function drain(peer) {
    const {worker, reports, tickets, threadId, workerStackTop} = peer;
    const exit = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
    worker.postMessage({shutdown: true});
    const [code] = await exit;
    if (code !== 0 || reports.length !== tickets.length ||
        reports.some((r, i) => r.ticket !== tickets[i] || r.threadId !== threadId ||
            r.completed !== 1 || r.stack !== workerStackTop))
        throw new Error('worker report, claim or shutdown mismatch');
}

export function taskLaneCancelled(words) {
    for (let slot = 0; slot < words.length; ++slot) {
        const state = Atomics.load(words, slot) & 65535;
        if (state === 3 || state === 5) return true;
    }
    return false;
}

export async function execute(module, threaded = true, workers = 1, grants) {
    if (!Number.isInteger(workers) || workers < 1 || workers > 8)
        throw new Error('expected 1 to 8 Wasm workers');
    const memory = new WebAssembly.Memory({initial: 4, maximum: 4, shared: true});
    const words = new Uint32Array(memory.buffer, 65536, workers);
    // Page zero holds owner frames and page one the join words. Pages
    // two and three hold eight disjoint downward-growing stacks. The
    // compiler bounds the sum of all generated frames at 16 KiB.
    const peers = Array.from({length: workers}, (_, slot) => ({
        tickets: [], reports: [], workerStackTop: 4 * 65536 - slot * 16384,
    }));
    let workerError;
    const laneCancelled = () => taskLaneCancelled(words);
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        ...fileImports(memory, grants, 0, laneCancelled),
        ...networkImports(memory, grants?.network, laneCancelled),
        start_worker(selector, ticket) {
            const slot = selector - 1;
            const peer = peers[slot];
            const frame = ticket & 65535;
            // Each group starts with selector one and fills consecutive
            // slots. Later slots can skip generations but never repeat.
            const group = peers[0].tickets.length + (selector === 1 ? 1 : 0);
            if (!peer || !group || (ticket >>> 16) !== group ||
                lastGroup(peer) >= group ||
                (slot && lastGroup(peers[slot - 1]) !== group) ||
                peers.some(other => other.tickets.at(-1) === ticket) ||
                Atomics.load(words, slot) !== (ticket >>> 0) ||
                !frame || (frame & 3) || frame < guest.__stack_pointer.value || frame >= top)
                throw new Error('invalid generated task ticket');
            peer.tickets.push(ticket);
            if (!threaded) return -1;
            if (!peer.worker) {
                peer.worker = new Worker(new URL('wasm-task-worker.mjs', import.meta.url), {
                    trackUnmanagedFds: false,
                    workerData: {module, memory, slot, grants, workerStackTop: peer.workerStackTop},
                });
                peer.threadId = peer.worker.threadId;
                peer.worker.on('message', reply => peer.reports.push(reply));
                // Keep failures observable even if the owner times out in Wasm.
                peer.worker.on('error', error => { workerError = error; });
            }
            peer.worker.postMessage({ticket});
            return peer.threadId;
        },
    }}).exports;
    checkLayout(guest);
    const top = guest.__stack_pointer.value;
    if (guest.worker_count() !== workers) throw new Error('worker count differs from the compiled module');
    try {
        const result = guest.uni_run();
        const submissions = peers[0].tickets.length;
        if (!submissions) throw new Error('no parallel group executed');
        if (guest.__stack_pointer.value !== top || peers.some((peer, slot) =>
            peer.tickets.length && Atomics.load(words, slot) !== lastGroup(peer) * 65536 + 2))
            throw new Error('incomplete task join or stack restoration');
        const active = peers.filter(peer => peer.worker);
        await Promise.all(active.map(drain));
        const report = {result, submissions, threadId: peers[0].threadId};
        if (workers > 1) report.threadIds = active.map(peer => peer.threadId);
        if (grants?.reads) {
            report.fileReadsByLane = Array.from(grants.reads);
            if (grants.writes.some(Boolean)) report.fileWritesByLane = Array.from(grants.writes);
        }
        return report;
    } catch (error) {
        // Retire all pending frames before reporting any trap. A peer can
        // still be active while the owner is handling another peer's failure.
        for (const [slot, peer] of peers.entries()) {
            if (peer.tickets.length) guest.cancel_peer_at(slot, peer.tickets.at(-1));
        }
        for (const [slot, peer] of peers.entries()) {
            const group = lastGroup(peer);
            if (group && Atomics.load(words, slot) === group * 65536 + 5)
                throw new Error(`Wasm worker trapped in task group ${group}`, {cause: error});
        }
        throw error;
    } finally {
        await Promise.all(peers.map(peer => peer.worker?.terminate()));
        if (workerError) throw workerError;
    }
}
