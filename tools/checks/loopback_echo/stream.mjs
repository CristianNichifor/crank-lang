// Expose only the fixture's byte streams to the core Wasm module.
import {readFileSync, readSync, writeSync} from 'node:fs';
import {join} from 'node:path';

const [runtime, directory] = process.argv.slice(2);
const {instantiate} = await import(runtime);
const manifest = JSON.parse(readFileSync(join(directory, 'module.json'), 'utf8'));
const instance = await instantiate(readFileSync(join(directory, 'module.wasm')),
  () => { throw new Error('unexpected text output'); }, {
    read: data => readSync(0, data, 0, Math.min(2, data.length)),
    write: data => writeSync(1, data) === data.length ? 0 : -1,
  });
process.exitCode = Number(instance.exports[manifest.__run.symbol]());
