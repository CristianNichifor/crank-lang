// Node adapter for the core.fs and core.dir host imports (HOST-ABI.md): paths
// are raw bytes, handles are file descriptors, every failure is a negative status.
import {openSync, readSync, writeSync, closeSync, fstatSync, lstatSync, readdirSync, existsSync, constants} from 'node:fs';

// Node has no openat. On Linux /proc/self/fd/N names an open directory itself,
// so one more name under it is the same race-free step; elsewhere core.dir is
// unavailable rather than checked by path and raced.
const openat = process.platform === 'linux' && existsSync('/proc/self/fd');
const {O_RDONLY, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK} = constants;

function openName(handle, name, directory) {
  const text = name.toString('latin1');
  if (text === '' || text === '.' || text === '..' || name.includes(0)) return -1;
  const path = Buffer.concat([Buffer.from(`/proc/self/fd/${handle}/`), name]);
  try {
    // Only a regular file opens; O_NONBLOCK keeps a FIFO from blocking before the check.
    const opened = openSync(path, O_RDONLY | O_NOFOLLOW | (directory ? O_DIRECTORY : O_NONBLOCK));
    if (directory || fstatSync(opened).isFile()) return opened;
    closeSync(opened);
    return -1;
  } catch {
    try { return lstatSync(path).isSymbolicLink() ? -3 : -1; } catch { return -1; }
  }
}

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
  // Handle -1 with an empty path is the working directory.
  openBeneath(handle, path, directory) {
    if (!openat) return -2;
    if (handle < 0) {
      if (path.length) return -1;
      try { return openSync('.', O_RDONLY | O_DIRECTORY); } catch { return -1; }
    }
    const bytes = Buffer.from(path);
    for (let current = handle, start = 0; ;) {
      const slash = bytes.indexOf(47, start), last = slash < 0;
      const next = openName(current, bytes.subarray(start, last ? bytes.length : slash), directory || !last);
      if (current !== handle) closeSync(current);
      if (last || next < 0) return next;
      current = next; start = slash + 1;
    }
  },
  // One kind byte, the name and a NUL per entry, in host order; null on failure.
  list(handle) {
    if (!openat) return null;
    try {
      const entries = readdirSync(`/proc/self/fd/${handle}/`, {withFileTypes: true, encoding: 'buffer'});
      return Buffer.concat(entries.flatMap(entry => [Buffer.from(
        entry.isSymbolicLink() ? 'l' : entry.isDirectory() ? 'd' : entry.isFile() ? 'f' : 'o'), entry.name, Buffer.from([0])]));
    } catch { return null; }
  },
};
