// Run a WASI preview 1 command module with Node's node:wasi; exits with its status.
// Usage: node tools/wasi-run.mjs module.wasm [args...]. Wasmtime is the reference host
// (wasmtime run module.wasm); this is the fallback where it is not installed.
import { readFile } from 'node:fs/promises';
import { WASI } from 'node:wasi';

const [path, ...args] = process.argv.slice(2);
const wasi = new WASI({ version: 'preview1', args: [path, ...args], env: {}, returnOnExit: true });
const module = await WebAssembly.compile(await readFile(path));
const instance = await WebAssembly.instantiate(module, wasi.getImportObject());
process.exitCode = wasi.start(instance);
