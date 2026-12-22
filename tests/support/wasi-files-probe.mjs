// Run a --wasi module under node:wasi and report what it asked of the host, as
// JSON on standard error: descriptors left open, every path_open, the answer it
// got, and the count of fd_readdir calls. Usage: node wasi-files-probe.mjs MODULE FOLDER SWAP [args...].
// SWAP is "NAME=TARGET" or "": just before NAME is opened it becomes a link to
// TARGET; with "NAME=TARGET!N" the old file is back right after the open, and
// that for the first N opens of NAME. With a number N the first N calls of fd_readdir fail as Wasmtime does when an entry
// goes away while it lists. "posix-delete" injects alternate POSIX errors
// for directory operations, leaving any subsequent metadata lookup real.
import { existsSync, readFileSync, renameSync, symlinkSync, unlinkSync, writeSync } from 'node:fs';
import { join } from 'node:path';
import { WASI } from 'node:wasi';

const [path, folder, swap, ...args] = process.argv.slice(2);
const [target, linked, back] = swap.includes('=') ? swap.split(/[=!]/) : [];
const wasi = new WASI({ version: 'preview1', args: [path, ...args], preopens: { '.': folder }, returnOnExit: true });
const host = wasi.wasiImport;
const open = new Set(), opened = [];
let swapped = 0, listings = 0, memory;
const lookups = [];
const imports = {
  ...host,
  path_unlink_file(...args) {
    return swap === 'posix-delete' ? 63 : host.path_unlink_file(...args); // EPERM
  },
  path_remove_directory(...args) {
    return swap === 'posix-delete' ? 20 : host.path_remove_directory(...args); // EEXIST
  },
  path_rename(...args) {
    return swap === 'posix-delete' ? 20 : host.path_rename(...args); // EEXIST
  },
  path_filestat_get(dir, follow, name, length, out) {
    if (swap === 'posix-delete')
      lookups.push([Buffer.from(memory.buffer, name, length).toString(), follow]);
    return host.path_filestat_get(dir, follow, name, length, out);
  },
  path_open(dir, follow, name, length, how, rights, inheriting, flags, out) {
    const text = Buffer.from(memory.buffer, name, length).toString();
    const now = text === target && swapped < (back ?? 1);
    const at = now && join(folder, target);
    if (now) {
      swapped += 1;
      if (existsSync(at)) renameSync(at, at + '.kept');
      symlinkSync(linked, at);
    }
    const cause = host.path_open(dir, follow, name, length, how, rights, inheriting, flags, out);
    if (now && back) {
      unlinkSync(at);
      if (existsSync(at + '.kept')) renameSync(at + '.kept', at);
    }
    if (!cause) open.add(new DataView(memory.buffer).getInt32(out, true));
    opened.push({ name: text, follow, how, rights: String(rights), inheriting: String(inheriting), cause });
    return cause;
  },
  fd_readdir(...args) {
    listings += 1;
    if (swap.startsWith('errno:')) return Number(swap.slice(6));
    return target === undefined && listings <= Number(swap) ? 44 : host.fd_readdir(...args);
  },
  fd_close(file) {
    const cause = host.fd_close(file);
    if (!cause) open.delete(file);
    return cause;
  },
};
const instance = new WebAssembly.Instance(new WebAssembly.Module(readFileSync(path)), { wasi_snapshot_preview1: imports });
memory = instance.exports.memory;
process.exitCode = wasi.start(instance);
writeSync(2, JSON.stringify({ left: open.size, opened, swapped, listings, lookups }) + '\n');
