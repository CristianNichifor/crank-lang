// Compare observable execution, not engine-specific trap text or NaN payloads.
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {instantiate, nodeRandomFill} from './wasm-runtime.mjs';
import {nodeFiles} from './wasm-node-files.mjs';

const [referenceDirectory, directDirectory] = process.argv.slice(2);
if (!referenceDirectory || !directDirectory) throw new Error('Expected reference and direct artifact directories');
const inputChunks = [];
for await (const chunk of process.stdin) inputChunks.push(chunk);
const input = Buffer.concat(inputChunks);

function normalize(value, type) {
  if (type === 'void') return null;
  if (type === 'f32' || type === 'f64') {
    if (Number.isNaN(value)) return 'nan';
    const bytes = Buffer.alloc(type === 'f32' ? 4 : 8);
    if (type === 'f32') bytes.writeFloatLE(value); else bytes.writeDoubleLE(value);
    return bytes.toString('hex');
  }
  if (type === 'u64' || type === 'usize') return String(BigInt.asUintN(64, value));
  if (type === 'u32') return String(value >>> 0);
  return String(value);
}
async function load(directory) {
  const manifest = JSON.parse(await readFile(path.join(directory, 'module.json')));
  const binary = await readFile(path.join(directory, 'module.wasm'));
  if (!WebAssembly.validate(binary)) throw new Error(`Invalid module: ${directory}`);
  return {manifest, binary};
}
async function run(program, name) {
  let offset = 0;
  const output = [], errors = [];
  const instance = await instantiate(program.binary, text => output.push(Buffer.from(text)), {
    read(destination) {
      const count = Math.min(destination.length, input.length - offset);
      destination.set(input.subarray(offset, offset + count)); offset += count; return count;
    },
    write(bytes) { output.push(Buffer.from(bytes)); return 0; },
    error(bytes) { errors.push(Buffer.from(bytes)); return 0; },
    files: nodeFiles,
    randomFill: nodeRandomFill,
  });
  const spec = program.manifest[name];
  let result;
  try { result = {value: normalize(instance.exports[spec.symbol](), spec.return)}; }
  catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    result = {trap: true};
  }
  return {...result, consumed: offset, output: Buffer.concat(output).toString('base64'), errors: Buffer.concat(errors).toString('base64')};
}
const reference = await load(referenceDirectory), direct = await load(directDirectory);
assert.deepStrictEqual(reference.manifest, direct.manifest, 'Export manifests differ');
let compared = 0;
for (const [name, spec] of Object.entries(reference.manifest)) {
  if (spec.params.length) continue;
  const expected = await run(reference, name), actual = await run(direct, name);
  if (JSON.stringify(expected) !== JSON.stringify(actual)) {
    throw new Error(`${name}: reference=${JSON.stringify(expected)} direct=${JSON.stringify(actual)}`);
  }
  ++compared;
}
console.log(JSON.stringify({compared, status: compared ? "compared" : "no-executable-entries"}));
