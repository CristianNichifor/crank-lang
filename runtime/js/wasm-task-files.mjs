import {closeSync, constants, fstatSync, mkdirSync, mkdtempSync, openSync, readdirSync, readSync, statSync, writeFileSync, writeSync} from 'node:fs';
import {join} from 'node:path';
import {nodeFiles, windowsDirectoryAddon} from './wasm-node-files.mjs';
import {decodeOutput, formatFloat} from './wasm-runtime.mjs';
import {operationCancellation} from './wasm-task-cancel.mjs';

const read = 1, write = 2, directory = 4;
const invalid = -1, denied = -12;
const slotCount = 1024, stride = 4;
const windows = process.platform === 'win32';
const posixGrants = ['linux', 'darwin'].includes(process.platform);

function fileIdentity(stat) {
    // An unavailable Windows file index must never authorize group dispatch.
    if (windows && stat.ino === 0n) return null;
    return windows ? `${BigInt.asUintN(32, stat.dev)}:${BigInt.asUintN(64, stat.ino)}` : `${stat.dev}:${stat.ino}`;
}
function nativeIdentity(fd) {
    const native = nodeFiles.grantIdentity(fd);
    if (typeof native !== 'string') return {};
    const [volume, index, disk, file] = native.split(':');
    return {legacy: `${volume}:${index}`, identity: `${disk}:${file}`};
}
const rightsByFlag = new Map([
    ['--read-file', read],
    ['--read-dir', read | directory], ['--write-dir', read | write | directory],
]);
const streamByFlag = new Map([['--stdin', 0], ['--stdout', 1], ['--stderr', 2]]);

export function parseRunnerArgs(argv) {
    const args = [...argv];
    let reportFile;
    // The launcher appends this option after all grants.
    if (args.at(-2) === '--report-file') {
        reportFile = args.pop();
        args.pop();
    }
    for (let i = 0; i < args.length; ++i) {
        if (rightsByFlag.has(args[i]) || ['--nonblocking-stream', '--windows-stdin-ready'].includes(args[i])) ++i;
        else if (!reportFile && args[i] === '--stdout')
            throw new Error('--stdout requires --report-file');
    }
    return {args, reportFile};
}

export function writeRunnerReport(report, reportFile) {
    const json = JSON.stringify(report) + '\n';
    if (reportFile === undefined) process.stdout.write(json);
    else writeFileSync(reportFile, json);
}

