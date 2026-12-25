// Node adapter for the core.fs and core.dir host imports (HOST-ABI.md): paths
// are raw bytes, handles are file descriptors, every failure is a negative status
// that names its cause.
import {isAbsolute, win32} from 'node:path';
import {openSync, readSync, writeSync, closeSync, fsyncSync, fchmodSync, fstatSync, lstatSync, statSync, ftruncateSync, readdirSync, existsSync,
  mkdirSync, rmdirSync, unlinkSync, renameSync, constants} from 'node:fs';

// Node has no openat. On Linux /proc/self/fd/N names an open directory itself,
// so one more name under it is the same race-free step. Never reconstruct a
// descriptor-relative path from the directory name on other hosts.
const openat = process.platform === 'linux' && existsSync('/proc/self/fd');
const {O_RDONLY, O_WRONLY, O_CREAT, O_EXCL, O_APPEND, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK} = constants;

const FAILED = -1, UNAVAILABLE = -2, LINK = -3, EXISTS = -6, DIRECTORY = -7, NOT_REGULAR = -9, INVALID_PATH = -10, NOT_EMPTY = -11, NO_SYNC = -13;
const CAUSES = {ENOENT: -4, EACCES: -5, EPERM: -5, EROFS: -5, EEXIST: EXISTS, EISDIR: DIRECTORY, ENOTDIR: -8,
  ENXIO: NOT_REGULAR, ENAMETOOLONG: INVALID_PATH, ELOOP: LINK, ENOTEMPTY: NOT_EMPTY};
const failure = error => CAUSES[error.code] ?? FAILED;

// Only retry interrupted operations on a held descriptor. Never retry a
// close, which may have already released the descriptor for reuse.
function retryInterrupted(operation, ...args) {
  for (;;) {
    try { return operation(...args); } catch (error) {
      if (error?.code !== 'EINTR') throw error;
    }
  }
}

function discard(handle) {
  try { closeSync(handle); } catch { /* preserve the original status */ }
}

// The last name of a path in the open folder that holds it.
const inside = (folder, name) => folder === -1 ? name : Buffer.concat([Buffer.from(`/proc/self/fd/${folder}/`), name]);

function openName(folder, name, flags, mode = 0o666) {
  const path = inside(folder, name);
  try { return openSync(path, flags | O_NOFOLLOW, mode); } catch (error) {
    const cause = failure(error);
    try { if (cause !== EXISTS && lstatSync(path).isSymbolicLink()) return LINK; } catch { /* the first error is the cause */ }
    return cause;
  }
}

// Open each directory on the way, then act(folder, name) on the last name in
// the open folder that holds it. Handle -1 is the working directory.
function beneath(handle, path, act) {
  if (!openat) return UNAVAILABLE;
  let current = handle;
  if (handle < 0) try { current = openSync('.', O_RDONLY | O_DIRECTORY); } catch (error) { return failure(error); }
  const bytes = Buffer.from(path);
  for (let start = 0; ;) {
    const slash = bytes.indexOf(47, start), last = slash < 0;
    const name = bytes.subarray(start, last ? bytes.length : slash), text = name.toString('latin1');
    let next;
    try {
      next = text === '' || text === '.' || text === '..' || name.includes(0) ? INVALID_PATH
        : last ? act(current, name) : openName(current, name, O_RDONLY | O_DIRECTORY);
    } finally {
      if (current !== handle) discard(current);
    }
    if (last || next < 0) return next;
    current = next; start = slash + 1;
  }
}

// On Darwin a single file name under Host.files needs no directory walk.
// Only the ABI working-directory grant (-1) permits using a relative name.
// Open with O_NOFOLLOW, or unlink the entry itself, in a single system call.
function fileBeneath(handle, path, act) {
  if (process.platform !== 'darwin') return beneath(handle, path, act);
  if (handle !== -1 || !O_NOFOLLOW || !O_NONBLOCK) return UNAVAILABLE;
  const name = Buffer.from(path);
  if (name.includes(47)) return UNAVAILABLE;
  if (!name.length || name.includes(0) || name.equals(Buffer.from('.')) || name.equals(Buffer.from('..')))
    return INVALID_PATH;
  return act(-1, name);
}

