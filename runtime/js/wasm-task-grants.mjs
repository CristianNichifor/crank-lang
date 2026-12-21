// The supervisor keeps every TCP descriptor. Each private control socket
// bridges exactly one slot. Claims are shared across all guest instances.
import {closeSync, fstatSync, readSync, writeSync} from 'node:fs';

const available = 0, claimed = 1, busy = 2, retired = 3;

export function openSlots(text, count) {
    if (text === 'stdio') {
        if (!Number.isInteger(count) || count < 2 || count > 8)
            throw new Error('invalid worker slot count');
        const states = new Int32Array(new SharedArrayBuffer(4 * count));
        const lock = new Int32Array(new SharedArrayBuffer(4));
        return {network: {slots: Array(count), states, lock}, dispose() {}};
    }
    const slots = text.split(',').map(Number);
    if (slots.length < 2 || slots.length > 8 || slots.length !== new Set(slots).size ||
        !slots.every(fd => Number.isInteger(fd) && fd >= 3 && fd <= 0x7fffffff && fstatSync(fd).isSocket()))
        throw new Error('invalid worker slot table');
    const states = new Int32Array(new SharedArrayBuffer(4 * slots.length));
    return {network: {slots, states}, dispose() {
        for (const fd of slots) closeSync(fd);
    }};
}

const pause = new Int32Array(new SharedArrayBuffer(4));
function exchange(fd, bytes, operation) {
    for (let offset = 0; offset < bytes.length;) {
        let n;
        try {
            n = operation(fd, bytes, offset, bytes.length - offset);
        } catch (error) {
            if (error.code === 'EINTR') continue;
            if (error.code !== 'EAGAIN' && error.code !== 'EWOULDBLOCK') throw error;
            Atomics.wait(pause, 0, 0, 1);
            continue;
        }
        if (!n) throw new Error('lost TCP grant bridge');
        offset += n;
    }
}

export function slotImports(memory, {slots, states, lock}) {
    // Private to this guest instance. A ticket runs one thunk at a time.
    // 0 is outside a turn, 1 parked, 2 complete.
    let turn = 0;
    function step(index, op, size, timeout = 0, pointer = 0) {
        if (index < 0 || index >= slots.length ||
            Atomics.compareExchange(states, index, claimed, busy) !== claimed) return -1;
        // Windows multiplexes individual probes on private stdio handles.
        // Never hold the exchange lock across a readiness wait.
        if (lock) {
            while (Atomics.compareExchange(lock, 0, 0, 1) !== 0) Atomics.wait(lock, 0, 1, 5);
        }
        const reader = lock ? 0 : slots[index];
        const writer = lock ? 1 : slots[index];
        let final = retired;
        try {
            const header = Buffer.alloc(12);
            header.writeInt32LE(op);
            header.writeInt32LE(size, 4);
            header.writeInt32LE(timeout, 8);
            let data;
            if (op <= 2) {
                if (pointer < 0 || size < 0 || size > 65536 || pointer + size > memory.buffer.byteLength)
                    throw new WebAssembly.RuntimeError('invalid slot transfer');
                data = Buffer.from(memory.buffer, pointer, size);
            }
            if (lock) {
                const slot = Buffer.alloc(4);
                slot.writeInt32LE(index);
                exchange(writer, slot, writeSync);
            }
            exchange(writer, header, writeSync);
            if (op === 2) exchange(writer, data, writeSync);
            exchange(reader, header.subarray(0, 4), readSync);
            const result = header.readInt32LE();
            if (op <= 2 && result > size) throw new Error('invalid TCP grant reply');
            if (op === 1 && result > 0) exchange(reader, data.subarray(0, result), readSync);
            if (op !== 4) final = claimed;
            return result;
        } finally {
            Atomics.store(states, index, final);
            if (lock) {
                Atomics.store(lock, 0, 0);
                Atomics.notify(lock, 0, 1);
            }
        }
    }

    return {
        net_grant_turn(command) {
            if (command === 1 && !turn) return turn = 2;
            if (command === 0 && turn) {
                const state = turn;
                turn = 0;
                return state;
            }
            if (command === 2 && !turn) {
                // All tickets joined. Bound idle polling without holding any bridge.
                Atomics.wait(pause, 0, 0, 1);
                return 0;
            }
            throw new Error('invalid TCP grant turn');
        },
        net_grant_claim(index) {
            return index >= 0 && index < slots.length &&
                Atomics.compareExchange(states, index, available, claimed) === available ? index : -1;
        },
        net_grant_read: (index, ptr, size) => step(index, 1, size, 0, ptr),
        net_grant_write: (index, ptr, size) => step(index, 2, size, 0, ptr),
        net_grant_wait(mask, timeout) {
            if (mask < 0 || mask > 65535 || timeout < 0) return -1;
            const requested = (mask | (mask >>> 8)) & 255;
            for (let i = 0; i < 8; ++i) {
                if ((requested & (1 << i)) && (i >= slots.length || Atomics.load(states, i) !== claimed))
                    return -1;
            }
            if (!requested) return 0;
            if (turn) {
                turn = 1;
                return -2; // grant_wait_step returns to the scheduler
            }
            const index = 31 - Math.clz32(requested);
            if (!lock) return step(index, 3, mask, timeout);
            const end = performance.now() + timeout;
            for (;;) {
                const result = step(index, 3, mask);
                const left = end - performance.now();
                if (result || left <= 0) return result;
                Atomics.wait(states, index, claimed, Math.min(2, left));
            }
        },
        net_grant_close: index => step(index, 4, 0),
    };
}
