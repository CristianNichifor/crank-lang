// Node adapter for the core.fs host imports (HOST-ABI.md): paths are raw
// bytes, handles are file descriptors, every failure is a negative status.
import {openSync, readSync, writeSync, closeSync} from 'node:fs';

export const nodeFiles = {
  open(path, write) {
    if (path.includes(0)) return -1;
    try { return openSync(Buffer.from(path), write ? 'w' : 'r'); } catch { return -1; }
  },
  read(handle, data) { try { return readSync(handle, data); } catch { return -1; } },
  write(handle, data) {
    try { let n = 0; while (n < data.length) n += writeSync(handle, data, n); return 0; } catch { return -1; }
  },
  close(handle) { try { closeSync(handle); return 0; } catch { return -1; } },
};
