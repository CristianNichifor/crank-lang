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

function networkPipes(mode, reader, writer, clock, windowsNowait) {
  const valid = fd => Number.isSafeInteger(fd) && fd >= 3 && fd <= 0x7fffffff;
  const privateStdio = process.platform === 'win32' && reader === 0 && writer === 1;
  if (![0, 1, 2, 3].includes(mode) ||
      (!privateStdio && (!valid(reader) || !valid(writer) || reader === writer))) {
    throw new Error('invalid network pipe grant');
  }
  if (windowsNowait && (!privateStdio || !clock)) throw new Error('invalid nonblocking pipe grant');
  // The launcher configures O_NONBLOCK or PIPE_NOWAIT before spawning.
  const nonblocking = clock && (process.platform !== 'win32' || windowsNowait);
  const pause = nonblocking && new Int32Array(new SharedArrayBuffer(4));
  function transfer(bytes, reading, until) {
    for (;;) {
      if (until !== undefined && process.hrtime.bigint() >= until) return -2;
      try {
        const count = reading ? readSync(reader, bytes) : writeSync(writer, bytes);
        // A full PIPE_NOWAIT byte pipe can successfully write zero bytes.
        if (reading || count || !windowsNowait || !bytes.length) return count;
      }
      catch (error) {
        if (reading && error.code === 'EPIPE') return 0;
        if (error.code === 'EINTR') continue;
        if (!nonblocking || !['EAGAIN', 'EWOULDBLOCK'].includes(error.code)) return -1;
      }
      const remaining = until === undefined ? 1 : Number(until - process.hrtime.bigint()) / 1e6;
      if (remaining <= 0) return -2;
      Atomics.wait(pause, 0, 0, Math.min(1, remaining));
    }
  }
  return {
    take: () => mode,
    read: bytes => transfer(bytes, true),
    write: bytes => transfer(bytes, false),
    readUntil: nonblocking ? (bytes, until) => transfer(bytes, true, until) : undefined,
    writeUntil: nonblocking ? (bytes, until) => transfer(bytes, false, until) : undefined,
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
  const grant = options.splice(0, 3).map(Number);
  const clock = options[0] === '--clock';
  if (clock) options.shift();
  const windowsNowait = options[0] === '--windows-nowait';
  if (windowsNowait) options.shift();
  network = networkPipes(...grant, clock, windowsNowait);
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