export function preopen(args, workers) {
    if (!Number.isInteger(workers) || workers < 1 || workers > 8)
        throw new Error('expected 1 to 8 Wasm workers');
    if (!args.length) return undefined;
    const files = [];
    const nonblocking = new Set();
    let stdinReady;
    const streams = [-1, -1, -1];
    const pollable = [false, false, false];
    const ownedStreams = [];
    const identities = new Set();
    const entries = new Int32Array(new SharedArrayBuffer(slotCount * stride * 4));
    const streamLocks = new Int32Array(new SharedArrayBuffer(3 * 4));
    const states = new Int32Array(new SharedArrayBuffer(32 * 4));
    const reads = new Uint32Array(new SharedArrayBuffer((workers + 1) * 4));
    const writes = new Uint32Array(new SharedArrayBuffer((workers + 1) * 4));
    function dispose() {
        for (const {fd} of files) nodeFiles.close(fd);
        for (const fd of ownedStreams) nodeFiles.close(fd);
        for (let offset = files.length * stride; offset < entries.length; offset += stride)
            if (Atomics.load(entries, offset + 2)) nodeFiles.close(entries[offset + 3]);
    }
    try {
        for (let i = 0; i < args.length; ++i) {
            const option = args[i];
            if (option === '--windows-stdin-ready') {
                stdinReady = args[++i];
                if (process.platform !== 'win32' || !stdinReady) throw new Error('invalid stdin readiness grant');
                continue;
            }
            if (option === '--nonblocking-stream') {
                const fd = args[++i];
                if (!['0', '1', '2'].includes(fd)) throw new Error('invalid nonblocking stream');
                nonblocking.add(Number(fd));
                continue;
            }
            if (streamByFlag.has(option)) {
                const stream = streamByFlag.get(option);
                if (streams[stream] !== -1) throw new Error(`duplicate ${option} grant`);
                const stat = fstatSync(stream);
                if (process.platform === 'linux' && (stat.isFIFO() || stat.isCharacterDevice())) {
                    // Reopen independently so nonblocking mode doesn't change the caller's descriptor.
                    const flags = stream === 0 ? constants.O_RDONLY : constants.O_WRONLY;
                    const fd = openSync(`/proc/self/fd/${stream}`, flags | constants.O_NONBLOCK | constants.O_NOCTTY);
                    ownedStreams.push(fd);
                    streams[stream] = fd;
                    pollable[stream] = true;
                } else {
                    streams[stream] = stream;
                    pollable[stream] = stat.isFile();
                }
                continue;
            }
            const flag = option.startsWith('--') ? option : '--read-file';
            const rights = rightsByFlag.get(flag);
            const path = option === flag ? args[++i] : option;
            if (!rights || path === undefined) throw new Error(`invalid Wasm I/O grant: ${option}`);
            if (files.length === 32) throw new Error('expected at most 32 Wasm path grants');
            const isDirectory = Boolean(rights & directory);
            if (!posixGrants && !windows)
                throw new Error(`${flag} requires Linux, macOS or Windows`);
            if (windows && isDirectory && !windowsDirectoryAddon)
                throw new Error(`${flag} on Windows requires CRANK_NODE_DIR_ADDON`);
            const wrongKind = () => new Error(`${flag} requires a ${isDirectory ? 'directory' : 'regular file'}: ${path}`);
            let expected;
            if (windows) {
                // Refuse special files before opening where the platform can
                // identify them by name. Only the held descriptor grants access.
                const stat = statSync(path, {bigint: true});
                if (isDirectory ? !stat.isDirectory() : !stat.isFile()) throw wrongKind();
                expected = fileIdentity(stat);
            }
            const flags = windows ? constants.O_RDONLY : constants.O_RDONLY | constants.O_NONBLOCK |
                constants.O_NOCTTY | (isDirectory ? constants.O_DIRECTORY : 0);
            const fd = windowsDirectoryAddon ? nodeFiles.openGrant(Buffer.from(path), isDirectory) : openSync(path, flags);
            if (fd < 0) throw new Error(`${flag} could not open ${path} (status ${fd})`);
            files.push({fd, rights, name: Buffer.from(path).toString('hex')});
            let identity, legacy;
            if (windowsDirectoryAddon) {
                ({legacy, identity} = nativeIdentity(fd));
            } else {
                const stat = fstatSync(fd, {bigint: true});
                if (isDirectory ? !stat.isDirectory() : !stat.isFile()) throw wrongKind();
                identity = legacy = fileIdentity(stat);
            }
            if (!identity || (windows && expected === null))
                throw new Error(`${flag} requires a stable file identity: ${path}`);
            if (windows && legacy !== expected)
                throw new Error(`${flag} file identity changed while opening: ${path}`);
            if (identities.has(identity)) throw new Error(`duplicate ${flag} identity: ${path}`);
            identities.add(identity);
        }
    } catch (error) {
        dispose();
        throw error;
    }
    for (const fd of nonblocking) if (streams[fd] === fd) pollable[fd] = true;
    if (stdinReady && streams[0] === 0) pollable[0] = true;
    return {grants: {files, states, reads, writes, entries, streams, streamLocks, pollable, windowsNowait: [...nonblocking], stdinReady}, dispose};
}

function lock(words, offset, cancellation) {
    while (Atomics.compareExchange(words, offset, 0, 1) !== 0) {
        const stopped = cancellation?.status();
        if (stopped) return stopped;
        Atomics.wait(words, offset, 1, 10);
    }
    return 0;
}

