// Runs the named tests, each in a fresh instance, and writes one JSON line per test.
import {readFile} from 'node:fs/promises';
import {writeSync} from 'node:fs';
import path from 'node:path';
import {instantiate, nodeRandomFill} from './wasm-runtime.mjs';
import {nodeFiles} from './wasm-node-files.mjs';

const [directory, ...names] = process.argv.slice(2);
const manifest = JSON.parse(await readFile(path.join(directory, 'module.json'), 'utf8'));
const binary = await readFile(path.join(directory, 'module.wasm'));
const text = chunks => Buffer.concat(chunks).toString('utf8');
for (const name of names) {
  const output = [], errors = [];
  const keep = chunks => data => { chunks.push(Buffer.from(data)); return 0; };
  let report = null, message = null, leaked = null;
  try {
    const instance = await instantiate(binary, keep(output),
      {randomFill: nodeRandomFill, read: () => 0, write: keep(output), error: keep(errors), files: nodeFiles});
    // Absent when the module has no allocator, and the bytes without --memory-limit.
    const live = () => [instance.exports.crank_live_allocations, instance.exports.crank_live_bytes]
      .map(read => read ? Number(read()) : null);
    const before = live();
    instance.exports[manifest[name].symbol]();
    leaked = live().map((count, i) => count === null ? null : count - before[i]);
  } catch (error) {
    report = error.trapReport ?? null;
    message = `Wasm execution failed: ${error.message}`;
  }
  const line = Buffer.from(JSON.stringify({report, message, leaked, output: text(output), errors: text(errors)}) + '\n');
  for (let sent = 0; sent < line.length;) sent += writeSync(1, line, sent);
}
