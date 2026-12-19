// Private Node provider experiment. No production host imports this module.
// A provider must lock this open description until its final close, including
// across duplicate handles. The callback is synchronous and nonblocking.
import {fstatSync} from 'node:fs';

export function tryFileLock(handle, lock) {
  if (!Number.isInteger(handle) || handle < 0 || handle > 0x7fffffff) return -1;
  if (typeof lock !== 'function') return -2;
  let attempting = false;
  try {
    if (!fstatSync(handle).isFile()) return -1;
    attempting = true;
    const status = lock(handle);
    return [0, 1, -1, -2, -5].includes(status) ? status : -1;
  } catch (error) {
    if (attempting && ['EAGAIN', 'EWOULDBLOCK'].includes(error?.code)) return 1;
    if (['EACCES', 'EPERM', 'EROFS'].includes(error?.code)) return -5;
    if (['ENOSYS', 'ENOTSUP', 'EOPNOTSUPP'].includes(error?.code)) return -2;
    return -1;
  }
}
