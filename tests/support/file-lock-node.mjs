// The native helper inherits a duplicate of the descriptor, never a path.
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
import {openLockedUpdate, openLockedEmpty, openLockedAppend} from '../../runtime/js/wasm-node-locks.mjs';

const path = Buffer.from('sub/file');
const lock = fd => {
  const run = spawnSync(process.argv[2], [], {stdio: ['ignore', 'pipe', 'pipe', fd], timeout: 5000});
  assert.equal(run.status, 0);
  assert.match(run.stdout.toString(), /^(0|1)\n$/);
  return Number(run.stdout);
};
for (const open of [openLockedUpdate, openLockedEmpty, openLockedAppend]) {
  assert.deepEqual(open(3, 1, path, lock), {status: -5});
  assert.deepEqual(open(-1, 3, path, lock), {status: -1});
  assert.deepEqual(open(-1, 3, path), {status: -1});
  assert.deepEqual(open(3, 3, path), {status: -2});
  assert.deepEqual(open(3, 3, 'sub/file', lock), {status: -10});
}
if (process.platform !== 'linux' || !fs.existsSync('/proc/self/fd')) {
  assert.deepEqual(openLockedUpdate(3, 3, path, lock), {status: -2});
  assert.deepEqual(openLockedEmpty(3, 3, path, lock), {status: -2});
  assert.deepEqual(openLockedAppend(3, 3, path, lock), {status: -2});
  process.exit(0);
}

fs.mkdirSync('sub');
fs.renameSync('file.bin', path);
fs.linkSync(path, 'alias');
fs.symlinkSync('sub', 'link');
fs.symlinkSync('sub/file', 'leaf');
const dir = fs.openSync('.', fs.constants.O_DIRECTORY);
const bytes = name => fs.readFileSync(name, 'utf8');
for (const [name, status] of [['missing', -4], ['../file', -10], ['link/file', -3], ['leaf', -3]]) {
  assert.deepEqual(openLockedEmpty(dir, 3, Buffer.from(name), lock), {status});
  assert.deepEqual(openLockedAppend(dir, 3, Buffer.from(name), lock), {status});
}
assert.equal(fs.existsSync('missing'), false);

fs.mkdirSync('sub/deep');
fs.linkSync(path, 'sub/deep/file');
const deepFile = Buffer.from('sub/deep/file');
const realClose = fs.closeSync;
const directoryCloses = [];
let held;
try {
  fs.closeSync = fd => {
    const directory = fs.fstatSync(fd).isDirectory();
    realClose(fd);
    if (directory) {
      directoryCloses.push(fd);
      throw Object.assign(new Error(), {code: 'EINTR'});
    }
  };
  syncBuiltinESMExports();
  held = openLockedUpdate(dir, 3, deepFile, lock);
  assert.equal(held.status, 0);
  assert.deepEqual(openLockedEmpty(dir, 3, deepFile, lock), {status: 1});
  assert.deepEqual(openLockedUpdate(dir, 3, Buffer.from('sub/deep/missing'), lock), {status: -4});
  assert.equal(directoryCloses.length, 6);
  assert.ok(!directoryCloses.includes(dir));
  assert.equal(bytes(path), 'abc');
} finally {
  fs.closeSync = realClose;
  syncBuiltinESMExports();
  if (held?.handle !== undefined) realClose(held.handle);
}
const afterClose = openLockedUpdate(dir, 3, deepFile, lock);
assert.equal(afterClose.status, 0);
fs.closeSync(afterClose.handle);
let attempted = false;
assert.deepEqual(openLockedEmpty(dir, 3, Buffer.from('fifo'), () => {
  attempted = true;
  return 0;
}), {status: -1});
assert.equal(attempted, false);
const update = openLockedUpdate(dir, 3, path, lock);
assert.equal(update.status, 0);
const first = Buffer.alloc(1);
assert.equal(fs.readSync(update.handle, first), 1);
assert.equal(first.toString(), 'a');
let candidate;
const remember = fd => { candidate = fd; return lock(fd); };
const close = fs.closeSync;
let closes = 0;
try {
  fs.closeSync = fd => {
    ++closes;
    close(fd);
    throw Object.assign(new Error(), {code: 'EINTR'});
  };
  syncBuiltinESMExports();
  assert.deepEqual(openLockedEmpty(dir, 3, Buffer.from('alias'), remember), {status: 1});
  assert.equal(closes, 1);
} finally {
  fs.closeSync = close;
  syncBuiltinESMExports();
}
assert.throws(() => fs.fstatSync(candidate), {code: 'EBADF'});
assert.equal(bytes(path), 'abc');
fs.writeSync(update.handle, 'X');
assert.equal(bytes(path), 'aXc');
fs.closeSync(update.handle);

// Fail after actual acquisition. The next open must be able to acquire.
const truncate = fs.ftruncateSync;
try {
  const attempts = [];
  fs.ftruncateSync = (fd, size) => {
    attempts.push([fd, size]);
    throw Object.assign(new Error(), {code: attempts.length === 1 ? 'EINTR' : 'EACCES'});
  };
  syncBuiltinESMExports();
  assert.deepEqual(openLockedEmpty(dir, 3, path, remember), {status: -5});
  assert.deepEqual(attempts, [[candidate, 0], [candidate, 0]]);
  assert.throws(() => fs.fstatSync(candidate), {code: 'EBADF'});
  assert.equal(bytes(path), 'aXc');
} finally {
  fs.ftruncateSync = truncate;
  syncBuiltinESMExports();
}
const empty = openLockedEmpty(dir, 3, path, fd => {
  const status = lock(fd);
  fs.renameSync(path, 'old');
  fs.writeFileSync(path, 'replacement');
  return status;
});
assert.equal(empty.status, 0);
assert.equal(bytes('old'), '');
assert.deepEqual(openLockedUpdate(dir, 3, Buffer.from('old'), lock), {status: 1});
fs.writeSync(empty.handle, 'new');
fs.closeSync(empty.handle);
assert.equal(bytes('alias'), 'new');
assert.equal(bytes(path), 'replacement');
// The root capability keeps naming the held directory after replacement.
const sub = fs.openSync('sub', fs.constants.O_DIRECTORY);
fs.renameSync('sub', 'moved');
fs.mkdirSync('sub');
fs.writeFileSync(path, 'untouched');
const replaced = openLockedEmpty(sub, 3, Buffer.from('file'), lock);
assert.equal(replaced.status, 0);
fs.closeSync(replaced.handle);
assert.equal(bytes('moved/file'), '');
assert.equal(bytes(path), 'untouched');
const append = openLockedAppend(dir, 3, path, lock);
assert.equal(append.status, 0);
assert.throws(() => fs.readSync(append.handle, first), {code: 'EBADF'});
assert.deepEqual(openLockedEmpty(dir, 3, path, lock), {status: 1});
assert.deepEqual(openLockedAppend(dir, 3, path, lock), {status: 1});
fs.appendFileSync(path, '+');
fs.writeSync(append.handle, 'tail');
fs.closeSync(append.handle);
assert.equal(bytes(path), 'untouched+tail');
fs.closeSync(sub);
fs.closeSync(dir);
