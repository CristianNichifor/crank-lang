// Exercise the Darwin adapter on a real POSIX filesystem, including in Linux CI.
import assert from 'node:assert/strict';
import {closeSync, constants, existsSync, mkdirSync, openSync, readFileSync, symlinkSync} from 'node:fs';

delete process.env.CRANK_NODE_DIR_ADDON;
if (process.platform !== 'darwin') Object.defineProperty(process, 'platform', {value: 'darwin'});
const {nodeFiles: files} = await import('../../runtime/js/wasm-node-files.mjs');
const name = Buffer.from('store');
const fd = files.create(-1, name, 1);
assert.ok(fd >= 0);
assert.equal(files.write(fd, Buffer.from('record')), 0);
assert.equal(files.close(fd), 0);
assert.equal(files.create(-1, name, 1), -6); // AlreadyExists
const reader = files.openBeneath(-1, name, false);
assert.ok(reader >= 0);
assert.equal(readFileSync(reader, 'utf8'), 'record');
assert.equal(files.close(reader), 0);

mkdirSync('elsewhere');
const folder = openSync('elsewhere', constants.O_RDONLY | constants.O_DIRECTORY);
try {
  for (const handle of [folder, -2]) {
    assert.equal(files.openBeneath(handle, name, false), -2);
    assert.equal(files.create(handle, name, 0), -2);
    assert.equal(files.change(handle, name, 1), -2);
  }
  assert.equal(files.list(folder), -2);
} finally { closeSync(folder); }
assert.equal(files.openBeneath(-1, Buffer.from('elsewhere'), true), -2);
for (const path of ['elsewhere/item', '../item', '/item', './store']) {
  assert.equal(files.create(-1, Buffer.from(path), 1), -2);
  assert.equal(files.openBeneath(-1, Buffer.from(path), false), -2);
  assert.equal(files.change(-1, Buffer.from(path), 1), -2);
}
for (const path of ['', '.', '..', 'store\0other']) {
  assert.equal(files.create(-1, Buffer.from(path), 1), -10);
}

symlinkSync('store', 'alias');
const link = Buffer.from('alias');
assert.equal(files.create(-1, link, 1), -6);
assert.equal(files.create(-1, link, 0), -3);
assert.equal(files.openBeneath(-1, link, false), -3);
assert.equal(files.change(-1, link, 1), 0);
assert.ok(!existsSync('alias'));
assert.equal(readFileSync('store', 'utf8'), 'record');
assert.equal(files.change(-1, name, 1), 0);
assert.ok(!existsSync('store'));
