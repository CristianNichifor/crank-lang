import {workerData, parentPort, threadId} from 'node:worker_threads';

const {module, memory, slot, workerStackTop} = workerData;
const guest = new WebAssembly.Instance(module, {
    env: {memory, start_worker() { throw new Error('nested task submission'); }},
}).exports;
guest.__stack_pointer.value = workerStackTop;
const run = slot === 0 ? guest.run_peer : guest.run_peer_second;
parentPort.on('message', function handle({ticket, shutdown}) {
    if (shutdown) {
        parentPort.off('message', handle);
        parentPort.close();
        return;
    }
    let completed;
    try {
        completed = run(ticket);
    } catch (error) {
        // The caller can be asleep inside Wasm and cannot service Node error
        // events. Publish failure only for our own claim, then wake the join.
        const join = new Int32Array(memory.buffer, 65536, 2);
        const generation = ticket & ~65535;
        const claimed = generation | 1;
        if (Atomics.compareExchange(join, slot, claimed, generation | 5) !== claimed)
            throw error;
        // The owner may be waiting on either peer when this one traps.
        Atomics.notify(join, slot, 1);
        Atomics.notify(join, 1 - slot, 1);
        return;
    }
    parentPort.postMessage({threadId, ticket, completed, stack: guest.__stack_pointer.value});
});
