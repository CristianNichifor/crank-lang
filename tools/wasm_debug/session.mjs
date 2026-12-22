// The same-thread inspector resumes when the pause listener returns. Keep
// requests synchronous while stopped, including all reads of linear memory.
import {Session} from 'node:inspector';
import {readFileSync, readSync, writeSync} from 'node:fs';
import {instantiate} from '../../runtime/js/wasm-runtime.mjs';

let pending = '';
function receive() {
  while (!pending.includes('\n')) {
    const data = Buffer.alloc(4096);
    const n = readSync(0, data);
    if (!n) process.exit(0);
    pending += data.toString('ascii', 0, n);
  }
  const end = pending.indexOf('\n');
  const message = JSON.parse(pending.slice(0, end));
  pending = pending.slice(end + 1);
  return message;
}

function send(message) {
  const data = Buffer.from(JSON.stringify(message) + '\n');
  for (let i = 0; i < data.length;) i += writeSync(1, data, i);
}

const session = new Session();
session.connect();
function post(method, args = {}) {
  let result, error;
  session.post(method, args, (e, value) => { error = e; result = value; });
  if (error || !result) throw error ?? new Error('Inspector did not respond synchronously');
  return result;
}

function properties({objectId}) {
  return post('Runtime.getProperties', {objectId, ownProperties: true}).result;
}

function local(frame, index) {
  const scope = frame.scopeChain.find(item => item.type === 'local');
  if (!scope) return null;
  const slot = properties(scope.object)[index]?.value;
  if (slot?.subtype !== 'wasmvalue') return null;
  const value = properties(slot).find(item => item.name === 'value')?.value;
  return value?.description ?? null;
}

function guarded(listener) {
  return event => {
    try { listener(event.params); }
    catch (error) { send({error: error.message}); process.exit(1); }
  };
}

const {offsets, entry} = receive();
let script;
post('Debugger.enable');
session.on('Debugger.scriptParsed', guarded(p => {
  if (p.scriptLanguage === 'WebAssembly') script = p;
}));
const module = new WebAssembly.Module(readFileSync(process.argv[2]));
for (const {module: source, name} of WebAssembly.Module.imports(module)) {
  if (source !== 'env' || !['write', 'number', 'integer'].includes(name)) {
    send({error: 'Debugger refuses host import ' + source + '.' + name});
    process.exit(1);
  }
}
const instance = await instantiate(module, output => send({output}));
if (!script || !Number.isInteger(script.codeOffset)) throw new Error('Missing Wasm code offset');
const {codeOffset, scriptId} = script;
const installed = new Set();
offsets.sort((a, b) => a - b);
for (const [i, offset] of offsets.entries()) {
  const location = {scriptId, lineNumber: 0, columnNumber: codeOffset + offset};
  const {actualLocation} = post('Debugger.setBreakpoint', {location});
  // V8 skips structural opcodes such as loop. Keep the actual PC for
  // variable lifetimes, and report which source row owns that address.
  const actual = actualLocation.columnNumber - codeOffset;
  if (actual < offset || actual >= offsets[i + 1])
    throw new Error('Inspector moved a breakpoint outside its source row');
  installed.add(actual);
}
session.on('Debugger.paused', guarded(({callFrames}) => {
  const frames = callFrames.filter(f => f.location.scriptId === scriptId);
  const pcs = frames.map(f => f.location.columnNumber - codeOffset);
  if (!installed.has(pcs[0])) throw new Error('Unexpected inspector pause');
  send({pcs});
  while (true) {
    const request = receive();
    if (request.resume) break;
    if ('slot' in request) send({value: local(frames[request.frame], request.slot)});
    else {
      const {address, size} = request;
      const buffer = instance.exports.memory.buffer;
      const valid = address >= 0 && address + size <= buffer.byteLength && size <= 8;
      send({value: valid ? Buffer.from(buffer, address, size).toString('hex') : null});
    }
  }
  post('Debugger.resume');
}));
try {
  send({exit: Number(instance.exports[entry]())});
} catch (error) {
  send({error: error.trapReport ?? error.message});
} finally {
  session.disconnect();
}