// check answers 0 or the status that refuses what opened.
function checked(opened, check) {
  if (opened < 0) return opened;
  let status;
  try { status = check(retryInterrupted(fstatSync, opened)); } catch { status = FAILED; }
  if (status) discard(opened);
  return status || opened;
}
const regular = found => found.isFile() ? 0 : found.isDirectory() ? DIRECTORY : NOT_REGULAR;

// A successful signed timestamp may itself be negative; the status is separate.
export function fileModifiedNs(handle, stat = fstatSync, platform = process.platform) {
  if (!Number.isInteger(handle) || handle < 0 || handle > 0x7fffffff) return {status: FAILED};
  try {
    const info = retryInterrupted(stat, handle, {bigint: true});
    const nanos = info.mtimeNs;
    if (!info.isFile() || typeof nanos !== 'bigint' || nanos < -(1n << 63n) || nanos >= 1n << 63n)
      return {status: UNAVAILABLE};
    // Windows Node can widen negative seconds as an unsigned 32-bit value.
    // The upper half of that range also describes real dates in 2038–2106.
    if (platform === 'win32' && nanos >= (1n << 31n) * 1000000000n && nanos < (1n << 32n) * 1000000000n)
      return {status: UNAVAILABLE};
    return {status: 0, nanos};
  } catch (error) {
    if (!error?.code) return {status: FAILED};
    if (['ENOSYS', 'ENOTSUP', 'EOPNOTSUPP', 'EOVERFLOW'].includes(error.code)) return {status: UNAVAILABLE};
    return {status: failure(error) === -5 ? -5 : FAILED};
  }
}

// Private helper for the lock probe. Keep the same component walk as core.dir,
// without exposing a read/write open to the guest or truncating on open.
export function openUpdateCandidate(directory, rights, path, lock, append) {
  if (rights !== 3) return -5;
  if (!Number.isInteger(directory) || directory < 0 || directory > 0x7fffffff) return FAILED;
  if (typeof lock !== 'function') return UNAVAILABLE;
  if (!(path instanceof Uint8Array)) return INVALID_PATH;
  const access = append ? O_WRONLY | O_APPEND : constants.O_RDWR;
  return beneath(directory, path, (folder, name) =>
    openName(folder, name, access | O_NONBLOCK | constants.O_NOCTTY));
}

