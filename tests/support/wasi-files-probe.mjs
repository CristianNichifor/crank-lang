// Run a --wasi module under node:wasi and report what it asked of the host, as
// JSON on standard error: descriptors left open, every path_open, and the
// answer it got. Usage: node wasi-files-probe.mjs MODULE FOLDER SWAP [args...].
// SWAP is "NAME=TARGET" or "": just before NAME is opened it becomes a link to
// TARGET; with "NAME=TARGET!" the old file is back right after the open.
import { readFileSync, renameSync, symlinkSync, unlinkSync, writeSync } from 'node:fs';
import { join } from 'node:path';
import { WASI } from 'node:wasi';

const [path, folder, swap, ...args] = process.argv.slice(2);
const [target, linked] = swap ? swap.split('=') : [];
const wasi = new WASI({ version: 'preview1', args: [path, ...args], preopens: { '.': folder }, returnOnExit: true });
const host = wasi.wasiImport;
const open = new Set(), opened = [];
let swapped = false, memory;
const imports = {
  ...host,
  path_open(dir, follow, name, length, how, rights, inheriting, flags, out) {
    const text = Buffer.from(memory.buffer, name, length).toString();
    const now = text === target && !swapped;
    const at = now && join(folder, target);
    if (now) {
      swapped = true;
      renameSync(at, at + '.kept');
      symlinkSync(linked.replace('!', ''), at);
    }
    const cause = host.path_open(dir, follow, name, length, how, rights, inheriting, flags, out);
    if (now && linked.endsWith('!')) {
      unlinkSync(at);
      renameSync(at + '.kept', at);
    }
    if (!cause) open.add(new DataView(memory.buffer).getInt32(out, true));
    opened.push({ name: text, follow, how, rights: String(rights), inheriting: String(inheriting), cause });
    return cause;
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
writeSync(2, JSON.stringify({ left: open.size, opened, swapped }) + '\n');
