// Browser host for the fixed probe binaries only. Never enter threaded Wasm
// on the page. A private MessageChannel lets the workers communicate directly.
const stateAddress = 65536;
const iterations = 1000;

async function scalar(bytes, reason) {
    const {instance} = await WebAssembly.instantiate(bytes);
    const result = instance.exports.run_jobs(stateAddress, iterations, 0n);
    return {mode: 'scalar', reason, result};
}

export async function runBrowserProbe(scalarBytes, threadedBytes) {
    if (globalThis.isSecureContext !== true || globalThis.crossOriginIsolated !== true)
        return scalar(scalarBytes, 'isolation unavailable');
    if (typeof Worker !== 'function' || typeof MessageChannel !== 'function' ||
        typeof SharedArrayBuffer !== 'function' || typeof globalThis.Atomics?.wait !== 'function')
        return scalar(scalarBytes, 'worker features unavailable');

    const workers = [];
    let channel, timer, submitted = false;
    try {
        const module = await WebAssembly.compile(threadedBytes);
        const memory = new WebAssembly.Memory({initial: 4, maximum: 4, shared: true});
        if (!(memory.buffer instanceof SharedArrayBuffer)) throw new Error('Memory is not shared');
        channel = new MessageChannel();
        const {caller, peer} = await new Promise((resolve, reject) => {
            timer = setTimeout(() => reject(new Error('Browser worker timed out')), 10000);
            const ready = new Set(), reports = {};
            for (const [role, port] of [['caller', channel.port1], ['peer', channel.port2]]) {
                const worker = new Worker(new URL('browser-worker.mjs', import.meta.url), {type: 'module'});
                workers.push(worker);
                worker.onerror = worker.onmessageerror = () => reject(new Error(role + ' worker failed'));
                worker.onmessage = ({data}) => {
                    if (!submitted && data === 'ready') {
                        ready.add(role);
                        if (ready.size !== 2) return;
                        try {
                            // A synchronous clone failure leaves the request unqueued.
                            workers[0].postMessage({run: true, iterations, stateAddress});
                            // Later failures may follow guest effects. Never replay.
                            submitted = true;
                        } catch (error) {
                            reject(error);
                        }
                    } else if (submitted && data?.role === role && !reports[role]) {
                        reports[role] = data;
                        if (reports.caller && reports.peer) resolve(reports);
                    } else {
                        reject(new Error('Unexpected worker message'));
                    }
                };
                worker.postMessage({role, module, memory, port}, [port]);
            }
        });
        if (caller.result !== iterations * (iterations + 1) || peer.result !== 1) throw new Error('Threaded guest did not complete');
        return {mode: 'threaded', result: caller.result, caller, peer,
                state: [...new Uint32Array(memory.buffer, stateAddress, 8)]};
    } catch (error) {
        if (submitted) throw error;
        return scalar(scalarBytes, 'worker setup failed');
    } finally {
        clearTimeout(timer);
        channel?.port1.close();
        channel?.port2.close();
        for (const worker of workers) {
            worker.onmessage = null;
            worker.terminate();
        }
    }
}
