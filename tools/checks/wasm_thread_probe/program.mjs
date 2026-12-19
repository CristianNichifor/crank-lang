// Fresh memory per run. Only programs without host effects beyond task
// dispatch are eligible for independent differential execution.
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {Worker} from 'node:worker_threads';

function load(mode) {
    return new WebAssembly.Module(readFileSync(join(process.argv[2], 'spawn-' + mode + '.wasm')));
}

function checkLayout(guest) {
    if (guest.__stack_pointer.value >= 65536 || guest.__heap_base.value > 65536)
        throw new Error('module overlaps the reserved join word');
}

async function execute(module, threaded) {
    const memory = new WebAssembly.Memory({initial: 4, maximum: 4, shared: true});
    const word = new Uint32Array(memory.buffer, 65536, 1);
    const tickets = [], reports = [];
    let worker, threadId, workerError;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(selector, ticket) {
            const frame = ticket & 65535;
            if (selector !== 1 || (ticket >>> 16) !== tickets.length + 1 ||
                Atomics.load(word, 0) !== (ticket >>> 0) ||
                frame < guest.__stack_pointer.value || frame >= top)
                throw new Error('invalid generated task ticket');
            tickets.push(ticket);
            if (!threaded) return -1;
            if (!worker) {
                worker = new Worker(new URL('worker.mjs', import.meta.url), {
                    workerData: {mode: 'spawn-group', module, memory, workerStackTop: 3 * 65536},
                });
                threadId = worker.threadId;
                worker.on('message', reply => reports.push(reply));
                // Keep failures observable even if the owner times out in Wasm.
                worker.on('error', error => { workerError = error; });
            }
            worker.postMessage({ticket});
            return threadId;
        },
    }}).exports;
    checkLayout(guest);
    const top = guest.__stack_pointer.value;
    try {
        const result = guest.uni_run();
        if (!tickets.length) throw new Error('no parallel group executed');
        if (guest.__stack_pointer.value !== top || Atomics.load(word, 0) !== tickets.length * 65536 + 2)
            throw new Error('incomplete task join or stack restoration');
        if (worker) {
            const exit = once(worker, 'exit', {signal: AbortSignal.timeout(5000)});
            worker.postMessage({shutdown: true});
            const [code] = await exit;
            if (code !== 0 || reports.length !== tickets.length ||
                reports.some((r, i) => r.ticket !== tickets[i] || r.threadId !== threadId ||
                    r.completed !== 1 || r.duplicate !== 0 || r.stack !== 3 * 65536))
                throw new Error('worker report, claim or shutdown mismatch');
        }
        return {result, submissions: tickets.length, threadId};
    } finally {
        await worker?.terminate();
        if (workerError) throw workerError;
    }
}

try {
    const module = load('threaded');
    if (process.argv[3] === 'run') {
        console.log(JSON.stringify(await execute(module, true)));
    } else {
        const plain = load('scalar');
        const scalarGuest = new WebAssembly.Instance(plain).exports;
        checkLayout(scalarGuest);
        const scalar = scalarGuest.uni_run();
        const refused = await execute(module, false);
        const worker = await execute(module, true);
        if (scalar !== refused.result || scalar !== worker.result || refused.submissions !== worker.submissions)
            throw new Error('scalar, refusal and worker paths disagree');
        console.log(JSON.stringify({scalar, refused: refused.result, threaded: worker.result,
                                    submissions: worker.submissions, workerThreadId: worker.threadId}));
    }
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
