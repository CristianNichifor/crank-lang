import {slotImports} from './wasm-task-grants.mjs';
import {join} from 'node:path';
import {closeSync, fstatSync, readdirSync, rmdirSync, readSync, writeSync} from 'node:fs';
import {operationCancellation} from './wasm-task-cancel.mjs';

const available = 0, claimed = 1, closed = 2;
const state = 0, readBusy = 1, writeBusy = 2, stale = 3;
const invalid = -1;
const transferLimit = 65536;

export function openNetwork(reader, writer, windowsNowait, ready, mode = 0) {
    const windows = process.platform === 'win32';
    const privateFd = fd => Number.isInteger(fd) && fd >= 3 && fd <= 0x7fffffff;
    // The Windows launcher supplies private PIPE_NOWAIT stdio handles.
    // Node does not classify these named pipes as POSIX FIFOs.
    const valid = windows ? windowsNowait && ready && reader === 0 && writer === 1
        : !windowsNowait && !ready && privateFd(reader) && privateFd(writer) && reader !== writer;
    if (![0, 1, 2].includes(mode) || !valid || (!windows && ![reader, writer].every(fd => fstatSync(fd).isFIFO())))
        throw new Error('invalid preconnected worker pipe grant');
    const words = new Int32Array(new SharedArrayBuffer((windows ? 4 : 3) * Int32Array.BYTES_PER_ELEMENT));
    const network = {reader, writer, words, windowsNowait, ready, mode};
    return {network, dispose: () => close(network)};
}

function close({words, reader, writer}) {
    if (Atomics.exchange(words, state, closed) === closed) return invalid;
    let result = 0;
    for (const fd of [writer, reader]) {
        try { closeSync(fd); }
        catch { result = invalid; }
    }
    return result;
}

// A Windows pipe read commits bytes before its count marker is removed.
// A sharing violation during removal must never discard that progress or
// cause another read using the stale count. Only the readBusy holder enters.
function acknowledge(words, path) {
    for (let attempt = 0; ; ++attempt) {
        try {
            rmdirSync(path);
            return;
        } catch (error) {
            if (attempt === 4 || !['EBUSY', 'EPERM', 'EACCES', 'EINTR'].includes(error.code)) {
                // Refuse subsequent reads on every lane. Close remains valid.
                Atomics.store(words, stale, 1);
                return;
            }
            Atomics.wait(words, stale, 0, 1 << attempt);
        }
    }
}

export function networkImports(memory, network, laneCancelled) {
    if (network?.slots) return slotImports(memory, network);
    // All instances in one invocation share the claim and one operation
    // slot per direction. The launcher owns the socket and passes its pipe ends.
    const {words, reader, writer, windowsNowait, ready} = network ?? {};

    function transfer(pointer, count, reading, token) {
        if (!words || Atomics.load(words, state) !== claimed) return invalid;
        const memorySize = memory.buffer.byteLength;
        if (pointer < 0 || count < 0 || pointer > memorySize || count > memorySize - pointer)
            throw new WebAssembly.RuntimeError('invalid worker network buffer');
        if (!count) return 0;
        const cancellation = operationCancellation(token, laneCancelled);
        const initial = cancellation.status();
        if (initial) return initial === -2 ? -2 : invalid;
        // An overlapping use cannot occur in a checked guest. Reject it
        // before any transfer instead of queueing another owner.
        const busy = reading ? readBusy : writeBusy;
        if (Atomics.compareExchange(words, busy, 0, 1)) return invalid;
        try {
            if (Atomics.load(words, state) !== claimed) return invalid;
            const bytes = Buffer.from(memory.buffer, pointer, Math.min(count, transferLimit));
            for (;;) {
                const stopped = cancellation.status();
                if (stopped) return stopped === -2 ? -2 : invalid;
                try {
                    if (reading && ready) {
                        // Only the holder of readBusy can consume a published
                        // count. A timeout leaves the entry for the next read.
                        if (Atomics.load(words, stale)) return invalid;
                        const [entry] = readdirSync(ready);
                        if (entry !== undefined) {
                            const available = Number(entry);
                            if (!Number.isSafeInteger(available) || available < 0) return invalid;
                            if (!available) return 0;
                            const status = cancellation.status();
                            if (status) return status === -2 ? -2 : invalid;
                            const received = readSync(reader, bytes.subarray(0, available));
                            acknowledge(words, join(ready, entry));
                            return received;
                        }
                    } else {
                        const result = reading ? readSync(reader, bytes) : writeSync(writer, bytes);
                        if (reading || result || !windowsNowait) return result;
                    }
                } catch (error) {
                    if (reading && error.code === 'EPIPE') return 0;
                    if (error.code === 'EINTR') continue;
                    if (!['EAGAIN', 'EWOULDBLOCK'].includes(error.code)) return invalid;
                }
                // Retry a bounded, nonblocking syscall. No guest operation
                // remains in flight while sleeping or on timeout.
                const waited = cancellation.wait();
                if (waited) return waited === -2 ? -2 : invalid;
            }
        } finally {
            Atomics.store(words, busy, 0);
        }
    }

    return {
        net_take() {
            return words && Atomics.compareExchange(words, state, available, claimed) === available ? network.mode : invalid;
        },
        net_read: (pointer, count) => transfer(pointer, count, true),
        net_write: (pointer, count) => transfer(pointer, count, false),
        net_read_cancel: (pointer, count, token) => transfer(pointer, count, true, token),
        net_write_cancel: (pointer, count, token) => transfer(pointer, count, false, token),
        net_close(handle) {
            if (handle !== 1 || !words || Atomics.compareExchange(words, readBusy, 0, 1)) return invalid;
            try {
                if (Atomics.compareExchange(words, writeBusy, 0, 1)) return invalid;
                try {
                    return Atomics.load(words, state) === claimed ? close(network) : invalid;
                } finally {
                    Atomics.store(words, writeBusy, 0);
                }
            } finally {
                Atomics.store(words, readBusy, 0);
            }
        },
    };
}
