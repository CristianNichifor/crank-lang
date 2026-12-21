// Exercise the actual POSIX addon on Linux as well as macOS.
import assert from 'node:assert/strict';
import {mkdirSync, readFileSync, renameSync, symlinkSync, writeFileSync} from 'node:fs';

if (process.platform !== 'darwin') Object.defineProperty(process, 'platform', {value: 'darwin'});
const addon = process.env.CRANK_NODE_DIR_ADDON;
process.env.CRANK_NODE_DIR_ADDON = './dir.node';
await assert.rejects(import('../../runtime/js/wasm-node-files.mjs?relative'), /absolute .node path/);
process.env.CRANK_NODE_DIR_ADDON = addon;
const {nodeFiles: files} = await import('../../runtime/js/wasm-node-files.mjs');
const name = Buffer.from('record');
mkdirSync('grant');
writeFileSync('record', 'cwd');
const dir = files.openBeneath(-1, Buffer.from('grant'), true);
assert.ok(dir >= 0);
renameSync('grant', 'moved');
symlinkSync('.', 'grant');
symlinkSync('..', 'moved/out');
symlinkSync('../record', 'moved/alias');

for (const invalid of [-2, -100, -1.5, 0xffffffff, 2**32 + dir]) {
  assert.ok(files.create(invalid, name, 0) < 0);
  assert.ok(files.change(invalid, name, 1) < 0);
}
for (const path of ['../record', '/record', './record', 'record\0extra', 'out//record'])
  assert.ok(files.create(dir, Buffer.from(path), 0) < 0);
for (const path of ['alias', 'out/record']) {
  assert.equal(files.create(dir, Buffer.from(path), 0), -3);
  assert.equal(files.openBeneath(dir, Buffer.from(path), false), -3);
  assert.equal(files.mode(dir, Buffer.from(path)), -3);
}
assert.equal(files.change(dir, Buffer.from('alias'), 1), 0);
assert.equal(files.change(dir, Buffer.from('sub'), 0), 0);
const nested = Buffer.from('sub/item');
const fd = files.create(dir, nested, 512 + 0o640);
assert.ok(fd >= 0);
assert.equal(files.write(fd, Buffer.from('held')), 0);
assert.equal(files.close(fd), 0);
assert.equal(files.mode(dir, nested), 0o640);
assert.equal(files.rename(dir, nested, Buffer.from('out/record')), -3);
assert.equal(files.rename(dir, nested, name), 0);
assert.equal(files.create(dir, name, 1), -6);
assert.equal(files.change(dir, Buffer.from('sub'), 2), 0);
const reader = files.openBeneath(dir, name, false);
assert.ok(reader >= 0);
assert.equal(readFileSync(reader, 'utf8'), 'held');
assert.equal(files.close(reader), 0);
assert.equal(readFileSync('moved/record', 'utf8'), 'held');
assert.equal(readFileSync('record', 'utf8'), 'cwd');

for (let i=0; i<64; i++) writeFileSync('moved/' + 'a'.repeat(80) + i, '');
const reopened = files.openBeneath(dir, Buffer.alloc(0), true);
assert.ok(reopened >= 0);
for (const handle of [dir, reopened, dir]) {
  const listing = files.list(handle);
  assert.ok(listing.length > 4096);
  assert.ok(listing.includes(Buffer.from('frecord\0')));
  assert.ok(listing.includes(Buffer.from('lout\0')));
  assert.equal(listing.toString().split('\0').length, 67);
}
assert.equal(files.close(reopened), 0);
assert.equal(files.change(dir, name, 1), 0);
assert.equal(files.close(dir), 0);
assert.equal(readFileSync('record', 'utf8'), 'cwd');