function unlock(words, offset) {
    Atomics.store(words, offset, 0);
    Atomics.notify(words, offset, 1);
}

export function fileImports(memory, grants, lane = 0, laneCancelled) {
    const {files = [], states, reads, writes, entries, streams, streamLocks, pollable, windowsNowait, stdinReady} = grants ?? {};
    const bytes = (pointer, count) => Buffer.from(memory.buffer, pointer >>> 0, count >>> 0);
    const path = (pointer, count) => Buffer.from(bytes(pointer, count));

    function use(handle, needed, failed, operation, cancellation) {
        if (handle <= 0) return failed;
        if (handle <= files.length) {
            const index = handle - 1;
            const {fd, rights} = files[index];
            if ((rights & needed) !== needed) return failed;
            const interrupted = lock(states, index, cancellation);
            if (interrupted) return interrupted;
            try {
                // The lock uses state zero when idle, so the open state is
                // kept separately from it in the reserved registry slots.
                return entries[index * stride + 2] === 1 ? operation(fd, rights) : failed;
            } finally {
                unlock(states, index);
            }
        }
        if (!entries || handle < slotCount) return failed;
        const offset = (handle % slotCount) * stride;
        const interrupted = lock(entries, offset, cancellation);
        if (interrupted) return interrupted;
        try {
            const rights = entries[offset + 2];
            return entries[offset + 1] === handle && rights && (rights & needed) === needed
                ? operation(entries[offset + 3], rights) : failed;
        } finally {
            unlock(entries, offset);
        }
    }

    function openEntry(rights, open) {
        for (let slot = files.length; slot < slotCount; ++slot) {
            const offset = slot * stride;
            if (Atomics.load(entries, offset + 2) || Atomics.compareExchange(entries, offset, 0, 1)) continue;
            try {
                const handle = (entries[offset + 1] || slot) + slotCount;
                if (handle > 0x7fffffff) continue;
                const fd = open();
                if (fd < 0) return fd;
                entries[offset + 1] = handle;
                entries[offset + 3] = fd;
                Atomics.store(entries, offset + 2, rights);
                return handle;
            } finally {
                unlock(entries, offset);
            }
        }
        return invalid;
    }

    function readFile(handle, pointer, count, position, cancellation) {
        return use(handle, read, invalid, (fd, rights) => {
            if (rights & directory) return invalid;
            const stopped = cancellation?.status();
            if (stopped) return stopped;
            const buffer = bytes(pointer, count);
            const result = position === undefined ? nodeFiles.read(fd, buffer) : nodeFiles.readAt(fd, buffer, position);
            // The file adapter's negative codes are not cancellation tokens.
            if (cancellation && result < 0) return invalid;
            if (result >= 0 && buffer.length) Atomics.add(reads, lane, 1);
            return result;
        }, cancellation);
    }

    function transfer(fd, buffer, output, cancellation, windowsNowait = false) {
        let offset = 0;
        let chunk = windowsNowait ? 65536 : buffer.length;
        for (;;) {
            const stopped = cancellation.status();
            if (stopped) return stopped;
            if (offset === buffer.length) return 0;
            try {
                if (!output) return readSync(fd, buffer);
                const count = writeSync(fd, buffer, offset, Math.min(chunk, buffer.length - offset));
                if (count > 0) {
                    offset += count;
                    // A deadline reached during the final write cannot undo its success.
                    if (offset === buffer.length) return 0;
                    continue;
                }
                if (!windowsNowait) return invalid;
            } catch (error) {
                if (error.code === 'EINTR') continue;
                if (error.code !== 'EAGAIN' && error.code !== 'EWOULDBLOCK' &&
                    !(windowsNowait && error.code === 'ENOSPC')) return invalid;
            }
            if (windowsNowait && chunk > 1) {
                chunk = Math.floor(chunk / 2);
                continue;
            }
            const waited = cancellation.wait();
            if (waited) return waited;
        }
    }

    function readReady(fd, buffer, cancellation) {
        if (!buffer.length) return 0;
        const request = mkdtempSync(join(stdinReady, 'read-'));
        try {
            for (;;) {
                const stopped = cancellation.status();
                if (stopped) return stopped;
                const [result] = readdirSync(request);
                if (result !== undefined) {
                    // The launcher only peeks. This call owns the read side,
                    // and consumes no bytes if the deadline has already passed.
                    const available = Number(result);
                    return cancellation.status() || (available <= 0 ? available
                        : transfer(fd, buffer.subarray(0, available), false, cancellation));
                }
                const waited = cancellation.wait();
                if (waited) return waited;
            }
        } catch {
            return invalid;
        } finally {
            mkdirSync(join(request, '.done'));
        }
    }

    function stream(index, buffer, token) {
        const cancellation = operationCancellation(token, laneCancelled);
        const stopped = cancellation.status();
        if (stopped) return stopped;
        const fd = streams?.[index] ?? -1;
        if (fd < 0 || (token && !pollable[index])) return invalid;
        const interrupted = lock(streamLocks, index, cancellation);
        if (interrupted) return interrupted;
        try {
            if (index === 0 && stdinReady) return readReady(fd, buffer, cancellation);
            const nowait = process.platform === 'win32' && windowsNowait?.includes(index);
            return transfer(fd, buffer, index !== 0, cancellation, nowait);
        } finally {
            unlock(streamLocks, index);
        }
    }

    function writeFile(handle, pointer, count, cancellation) {
        return use(handle, write, cancellation ? invalid : denied, (fd, rights) => {
            if (rights & directory) return invalid;
            const buffer = bytes(pointer, count);
            const stopped = cancellation?.status();
            if (stopped) return stopped;
            const poll = cancellation && !nodeFiles.isNativeGrant?.(fd);
            const result = poll ? transfer(fd, buffer, true, cancellation) : nodeFiles.write(fd, buffer);
            if (cancellation && !poll && result < 0) return invalid;
            if (!result && count) Atomics.add(writes, lane, 1);
            return result;
        }, cancellation);
    }

    function cancelOperation(token, operate) {
        const cancellation = operationCancellation(token, laneCancelled);
        const stopped = cancellation.status();
        if (stopped) return stopped;
        // Preserve the result of a completed call. Polling again here can turn
        // a real I/O failure into a timeout after the last transfer attempt.
        return operate(cancellation);
    }

    return {
        path_open(pointer, count, isDirectory) {
            const name = bytes(pointer, count).toString('hex');
            const index = files.findIndex(file => file.name === name && Boolean(file.rights & directory) === Boolean(isDirectory));
            if (index < 0) return denied;
            lock(states, index);
            try {
                const rightsCell = index * stride + 2;
                if (entries[rightsCell]) return denied;
                entries[rightsCell] = 1;
                return index + 1;
            } finally {
                unlock(states, index);
            }
        },
        file_read(handle, pointer, count) {
            return readFile(handle, pointer, count);
        },
        file_read_at(handle, pointer, count, position) {
            return readFile(handle, pointer, count, position);
        },
        file_write(handle, pointer, count) {
            return writeFile(handle, pointer, count);
        },
        file_read_cancel(handle, pointer, count, token) {
            return cancelOperation(token, cancellation => readFile(handle, pointer, count, undefined, cancellation));
        },
        file_read_at_cancel(handle, pointer, count, position, token) {
            return cancelOperation(token, cancellation => readFile(handle, pointer, count, position, cancellation));
        },
        file_write_cancel(handle, pointer, count, token) {
            return cancelOperation(token, cancellation => writeFile(handle, pointer, count, cancellation));
        },
        file_close(handle) {
            return use(handle, 0, invalid, fd => {
                const slot = handle <= files.length ? handle - 1 : handle % slotCount;
                const rightsCell = slot * stride + 2;
                if (handle <= files.length) {
                    entries[rightsCell] = 2;
                    return 0;
                }
                Atomics.store(entries, rightsCell, 0);
                return nodeFiles.close(fd);
            });
        },
        file_sync(handle) {
            return use(handle, write, denied, nodeFiles.sync);
        },
        file_modified_ns(handle, pointer, capacity) {
            if (capacity < 8) return invalid;
            return use(handle, 0, invalid, fd => {
                const result = nodeFiles.modifiedNs(fd);
                if (!result.status) bytes(pointer, 8).writeBigInt64LE(result.nanos);
                return result.status;
            });
        },
        file_size(handle) {
            return use(handle, 0, -1n, nodeFiles.size);
        },
        file_kind(handle) {
            return use(handle, 0, invalid, nodeFiles.kind);
        },
        file_truncate(handle, size) {
            return use(handle, write, denied, (fd, rights) => rights & directory ? invalid : nodeFiles.truncate(fd, size));
        },
        file_group_safe(pointer, count) {
            if (count < 1 || count > slotCount) return 0;
            const handles = bytes(pointer, count * 4);
            const identities = new Set();
            for (let i = 0; i < count; ++i) {
                const identity = use(handles.readInt32LE(i * 4), 0, null, (fd, rights) => {
                    if (rights & directory) return null;
                    if (windowsDirectoryAddon) return nativeIdentity(fd).identity ?? null;
                    try {
                        const stat = fstatSync(fd, {bigint: true});
                        return stat.isFile() ? fileIdentity(stat) : null;
                    } catch { return null; }
                });
                if (identity === null || identities.has(identity)) return 0;
                identities.add(identity);
            }
            return 1;
        },
        dir_open(handle, pointer, count, isDirectory) {
            return use(handle, directory | read, denied, (fd, rights) =>
                openEntry(isDirectory ? rights : read,
                    () => nodeFiles.openBeneath(fd, path(pointer, count), Boolean(isDirectory))));
        },
        dir_create(handle, pointer, count, how) {
            return use(handle, directory | write, denied, fd => {
                if (how < 0 || (how > 2 && (how < 512 || how > 1023))) return -10;
                return openEntry(write, () => nodeFiles.create(fd, path(pointer, count), how));
            });
        },
        dir_mode(handle, pointer, count) {
            return use(handle, directory | read, denied, fd => nodeFiles.mode(fd, path(pointer, count)));
        },
        dir_change(handle, pointer, count, change) {
            return use(handle, directory | write, denied, fd => nodeFiles.change(fd, path(pointer, count), change));
        },
        dir_rename(handle, from, fromLength, to, toLength) {
            return use(handle, directory | write, denied,
                fd => nodeFiles.rename(fd, path(from, fromLength), path(to, toLength)));
        },
        dir_list(handle, pointer, count) {
            return use(handle, directory | read, denied, fd => {
                const listing = nodeFiles.list(fd);
                if (typeof listing === 'number') return listing;
                if (!listing) return invalid;
                bytes(pointer, count).set(listing.subarray(0, count >>> 0));
                return listing.length;
            });
        },
        read(pointer, count) { return stream(0, bytes(pointer, count)); },
        write_bytes(pointer, count) { return stream(1, bytes(pointer, count)); },
        write_error(pointer, count) { return stream(2, bytes(pointer, count)); },
        read_cancel(pointer, count, token) { return stream(0, bytes(pointer, count), token); },
        stream_write_cancel(handle, pointer, count, token) {
            return handle === 1 || handle === 2 ? stream(handle, bytes(pointer, count), token) : invalid;
        },
        write(pointer, count) {
            stream(1, Buffer.from(decodeOutput(bytes(pointer, count))));
        },
        integer(value, unsigned) {
            stream(1, Buffer.from(String(unsigned ? BigInt.asUintN(64, value) : value)));
        },
        number(value, precision) {
            stream(1, Buffer.from(formatFloat(value, precision)));
        },
        monotonic_ns() { return process.hrtime.bigint(); },
        wall_ns() { return BigInt(Date.now()) * 1000000n; },
    };
}
