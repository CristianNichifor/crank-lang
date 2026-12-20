// The only guest streams are the host's pipes. Diagnostics stay on stderr.
import {readFileSync, readSync, writeSync} from 'node:fs';
import {join} from 'node:path';

function write(fd, bytes) {
  for (let at = 0; at < bytes.length;) {
    const n = writeSync(fd, bytes, at, bytes.length - at);
    if (!n) throw new Error('short stream write');
    at += n;
  }
  return 0;
}

const [runtime, directory, fileModule] = process.argv.slice(2);
const {instantiate} = await import(runtime);
const files = fileModule ? (await import(fileModule)).nodeFiles : undefined;
const manifest = JSON.parse(readFileSync(join(directory, 'module.json'), 'utf8'));
const instance = await instantiate(readFileSync(join(directory, 'module.wasm')),
  text => write(1, Buffer.from(text)), {
    files,
    read: data => readSync(0, data),
    write: data => write(1, data),
    error: data => write(2, data),
  });
process.exitCode = Number(instance.exports[manifest.__run.symbol]());
