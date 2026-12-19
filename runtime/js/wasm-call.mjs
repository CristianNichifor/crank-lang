import {readFile} from 'node:fs/promises';
import {readSync,writeSync} from 'node:fs';
import path from 'node:path';
import {instantiate, nodeRandomFill} from './wasm-runtime.mjs';
import {nodeFiles} from './wasm-node-files.mjs';
import {scalarArgument} from './wasm-values.mjs';
const [directory, name = '__run', ...args] = process.argv.slice(2);
if (!directory) throw new Error('Name the folder of a build: wasm-call.mjs FOLDER [EXPORT ARGUMENTS...]');
const manifest = JSON.parse(await readFile(path.join(directory, 'module.json'), 'utf8'));
const spec = manifest[name];
if (!spec) throw new Error(`Unknown export ${name}`);
// The words after __run are the arguments of the program.
if (name !== '__run' && args.length !== spec.params.length) throw new Error(`${name} expects ${spec.params.length} arguments`);
const values = name === '__run' ? [] : args.map((a,i) => scalarArgument(spec.params[i], a));
const instance = await instantiate(await readFile(path.join(directory, 'module.wasm')), text => process.stdout.write(text), {randomFill: nodeRandomFill, read: data => { try { return readSync(0,data); } catch { return -1; } }, write: data => { try { let n=0; while(n<data.length) n+=writeSync(1,data,n); return 0; } catch { return -1; } }, error: data => { try { let n=0; while(n<data.length) n+=writeSync(2,data,n); return 0; } catch { return -1; } }, files: nodeFiles, args});
try {
  const result = instance.exports[spec.symbol](...values);
  if (name === '__run') process.exitCode = Number(result);
  else if (spec.return !== 'void') {
    const value = ['u64','usize'].includes(spec.return) ? BigInt.asUintN(64, result)
      : spec.return === 'u32' ? result >>> 0 : result;
    console.log(String(value));
  }
} catch(e) { console.error(e.trapReport ?? `Wasm execution failed: ${e.message}`); process.exitCode = 1; }
