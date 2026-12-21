import {hrtime} from 'node:process';

const sleeper = new Int32Array(new SharedArrayBuffer(Int32Array.BYTES_PER_ELEMENT));
const pollNanos = 10_000_000n;

// task.Cancel is a snapshot. Only a token using the host monotonic clock can
// change status while the caller sleeps. A synthetic clock stays at zero.
export function operationCancellation(cancel = 0n, laneCancelled) {
    const deadline = cancel >= 4n && (cancel & 1n) !== 0n ? (cancel >> 1n) - 2n : undefined;

    function status() {
        if (cancel === 2n || cancel === 4n || (deadline !== undefined && hrtime.bigint() >= deadline)) return -2;
        if (cancel < 0n || cancel === 1n || cancel === 3n || laneCancelled?.()) return -3;
        return 0;
    }

    function wait() {
        const before = status();
        if (before) return before;
        const remaining = deadline === undefined ? pollNanos : deadline - hrtime.bigint();
        if (remaining <= 0n) return -2;
        const delay = remaining < pollNanos ? remaining : pollNanos;
        Atomics.wait(sleeper, 0, 0, Number(delay) / 1e6);
        return status();
    }

    return {status, wait};
}
