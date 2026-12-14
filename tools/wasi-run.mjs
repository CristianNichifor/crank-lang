// Run a WASI preview 1 command module with Node's node:wasi; exits with its status.
// Usage: node tools/wasi-run.mjs [--env=KEY=VALUE...] [--dir=HOST::GUEST...] module.wasm [args...]. Wasmtime is the
// reference host (wasmtime run module.wasm); this is the fallback where it is not installed, and
// not a sandbox if another program can change the directory.
import { readFile } from 'node:fs/promises';
import { WASI } from 'node:wasi';

const words = process.argv.slice(2);
const env = {};
while (words[0]?.startsWith('--env=')) {
  const pair = words.shift().slice(6);
  const at = pair.indexOf('=');
  env[pair.slice(0, at)] = pair.slice(at + 1);
}
const preopens = {};
while (words[0]?.startsWith('--dir=')) {
  const [host, guest] = words.shift().slice(6).split('::');
  preopens[guest] = host;
}
const [path, ...args] = words;
const wasi = new WASI({ version: 'preview1', args: [path, ...args], env, preopens, returnOnExit: true });
const module = await WebAssembly.compile(await readFile(path));
const instance = await WebAssembly.instantiate(module, wasi.getImportObject());
process.exitCode = wasi.start(instance);
