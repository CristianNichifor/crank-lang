import {workerData, parentPort, threadId} from 'node:worker_threads';

const {module, memory, workerStackTop} = workerData;
const guest = new WebAssembly.Instance(module, {
    env: {memory, start_worker() { throw new Error('nested task submission'); }},
}).exports;
guest.__stack_pointer.value = workerStackTop;
parentPort.on('message', function handle({ticket, shutdown}) {
    if (shutdown) {
        parentPort.off('message', handle);
        parentPort.close();
        return;
    }
    let completed;
    try {
        completed = guest.run_peer(ticket);
    } catch (error) {
        // The caller can be asleep inside Wasm and cannot service Node error
        // events. Publish failure only for our own claim, then wake the join.
        const join = new Int32Array(memory.buffer, 65536, 1);
        const generation = ticket & ~65535;
        const claimed = generation | 1;
        if (Atomics.compareExchange(join, 0, claimed, generation | 5) !== claimed)
            throw error;
        Atomics.notify(join, 0, 1);
        return;
    }
    parentPort.postMessage({threadId, ticket, completed, stack: guest.__stack_pointer.value});
});
