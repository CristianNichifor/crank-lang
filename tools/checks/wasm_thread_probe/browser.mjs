// Browser host for the fixed probe binaries only. Never enter threaded Wasm
// on the page. A private MessageChannel lets the workers communicate directly.
const stateAddress = 65536;
const iterations = 1000;

export async function runBrowserProbe(scalarBytes, threadedBytes) {
    const [run] = await runBrowserBatch(scalarBytes, threadedBytes, ['run']);
    return run;
}

export async function runBrowserBatch(scalarBytes, threadedBytes, requests) {
    if (!Array.isArray(requests) || !requests.length || requests.length > 0x1fffffff)
        throw new Error('Invalid batch size');
    const jobs = [...requests];
    if (jobs.some(job => job !== 'run' && job !== 'cancel-peer'))
        throw new Error('Invalid job');

    async function scalar(reason) {
        // The scalar binary has no cancellable peer. Refuse before any effects.
        if (jobs.includes('cancel-peer')) throw new Error('Peer cancellation requires workers');
        const {instance} = await WebAssembly.instantiate(scalarBytes);
        return jobs.map(() => ({mode: 'scalar', reason,
            result: instance.exports.run_jobs(stateAddress, iterations, 0n)}));
    }

    if (globalThis.isSecureContext !== true || globalThis.crossOriginIsolated !== true)
        return scalar('isolation unavailable');
    if (typeof Worker !== 'function' || typeof MessageChannel !== 'function' ||
        typeof SharedArrayBuffer !== 'function' || typeof globalThis.Atomics?.wait !== 'function')
        return scalar('worker features unavailable');

    const workers = [];
    let channel, timer, submitted = false;
    try {
        const module = await WebAssembly.compile(threadedBytes);
        const memory = new WebAssembly.Memory({initial: 4, maximum: 4, shared: true});
        if (!(memory.buffer instanceof SharedArrayBuffer)) throw new Error('Memory is not shared');
        channel = new MessageChannel();
        return await new Promise((resolve, reject) => {
            timer = setTimeout(() => reject(new Error('Browser worker timed out')), 10000);
            const ready = new Set(), results = [];
            let reports, token;
            function submit() {
                token = results.length + 1;
                reports = {};
                workers[0].postMessage({run: true, iterations, stateAddress, token,
                                        cancelPeer: jobs[token - 1] === 'cancel-peer'});
                // Only a synchronous failure of the first submission permits fallback.
                submitted = true;
            }
            function receive(role, data) {
                if (!submitted && data === 'ready') {
                    ready.add(role);
                    if (ready.size === 2) submit();
                    return;
                }
                if (!submitted || data?.role !== role || !Number.isInteger(data.token) || data.token < 1)
                    throw new Error('Unexpected worker message');
                if (data.token < token) return; // A delayed report cannot join another job.
                if (data.token !== token || reports[role]) throw new Error('Unexpected worker generation');
                reports[role] = data;
                const {caller, peer} = reports;
                if (!caller || !peer) return;
                const cancelled = jobs[token - 1] === 'cancel-peer';
                const state = [...new Uint32Array(memory.buffer, stateAddress, 8)];
                if (caller.result !== (cancelled ? -1 : iterations * (iterations + 1)) ||
                    peer.result !== (cancelled ? 0 : 1) || state[4] !== (cancelled ? 2 : 1) ||
                    state[5] !== token * 8 + (cancelled ? 5 : 4))
                    throw new Error('Threaded guest did not complete');
                results.push({mode: 'threaded', result: caller.result, caller, peer, state});
                // Both instances have returned from Wasm before the owner can release.
                if (results.length === jobs.length) resolve(results);
                else submit();
            }
            for (const [role, port] of [['caller', channel.port1], ['peer', channel.port2]]) {
                const worker = new Worker(new URL('browser-worker.mjs', import.meta.url), {type: 'module'});
                workers.push(worker);
                worker.onerror = worker.onmessageerror = () => reject(new Error(role + ' worker failed'));
                worker.onmessage = ({data}) => {
                    try { receive(role, data); }
                    catch (error) { reject(error); }
                };
                worker.postMessage({role, module, memory, port}, [port]);
            }
        });
    } catch (error) {
        if (submitted) throw error;
        return scalar('worker setup failed');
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
