// Node adapter for the core.fs and core.dir host imports (HOST-ABI.md): paths
// are raw bytes, handles are file descriptors, every failure is a negative status
// that names its cause.
import {openSync, readSync, writeSync, closeSync, fstatSync, lstatSync, readdirSync, existsSync, constants} from 'node:fs';

// Node has no openat. On Linux /proc/self/fd/N names an open directory itself,
// so one more name under it is the same race-free step; elsewhere core.dir is
// unavailable rather than checked by path and raced.
const openat = process.platform === 'linux' && existsSync('/proc/self/fd');
const {O_RDONLY, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK} = constants;

const FAILED = -1, LINK = -3, DIRECTORY = -7, NOT_REGULAR = -9, INVALID_PATH = -10;
const CAUSES = {ENOENT: -4, EACCES: -5, EPERM: -5, EROFS: -5, EEXIST: -6, EISDIR: DIRECTORY, ENOTDIR: -8,
  ENXIO: NOT_REGULAR, ENAMETOOLONG: INVALID_PATH, ELOOP: LINK};
const failure = error => CAUSES[error.code] ?? FAILED;

function openPath(path, flags) {
  if (path.includes(0)) return INVALID_PATH;
  try {
    const opened = openSync(Buffer.from(path), flags);
    // open(2) takes a directory for reading.
    if (flags !== 'r' || !fstatSync(opened).isDirectory()) return opened;
    closeSync(opened);
    return DIRECTORY;
  } catch (error) { return failure(error); }
}

function openName(handle, name, directory) {
  const text = name.toString('latin1');
  if (text === '' || text === '.' || text === '..' || name.includes(0)) return INVALID_PATH;
  const path = Buffer.concat([Buffer.from(`/proc/self/fd/${handle}/`), name]);
  try {
    // Only a regular file opens; O_NONBLOCK keeps a FIFO from blocking before the check.
    const opened = openSync(path, O_RDONLY | O_NOFOLLOW | (directory ? O_DIRECTORY : O_NONBLOCK));
    const found = fstatSync(opened);
    if (directory || found.isFile()) return opened;
    closeSync(opened);
    return found.isDirectory() ? DIRECTORY : NOT_REGULAR;
  } catch (error) {
    try { if (lstatSync(path).isSymbolicLink()) return LINK; } catch { /* the first error is the cause */ }
    return failure(error);
  }
}

export const nodeFiles = {
  open: (path, write) => openPath(path, write ? 'w' : 'r'),
  createNew: path => openPath(path, 'wx'),
  read(handle, data) { try { return readSync(handle, data); } catch { return -1; } },
  write(handle, data) {
    try { let n = 0; while (n < data.length) n += writeSync(handle, data, n); return 0; } catch { return -1; }
  },
  close(handle) { try { closeSync(handle); return 0; } catch { return -1; } },
  // Handle -1 with an empty path is the working directory.
  openBeneath(handle, path, directory) {
    if (!openat) return -2;
    if (handle < 0) {
      if (path.length) return INVALID_PATH;
      try { return openSync('.', O_RDONLY | O_DIRECTORY); } catch (error) { return failure(error); }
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
