// Inject errors into the real Node adapter without changing its public API.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
import {nodeFiles} from '../../runtime/js/wasm-node-files.mjs';

function fail(code) { throw Object.assign(new Error(code), {code}); }
function using(overrides, test) {
  const saved = Object.fromEntries(Object.keys(overrides).map(key => [key, fs[key]]));
  Object.assign(fs, overrides);
  syncBuiltinESMExports();
  try { test(); } finally {
    Object.assign(fs, saved);
    syncBuiltinESMExports();
  }
}

const data = Buffer.from('abc');
const path = Buffer.from('held');
const {closeSync, fstatSync, openSync, writeSync} = fs;
// A background Node thread can reuse a descriptor as soon as closeSync
// returns. Match each successful open to one successful close in order,
// and count attempts separately to detect retries after the late EINTR.
function checkCleanup(overrides, test, expected = 1) {
  const opened = [], closed = [];
  let attempts = 0;
  using({
    ...overrides,
    openSync(...args) {
      const fd = (overrides.openSync ?? openSync)(...args);
      opened.push(fd);
      return fd;
    },
    closeSync(fd) {
      ++attempts;
      if (fd !== opened[closed.length]) fail('EBADF');
      closeSync(fd);
      closed.push(fd);
      fail('EINTR');
    },
  }, test);
  assert.equal(opened.length, expected);
  assert.equal(attempts, expected);
  assert.deepEqual(closed, opened);
}
let queries = 0;
const failedCheck = {
  fstatSync() { fail(++queries % 2 ? 'EINTR' : 'EIO'); },
};
checkCleanup(failedCheck, () => assert.equal(nodeFiles.openPath(path, false), -1));
assert.equal(queries, 2);

if (process.platform === 'linux' && fs.existsSync('/proc/self/fd')) {
  const root = fs.openSync('.', fs.constants.O_DIRECTORY);
  checkCleanup(failedCheck, () => {
    assert.equal(nodeFiles.openBeneath(root, path, false), -1);
    assert.equal(nodeFiles.create(root, path, 0), -1);
  }, 2);
  assert.equal(queries, 6);
  checkCleanup({
    fchmodSync() { fail('EACCES'); },
    unlinkSync() { fail('EIO'); },
  }, () => assert.equal(nodeFiles.create(root, Buffer.from('fresh'), 512 + 0o600), -5));
  checkCleanup({
    openSync(name, ...args) {
      if (name.toString().endsWith('/nested')) fail('EMFILE');
      return openSync(name, ...args);
    },
  }, () => assert.equal(nodeFiles.openBeneath(root, Buffer.from('sub/nested'), false), -1));
  assert.ok(fstatSync(root).isDirectory());
  closeSync(root);
}

assert.deepEqual(fs.readFileSync(path), data);
const held = fs.openSync(path, 'r+');
let truncations = 0;
using({ftruncateSync() { ++truncations; }}, () => {
  for (const size of [-1n, (1n << 53n) + 1n, 1n << 63n])
    assert.equal(nodeFiles.truncate(held, size), -1);
});
assert.equal(truncations, 0);
for (const at of [-1n, 1n << 63n]) assert.equal(nodeFiles.readAt(held, Buffer.alloc(1), at), -1);

const attempts = [];
using({writeSync(fd, bytes, offset, length) {
  attempts.push([offset, length]);
  if (attempts.length === 1) return writeSync(fd, bytes, offset, 1);
  if (attempts.length === 2) fail('EINTR');
  if (attempts.length === 3) return 0;
  fail('EIO');
}}, () => {
  assert.equal(nodeFiles.write(held, Buffer.alloc(0)), 0);
  assert.equal(nodeFiles.write(held, Buffer.from('XYZ')), -1);
});
assert.deepEqual(attempts, [[0, 3], [1, 2], [1, 2]]);
assert.equal(nodeFiles.write(held, Buffer.from('Q')), 0);
assert.equal(nodeFiles.close(held), 0);
assert.equal(fs.readFileSync(path, 'utf8'), 'XQc');
