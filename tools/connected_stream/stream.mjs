// The only guest streams are the host's pipes. Diagnostics stay on stderr.
import {closeSync, readFileSync, readSync, writeSync} from 'node:fs';
import {join} from 'node:path';

function write(fd, bytes) {
  for (let at = 0; at < bytes.length;) {
    const n = writeSync(fd, bytes, at, bytes.length - at);
    if (!n) throw new Error('short stream write');
    at += n;
  }
  return 0;
}

function networkPipes(mode, reader, writer) {
  const valid = fd => Number.isSafeInteger(fd) && fd >= 3 && fd <= 0x7fffffff;
  const privateStdio = process.platform === 'win32' && reader === 0 && writer === 1;
  if (![0, 1, 2].includes(mode) ||
      (!privateStdio && (!valid(reader) || !valid(writer) || reader === writer))) {
    throw new Error('invalid network pipe grant');
  }
  // The runtime consumes the grant and checks handle identity and byte ranges.
  return {
    take: () => mode,
    read(bytes) {
      try { return readSync(reader, bytes); }
      catch (error) { return error.code === 'EPIPE' ? 0 : -1; }
    },
    write(bytes) {
      try { return writeSync(writer, bytes); }
      catch { return -1; }
    },
    close(handle) {
      if (handle !== 1) return -1;
      let status = 0;
      for (const fd of [writer, reader]) {
        try { closeSync(fd); }
        catch { status = -1; }
      }
      return status;
    },
  };
}

const [runtime, directory, ...options] = process.argv.slice(2);
let network;
if (options[0] === '--network') {
  options.shift();
  network = networkPipes(...options.splice(0, 3).map(Number));
}
const [fileModule] = options;
const {instantiate} = await import(runtime);
const files = fileModule ? (await import(fileModule)).nodeFiles : undefined;
const manifest = JSON.parse(readFileSync(join(directory, 'module.json'), 'utf8'));
// Windows reserves both child stdio pipes for the network protocol. Route
// ordinary guest output locally, including print, even before a claim.
const output = network && process.platform === 'win32' ? 2 : 1;
const instance = await instantiate(readFileSync(join(directory, 'module.wasm')),
  text => write(output, Buffer.from(text)), {
    files, network,
    read: data => network ? 0 : readSync(0, data),
    write: data => write(output, data),
    error: data => write(2, data),
  });
process.exitCode = Number(instance.exports[manifest.__run.symbol]());
