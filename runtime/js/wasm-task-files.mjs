import {closeSync, constants, fstatSync, openSync, readSync} from 'node:fs';

export function preopen(paths, workers) {
    if (paths.length > 32) throw new Error('expected at most 32 --read-file grants');
    if (!paths.length) return undefined;
    if (!['linux', 'darwin'].includes(process.platform))
        throw new Error('--read-file requires Linux or macOS');
    const files = [];
    const identities = new Set();
    function dispose() {
        for (const {fd} of files) closeSync(fd);
    }
    try {
        for (const path of paths) {
            const fd = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK);
            files.push({fd, name: Buffer.from(path).toString('hex')});
            const stat = fstatSync(fd, {bigint: true});
            if (!stat.isFile()) throw new Error(`--read-file requires a regular file: ${path}`);
            const identity = `${stat.dev}:${stat.ino}`;
            if (identities.has(identity)) throw new Error(`duplicate --read-file identity: ${path}`);
            identities.add(identity);
        }
    } catch (error) {
        dispose();
        throw error;
    }
    const states = new Int32Array(new SharedArrayBuffer(files.length * 4));
    const reads = new Uint32Array(new SharedArrayBuffer((workers + 1) * 4));
    return {grants: {files, states, reads}, dispose};
}

export function fileImports(memory, grants, lane = 0) {
    if (!grants) return {};
    const {files, states, reads} = grants;
    function bytes(pointer, count) {
        return Buffer.from(memory.buffer, pointer >>> 0, count >>> 0);
    }
    function read(handle, pointer, count, position) {
        const index = handle - 1;
        if (!files[index] || Atomics.load(states, index) !== 1) return -1;
        const buffer = bytes(pointer, count);
        if (!buffer.length) return 0;
        // Node treats negative positions as cursor-relative. Reject unsigned
        // Wasm offsets outside the signed host file offset range.
        if (position !== null && position < 0n) return -1;
        try {
            const n = readSync(files[index].fd, buffer, 0, buffer.length, position);
            Atomics.add(reads, lane, 1);
            return n;
        } catch {
            return -1;
        }
    }
    return {
        path_open(pointer, count, directory) {
            if (lane || directory) return -12;
            const name = bytes(pointer, count).toString('hex');
            const index = files.findIndex(file => file.name === name);
            return index >= 0 && Atomics.compareExchange(states, index, 0, 1) === 0 ? index + 1 : -12;
        },
        file_read(handle, pointer, count) {
            return read(handle, pointer, count, null);
        },
        file_read_at(handle, pointer, count, position) {
            return read(handle, pointer, count, position);
        },
        file_close(handle) {
            // The caller retires the guest handle. Physical descriptors stay
            // pinned until every worker has exited.
            const index = handle - 1;
            return !lane && files[index] && Atomics.compareExchange(states, index, 1, 2) === 1 ? 0 : -1;
        },
    };
}
