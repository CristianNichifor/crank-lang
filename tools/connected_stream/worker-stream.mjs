import {openSlots} from '../../runtime/js/wasm-task-grants.mjs';
import {readFileSync} from 'node:fs';
import {preopen} from '../../runtime/js/wasm-task-files.mjs';
import {openNetwork} from '../../runtime/js/wasm-task-network.mjs';

try {
    const [backend, path, slots, readFd, writeFd, mode, ...options] = process.argv.slice(2);
    const windowsNowait = options.length % 2 !== 0 && options.at(-1) === '--windows-nowait';
    if (windowsNowait) options.pop();
    const ready = windowsNowait && options.at(-2) === '--windows-network-ready'
        ? options.splice(-2)[1] : undefined;
    const workers = Number(slots);
    const opened = mode === 'slots' ? openSlots(readFd, Number(writeFd)) : openNetwork(Number(readFd), Number(writeFd), windowsNowait, ready,
        ['preconnected', 'request', 'batch'].indexOf(mode));
    let files;
    try {
        files = preopen(options, workers);
        const grants = {...files?.grants, network: opened.network};
        if (backend === 'wasm') {
            const {execute, load} = await import('../../runtime/js/wasm-tasks.mjs');
            process.exitCode = (await execute(load(path, 'threaded'), true, workers, grants)).result;
        } else if (backend === 'direct-wasm') {
            const {execute} = await import('../../runtime/js/wasm-direct-tasks.mjs');
            const module = new WebAssembly.Module(readFileSync(path));
            process.exitCode = (await execute(module, workers, grants)).result;
        } else {
            throw new Error('unknown Wasm worker backend');
        }
    } finally {
        files?.dispose();
        opened.dispose();
    }
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
