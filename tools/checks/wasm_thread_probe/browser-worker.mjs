// One instance per dedicated module Worker. The page owns termination.
if (typeof DedicatedWorkerGlobalScope !== 'function' || !(globalThis instanceof DedicatedWorkerGlobalScope))
    throw new Error('Threaded guest entry requires a dedicated Worker');
if (!globalThis.crossOriginIsolated || !globalThis.isSecureContext)
    throw new Error('Worker is not cross-origin isolated');

globalThis.onmessage = ({data: {role, module, memory, port}}) => {
    globalThis.onmessage = null;
    if (!(memory.buffer instanceof SharedArrayBuffer) || !['caller', 'peer'].includes(role))
        throw new Error('Invalid worker initialization');
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(selector, address) {
            if (role !== 'caller' || selector !== 1 || address !== 65536) return -1;
            port.postMessage({address, token: guest.generation(address)});
            return 1;
        },
    }}).exports;
    if (role === 'peer') guest.__stack_pointer.value = 3 * 65536;
    const top = guest.__stack_pointer.value;
    const slotAddress = role === 'caller' ? 65536 + 32 : 2 * 65536;
    guest.stack_slot(slotAddress);
    const slot = new Uint32Array(memory.buffer, slotAddress, 1)[0];
    if (slot < top - 16384 || slot >= top || (role === 'caller' && top >= 65536))
        throw new Error('Invalid stack region');

    if (role === 'caller') {
        globalThis.onmessage = ({data}) => {
            globalThis.onmessage = null;
            if (data.run !== true || data.stateAddress !== 65536 || data.iterations !== 1000)
                throw new Error('Invalid caller entry');
            const result = guest.run_jobs(data.stateAddress, data.iterations, 5_000_000_000n);
            globalThis.postMessage({role, top, slot, result});
        };
    } else {
        port.onmessage = ({data}) => {
            port.close();
            if (data.address !== 65536 || data.token !== 1) throw new Error('Invalid peer entry');
            const result = guest.worker_entry(data.address, data.token, 0);
            globalThis.postMessage({role, top, slot, result});
        };
    }
    globalThis.postMessage('ready');
};