export const nodeFiles = {
  // What a path of the host names, links followed.
  openPath(path, directory) {
    if (path.includes(0)) return INVALID_PATH;
    let name = Buffer.from(path);
    if (process.platform === 'win32') {
      // Preserve an initial U+FEFF and reject malformed paths before opening.
      try { name = new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(name); }
      catch { return INVALID_PATH; }
    }
    let opened;
    try { opened = openSync(name, directory ? O_RDONLY | O_DIRECTORY : O_RDONLY); } catch (error) {
      // Windows can refuse directories before fstat. Preserve the open error
      // unless the metadata positively identifies a directory.
      if (process.platform === 'win32' && !directory && (error.code === 'EACCES' || error.code === 'EPERM')) {
        try { if (statSync(name).isDirectory()) return DIRECTORY; } catch { /* use the open error */ }
      }
      if (process.platform === 'win32' && error.code === 'ENOENT') {
        try { if (statSync(win32.dirname(name)).isFile()) return CAUSES.ENOTDIR; } catch { /* use the open error */ }
      }
      return failure(error);
    }
    // open(2) takes a directory for reading.
    return checked(opened, found => !directory && found.isDirectory() ? DIRECTORY : 0);
  },
  read(handle, data) { try { return retryInterrupted(readSync, handle, data); } catch { return -1; } },
  readAt(handle, data, at) {
    if (at < 0n || at >= 1n << 63n) return FAILED;
    try { return retryInterrupted(readSync, handle, data, 0, data.length, at); } catch { return FAILED; }
  },
  write(handle, data) {
    try {
      for (let offset = 0; offset < data.length;) {
        const length = Math.min(data.length - offset, 1 << 30);
        const count = retryInterrupted(writeSync, handle, data, offset, length);
        if (count <= 0) return FAILED;
        offset += count;
      }
      return 0;
    } catch { return FAILED; }
  },
  sync(handle) {
    try { retryInterrupted(fsyncSync, handle); return 0; } catch {
      // Windows flushes no directory: it is open for reading only.
      try { if (process.platform === 'win32' && fstatSync(handle).isDirectory()) return NO_SYNC; } catch { /* failed */ }
      return FAILED;
    }
  },
  modifiedNs: fileModifiedNs,
  size(handle) { try { return retryInterrupted(fstatSync, handle, {bigint: true}).size; } catch { return -1n; } },
  kind(handle) {
    if (!Number.isInteger(handle) || handle < 0) return FAILED;
    try {
      const found = retryInterrupted(fstatSync, handle);
      if (found.isFile()) return 0;
      if (found.isDirectory() || found.isCharacterDevice() || found.isBlockDevice() ||
          found.isFIFO() || found.isSocket() || found.isSymbolicLink()) return 1;
      return UNAVAILABLE;
    } catch (error) {
      if (failure(error) === -5) return -5;
      if (error.code === 'ENOSYS' || error.code === 'ENOTSUP' || error.code === 'EOPNOTSUPP') return UNAVAILABLE;
      return FAILED;
    }
  },
  truncate(handle, size) {
    // ftruncateSync takes a Number. Never resize to a rounded length.
    if (size < 0n || size > BigInt(Number.MAX_SAFE_INTEGER)) return FAILED;
    try { retryInterrupted(ftruncateSync, handle, Number(size)); return 0; } catch { return FAILED; }
  },
  close(handle) { try { closeSync(handle); return 0; } catch { return -1; } },
  // An empty path opens the directory itself, afresh.
  openBeneath(handle, path, directory) {
    if (openat && !path.length && directory) {
      try { return openSync(handle < 0 ? '.' : `/proc/self/fd/${handle}/.`, O_RDONLY | O_DIRECTORY); } catch (error) { return failure(error); }
    }
    // Only a regular file opens; O_NONBLOCK keeps a FIFO from blocking before the check.
    if (directory) return beneath(handle, path, (folder, name) => openName(folder, name, O_RDONLY | O_DIRECTORY));
    return fileBeneath(handle, path, (folder, name) => checked(openName(folder, name, O_RDONLY | O_NONBLOCK), regular));
  },
  // how: 0 empties what is there, once it is open and known to be a regular file, 1 refuses it, 2 writes at its end,
  // and 512 plus permission bits refuses too and gives the new file exactly those.
  create(handle, path, how) {
    return fileBeneath(handle, path, (folder, name) => {
      const opened = openName(folder, name, O_WRONLY | O_CREAT | (how === 2 ? O_NONBLOCK | O_APPEND : how ? O_EXCL : O_NONBLOCK), how < 512 ? 0o666 : 0o600);
      if (opened >= 0 && how >= 512) {
        try { retryInterrupted(fchmodSync, opened, how - 512); } catch (error) {
          try { unlinkSync(inside(folder, name)); } catch { /* preserve the chmod error */ }
          discard(opened);
          return failure(error);
        }
      }
      return how && how !== 2 ? opened : checked(opened, found => {
        const refused = regular(found);
        if (!refused && how === 0 && found.size) retryInterrupted(ftruncateSync, opened, 0);
        return refused;
      });
    });
  },
  // The permission bits of the regular file at path, or why there is none.
  mode(handle, path) {
    return beneath(handle, path, (folder, name) => {
      try {
        const found = lstatSync(inside(folder, name));
        return found.isSymbolicLink() ? LINK : regular(found) || found.mode & 0o777;
      } catch (error) { return failure(error); }
    });
  },
  // 0 makes a directory, 1 deletes a file, 2 an empty directory.
  change(handle, path, change) {
    const resolve = change === 1 ? fileBeneath : beneath;
    return resolve(handle, path, (folder, name) => {
      try { [mkdirSync, unlinkSync, rmdirSync][change](inside(folder, name)); return 0; } catch (error) { return failure(error); }
    });
  },
  rename(handle, from, to) {
    return beneath(handle, from, (source, old) => beneath(handle, to, (target, name) => {
      try { renameSync(inside(source, old), inside(target, name)); return 0; } catch (error) { return failure(error); }
    }));
  },
  // One kind byte, the name and a NUL per entry, in host order.
  // Return null on failure or UNAVAILABLE when directory support is absent.
  list(handle) {
    if (!openat) return UNAVAILABLE;
    try {
      const entries = readdirSync(`/proc/self/fd/${handle}/`, {withFileTypes: true, encoding: 'buffer'});
      return Buffer.concat(entries.flatMap(entry => [Buffer.from(
        entry.isSymbolicLink() ? 'l' : entry.isDirectory() ? 'd' : entry.isFile() ? 'f' : 'o'), entry.name, Buffer.from([0])]));
    } catch { return null; }
  },
};

