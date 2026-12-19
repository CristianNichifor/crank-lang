// Private Node provider experiment. No production host imports this module.
// A provider must lock this open description until its final close, including
// across duplicate handles. The callback is synchronous and nonblocking.
import {closeSync, fstatSync, ftruncateSync} from 'node:fs';
import {openUpdateCandidate} from './wasm-node-files.mjs';

function retryInterrupted(operation, handle) {
  for (;;) {
    try {
      return operation(handle);
    } catch (error) {
      if (error?.code !== 'EINTR') throw error;
    }
  }
}

function failure(error) {
  if (['EACCES', 'EPERM', 'EROFS'].includes(error?.code)) return -5;
  if (['ENOSYS', 'ENOTSUP', 'EOPNOTSUPP'].includes(error?.code)) return -2;
  return -1;
}

export function tryFileLock(handle, lock) {
  if (!Number.isInteger(handle) || handle < 0 || handle > 0x7fffffff) return -1;
  if (typeof lock !== 'function') return -2;
  let attempting = false;
  try {
    if (!retryInterrupted(fstatSync, handle).isFile()) return -1;
    attempting = true;
    const status = retryInterrupted(lock, handle);
    return [0, 1, -1, -2, -5].includes(status) ? status : -1;
  } catch (error) {
    if (attempting && ['EAGAIN', 'EWOULDBLOCK'].includes(error?.code)) return 1;
    return failure(error);
  }
}

// Only success transfers the descriptor. The trusted callback borrows it and
// must leave it open and at the same position, whatever the lock outcome.
function acquire(directory, rights, path, lock, mode) {
  const handle = openUpdateCandidate(directory, rights, path, lock, mode === 'append');
  if (handle < 0) return {status: handle};
  let transfer = false;
  try {
    // Node cannot move a candidate above vacant standard streams with dupfd.
    if (handle <= 2) return {status: -2};
    const status = tryFileLock(handle, lock);
    if (status !== 0) return {status};
    if (mode === 'empty') retryInterrupted(fd => ftruncateSync(fd, 0), handle);
    transfer = true;
    return {status: 0, handle};
  } catch (error) {
    return {status: failure(error)};
  } finally {
    if (!transfer) {
      // Preserve the refusal. Retrying close could affect a reused descriptor.
      try { closeSync(handle); } catch { /* one attempt only */ }
    }
  }
}

export function openLockedUpdate(directory, rights, path, lock) {
  return acquire(directory, rights, path, lock, 'update');
}

export function openLockedEmpty(directory, rights, path, lock) {
  return acquire(directory, rights, path, lock, 'empty');
}

export function openLockedAppend(directory, rights, path, lock) {
  return acquire(directory, rights, path, lock, 'append');
}
