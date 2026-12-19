// One instance per dedicated module Worker. The page owns termination.
if (typeof DedicatedWorkerGlobalScope !== 'function' || !(globalThis instanceof DedicatedWorkerGlobalScope))
    throw new Error('Threaded guest entry requires a dedicated Worker');
if (!globalThis.crossOriginIsolated || !globalThis.isSecureContext)
    throw new Error('Worker is not cross-origin isolated');

globalThis.onmessage = ({data: {role, module, memory, port}}) => {
    globalThis.onmessage = null;
    if (!(memory.buffer instanceof SharedArrayBuffer) || !['caller', 'peer'].includes(role))
        throw new Error('Invalid worker initialization');
    let previous = 0, cancelPeer = false;
    const guest = new WebAssembly.Instance(module, {env: {
        memory,
        start_worker(selector, address) {
            if (role !== 'caller' || selector !== 1 || address !== 65536) return -1;
            const token = guest.generation(address);
            if (cancelPeer && !guest.cancel_peer(address, token))
                throw new Error('Peer cancellation failed');
            port.postMessage({address, token});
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
            const {token, stateAddress} = data;
            if (data.run !== true || stateAddress !== 65536 || data.iterations !== 1000 ||
                token !== previous + 1 || typeof data.cancelPeer !== 'boolean')
                throw new Error('Invalid caller entry');
            // A new submission acknowledges both reports from the previous job.
            if (previous && !guest.release_slot(stateAddress, previous))
                throw new Error('Cannot release previous generation');
            cancelPeer = data.cancelPeer;
            const result = guest.run_jobs(stateAddress, data.iterations, 5_000_000_000n);
            if (guest.generation(stateAddress) !== token) throw new Error('Invalid caller generation');
            previous = token;
            globalThis.postMessage({role, top, slot, token, result});
        };
    } else {
        port.onmessage = ({data: {address, token}}) => {
            if (address !== 65536 || token !== previous + 1 || guest.generation(address) !== token)
                throw new Error('Invalid peer entry');
            const result = guest.worker_entry(address, token, 0);
            previous = token;
            globalThis.postMessage({role, top, slot, token, result});
        };
    }
    globalThis.postMessage('ready');
};
