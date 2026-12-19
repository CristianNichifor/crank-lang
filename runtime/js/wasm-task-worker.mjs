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
    const completed = guest.run_peer(ticket);
    parentPort.postMessage({threadId, ticket, completed, stack: guest.__stack_pointer.value});
});
