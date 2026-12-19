import {workerData, parentPort, threadId} from 'node:worker_threads';

const {module, memory, argument, workerStackTop, mode, token} = workerData;
if (mode === 'stall') {
    // Accepted startup deliberately never completes guest work.
    setInterval(() => {}, 1000);
} else if (mode === 'spawn-group') {
    const guest = new WebAssembly.Instance(module, {
        env: {memory, start_worker: () => -1},
    }).exports;
    guest.__stack_pointer.value = workerStackTop;
    parentPort.on('message', function handle({ticket, shutdown}) {
        if (shutdown) {
            parentPort.off('message', handle);
            parentPort.close();
            return;
        }
        const completed = guest.run_peer(ticket);
        const duplicate = guest.run_peer(ticket);
        parentPort.postMessage({threadId, ticket, completed, duplicate, stack: guest.__stack_pointer.value});
    });
} else {
    const guest = new WebAssembly.Instance(module, {
        env: {memory, start_worker: () => -1},
    }).exports;
    // Each instance owns its mutable stack pointer, but stack regions in
    // linear memory must be disjoint before entering its C functions.
    guest.__stack_pointer.value = workerStackTop;
    const slotAddress = workerStackTop - 2 * 16384;
    guest.stack_slot(slotAddress);
    const slot = new Uint32Array(memory.buffer, slotAddress, 1)[0];
    if (mode === 'persistent') {
        // Report only after returning from Wasm. A matching report tells
        // the owner that this instance has stopped touching that job.
        parentPort.on('message', function handle({token, pauseAfter, cancel, shutdown}) {
            if (shutdown) {
                // Earlier requests on this FIFO have returned from Wasm.
                parentPort.off('message', handle);
                parentPort.close();
                return;
            }
            const result = cancel ? guest.cancel_peer(argument, token)
                                  : guest.worker_entry(argument, token, pauseAfter);
            parentPort.postMessage({threadId, token, result, cancel, stack: guest.__stack_pointer.value, slot});
        });
    } else {
        if (mode === 'startup-failure') {
            // A host accepted the job, then failed before worker entry.
            if (!guest.cancel_peer(argument, token)) throw new Error('Pending peer was not cancelled');
        }
        if (mode === 'late') {
            // Wait until the caller has timed out, even if this worker started early.
            const gate = new Int32Array(memory.buffer, argument + 6 * 4, 1);
            if (Atomics.wait(gate, 0, 0, 5000) === 'timed-out')
                throw new Error('Late-start test gate was never released');
        }
        const iterations = new Uint32Array(memory.buffer, argument + 4, 1)[0];
        const pauseAfter = mode === 'running' || mode === 'cancel-running' ? 1 : mode === 'finishing' ? iterations : 0;
        const completed = guest.worker_entry(argument, token, pauseAfter);
        // Simulate clean worker exit after publishing completion but before
        // handing its final report to the host.
        if (mode !== 'exit-before-report')
            parentPort.postMessage({threadId, stack: guest.__stack_pointer.value, slot, completed});
    }
}
