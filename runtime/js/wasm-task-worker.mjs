import {workerData, parentPort, threadId} from 'node:worker_threads';
import {fileImports} from './wasm-task-files.mjs';
import {networkImports} from './wasm-task-network.mjs';
import {taskLaneCancelled} from './wasm-tasks.mjs';

const {module, memory, slot, grants, workerStackTop} = workerData;
let join;
const laneCancelled = () => join && taskLaneCancelled(join);
const guest = new WebAssembly.Instance(module, {
    env: {
        memory, ...fileImports(memory, grants, slot + 1, laneCancelled),
        ...networkImports(memory, grants?.network, laneCancelled),
        start_worker() { throw new Error('nested task submission'); },
    },
}).exports;
guest.__stack_pointer.value = workerStackTop;
const workers = guest.worker_count();
join = new Int32Array(memory.buffer, 65536, workers);
parentPort.on('message', function handle({ticket, shutdown}) {
    if (shutdown) {
        parentPort.off('message', handle);
        parentPort.close();
        return;
    }
    let completed;
    try {
        completed = guest.run_peer_at(slot, ticket);
    } catch (error) {
        // The caller can be asleep inside Wasm and cannot service Node error
        // events. Publish failure only for our own claim, then wake the join.
        const generation = ticket & ~65535;
        const claimed = generation | 1;
        if (Atomics.compareExchange(join, slot, claimed, generation | 5) !== claimed)
            throw error;
        // The owner may be waiting on any peer when this one traps.
        for (let i = 0; i < workers; ++i) Atomics.notify(join, i, 1);
        return;
    }
    parentPort.postMessage({threadId, ticket, completed, stack: guest.__stack_pointer.value});
});