// Explicit host opt-in only. Load the exact trusted binary, without searching
// the guest's working directory or invoking a compiler at runtime.
const addon = process.env.CRANK_NODE_DIR_ADDON;
export const windowsDirectoryAddon = process.platform === 'win32' && Boolean(addon);
if ((process.platform === 'darwin' || windowsDirectoryAddon) && addon) {
  if (!isAbsolute(addon) || !addon.endsWith('.node'))
    throw new Error('CRANK_NODE_DIR_ADDON requires an absolute .node path');
  const module = {exports: {}};
  process.dlopen(module, addon);
  const native = module.exports;
  // Keep the addon's Windows CRT descriptors distinct from Node fs's.
  // Both workers load the same DLL and use its process-wide descriptor table.
  const nativeDescriptorBase = 0x40000000;
  const isNative = handle => windowsDirectoryAddon && handle >= nativeDescriptorBase;
  const tag = result => windowsDirectoryAddon && result >= 0 ? result + nativeDescriptorBase : result;
  const untag = handle => isNative(handle) ? handle - nativeDescriptorBase : handle;
  const directoryCall = handle => !windowsDirectoryAddon || handle === -1 || isNative(handle);
  if (windowsDirectoryAddon) {
    nodeFiles.modifiedNs = handle => {
      if (!isNative(handle)) return fileModifiedNs(handle);
      if (!native.modifiedNs) return {status: UNAVAILABLE};
      const value = native.modifiedNs(untag(handle));
      return typeof value === 'bigint' ? {status: 0, nanos: value} : {status: value};
    };
    nodeFiles.openGrant = (path, directory) => tag(native.openPath(path, Number(directory)));
    // A held directory must stay in the same descriptor table as its children.
    const openPath = nodeFiles.openPath;
    nodeFiles.openPath = (path, directory) => directory
      ? nodeFiles.openGrant(Buffer.from(path), true) : openPath(path, false);
    nodeFiles.grantIdentity = handle => isNative(handle) ? native.identity(untag(handle)) : null;
    nodeFiles.isNativeGrant = isNative;
    for (const name of ['read', 'readAt', 'write', 'close', 'sync', 'size', 'kind', 'truncate']) {
      const original = nodeFiles[name];
      nodeFiles[name] = (handle, ...args) => isNative(handle)
        ? native[name](untag(handle), ...args) : original(handle, ...args);
    }
  }
  Object.assign(nodeFiles, {
    openBeneath(handle, path, directory) {
      return directoryCall(handle) ? tag(native.open(untag(handle), Buffer.from(path), directory ? 1 : 0)) : UNAVAILABLE;
    },
    create(handle, path, how) {
      return directoryCall(handle) ? tag(native.create(untag(handle), Buffer.from(path), how)) : UNAVAILABLE;
    },
    mode(handle, path) {
      return directoryCall(handle) ? native.mode(untag(handle), Buffer.from(path)) : UNAVAILABLE;
    },
    change(handle, path, change) {
      return directoryCall(handle) ? native.change(untag(handle), Buffer.from(path), change) : UNAVAILABLE;
    },
    rename(handle, from, to) {
      return directoryCall(handle) ? native.rename(untag(handle), Buffer.from(from), Buffer.from(to)) : UNAVAILABLE;
    },
    list(handle) {
      if (!directoryCall(handle)) return UNAVAILABLE;
      // The native listing returns the full length even if the buffer is
      // short. Retry once, never exposing a partial entry or unfilled bytes.
      let data = Buffer.alloc(4096);
      let length = native.list(untag(handle), data);
      if (length > data.length) {
        data = Buffer.alloc(length);
        length = native.list(untag(handle), data);
      }
      if (length < 0) return length;
      return length > data.length ? null : data.subarray(0, length);
    },
  });
}
