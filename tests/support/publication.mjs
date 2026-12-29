// Exercise each application's real Wasm entry with one controlled io.files adapter.
// Keep real writes and renames so bytes at the destination can be checked independently.
import assert from 'node:assert/strict';
import {existsSync, readFileSync, unlinkSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {gunzipSync} from 'node:zlib';
import {instantiate} from '../../runtime/js/wasm-runtime.mjs';
import {nodeFiles} from '../../runtime/js/wasm-node-files.mjs';

const [build, application] = process.argv.slice(2);
const compact = application === 'table_store';
const target = compact ? 'saved/t.db' : 'output';
const temporary = target + (compact ? '.new' : '.part');
const args = compact ? [target, 'compact'] : ['expand', 'input.gz', target];
const old = readFileSync(target);
const module = await WebAssembly.compile(readFileSync(join(build, 'module.wasm')));
const {symbol} = JSON.parse(readFileSync(join(build, 'module.json'))).__run;
const text = data => Buffer.from(data).toString();

async function run(failures, expected, message, published = false) {
  writeFileSync(target, old);
  const events = [];
  let staged, source, parent, syncs = 0, writes = 0, errors = '';
  const files = {
    ...nodeFiles,
    create(dir, path, how) {
      const file = nodeFiles.create(dir, path, how);
      if (text(path) === temporary) {
        assert.ok(file >= 0);
        staged = file;
        events.push('create');
      }
      return file;
    },
    openBeneath(dir, path, directory) {
      const fd = nodeFiles.openBeneath(dir, path, directory);
      if (compact && !directory && text(path) === target) source = fd;
      if (directory && text(path) === 'saved') parent = fd;
      return fd;
    },
    write(fd, bytes) {
      if (fd !== staged || !bytes.length) return nodeFiles.write(fd, bytes);
      events.push('write');
      if (failures.includes('write' + ++writes)) {
        // The ABI reports failure even when a prefix reached the disk.
        assert.ok(bytes.length > 1);
        assert.equal(nodeFiles.write(fd, bytes.subarray(0, 1)), 0);
        return -1;
      }
      return nodeFiles.write(fd, bytes);
    },
    sync(fd) {
      // A folder opened after rename can reuse the staged descriptor.
      if (events.includes('rename')) {
        assert.equal(fd, parent);
        events.push('directory');
        if (failures.includes('directory')) return -1;
        if (failures.includes('unsupported')) return -13;
      } else {
        assert.equal(fd, staged);
        events.push('sync');
        if (failures.includes('sync' + ++syncs)) return -1;
      }
      return nodeFiles.sync(fd);
    },
    close(fd) {
      if (fd === source) source = undefined;
      const result = nodeFiles.close(fd);
      if (fd === staged && !events.includes('rename')) {
        events.push('close');
        assert.equal(result, 0);
        if (failures.includes('close')) return -1;
      }
      return result;
    },
    rename(dir, from, to) {
      assert.equal(text(from), temporary);
      assert.equal(text(to), target);
      assert.equal(source, undefined, 'the input pager must be closed before publication');
      assert.deepEqual(readFileSync(target), old);
      events.push('rename');
      return failures.includes('rename') ? -1 : nodeFiles.rename(dir, from, to);
    },
    change(dir, path, operation) {
      if (text(path) === temporary) {
        assert.equal(operation, 1);
        events.push('remove');
        if (failures.includes('remove')) return -1;
      }
      return nodeFiles.change(dir, path, operation);
    },
  };
  const instance = await instantiate(module, assert.fail, {
    args, files, error(bytes) { errors += text(bytes); return 0; },
  });
  const result = Number(instance.exports[symbol]());
  assert.equal(result, message ? 2 : 0, errors);
  assert.deepEqual(events, expected.split(' '), failures.join(','));
  const location = compact ? '' : target + ': ';
  assert.equal(errors, message ? application + ': ' + location + message + '\n' : '');
  assert.equal(source, undefined);
  assert.equal(existsSync(target + '.lock'), false);
  assert.equal(existsSync(temporary), failures.includes('remove'));
  if (existsSync(temporary)) unlinkSync(temporary);
  const current = readFileSync(target);
  if (!published) assert.deepEqual(current, old);
  else if (!compact) assert.deepEqual(current, gunzipSync(readFileSync('input.gz')));
  return current;
}

// A compacted store syncs the initial cut, the copied trees and the final
// checkpoint. gzip has one write for the small expansion in this fixture.
const beforeWrite = compact ? 'create sync' : 'create';
const beforeSync = compact ? 'create sync write sync write' : 'create write';
const beforeRename = beforeSync + ' sync close';
const complete = beforeRename + (compact ? ' rename directory' : ' rename');
await run(['write1', 'close'], beforeWrite + ' write close remove', 'file write failed');
if (compact) {
  await run(['write2', 'close'], beforeSync + ' close remove', 'file write failed');
  await run(['sync1'], 'create sync close remove', 'file sync failed');
  await run(['sync2'], 'create sync write sync close remove', 'file sync failed');
}
await run([compact ? 'sync3' : 'sync1', 'close'], beforeRename + ' remove', 'file sync failed');
await run(['close'], beforeRename + ' remove', 'file close failed');
await run(['rename'], beforeRename + ' rename remove', 'rename failed');
await run(['rename', 'remove'], beforeRename + ' rename remove', 'rename failed');
const replacement = await run([], complete, '', true);
if (compact) {
  assert.notDeepEqual(replacement, old);
  assert.deepEqual(await run(['unsupported'], complete, '', true), replacement);
  assert.deepEqual(await run(['directory'], complete, 'file sync failed', true), replacement);
}
