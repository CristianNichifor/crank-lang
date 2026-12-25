"""The opt-in worker command runs once and leaves ordinary Wasm unchanged."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.doc_tests import examples

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = examples(ROOT / 'docs/reference/wasm-workers.md')[0].source
TRIPLE = ROOT / 'tools/checks/wasm_thread_probe/spawn_three.crk'
WIDE = TRIPLE.with_name('spawn_nine.crk')
ATOMIC = TRIPLE.with_name('spawn_atomic.crk')
RECORDS = TRIPLE.with_name('spawn_records.crk')
RECURSIVE = TRIPLE.with_name('spawn_recursive.crk')
READS = ROOT / 'tests/fixtures/wasm-worker-file-reads.crk'
TOOLCHAIN = all(shutil.which(name) for name in ('clang', 'wasm-ld', 'node'))


class WasmWorkersCliTests(unittest.TestCase):
    def cli(self, folder, *args, env=None):
        return subprocess.run([sys.executable, ROOT / 'crank', *args], cwd=folder,
                              capture_output=True, text=True, timeout=60, env=env)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_float_atomic_bit_patterns_and_single_winner(self):
        fixture = ROOT / 'tests/pass/atomic-float.crk'
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                result = self.cli(folder, 'run-wasm-workers', fixture, '--wasm-backend', backend, '--workers', '2')
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual((report['result'], report['submissions']), (0, 1))
                self.assertGreater(report['threadId'], 0)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_scoped_team_reuse_shutdown_and_host_refusal(self):
        fixture = ROOT / 'tests/fixtures/work-team.crk'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            hook = root / 'observe-workers.cjs'
            hook.write_text("""
const fs = require('node:fs');
const {syncBuiltinESMExports} = require('node:module');
const threads = require('node:worker_threads');

if (threads.isMainThread) {
    const workers = [];
    const Worker = threads.Worker;
    threads.Worker = class extends Worker {
        constructor(...args) {
            super(...args);
            const row = {id: this.threadId};
            workers.push(row);
            this.on('exit', code => {
                row.code = code;
                row.retired = this.threadId === -1;
            });
        }
    };
    syncBuiltinESMExports();

    if (process.env.CRANK_TEST_NO_SHARED_MEMORY) {
        const Memory = WebAssembly.Memory;
        WebAssembly.Memory = class extends Memory {
            constructor(descriptor) {
                if (descriptor.shared) throw new Error('test host does not support shared Wasm memory');
                super(descriptor);
            }
        };
    }

    process.on('exit', () => fs.writeFileSync('worker-exits.json', JSON.stringify(workers)));
}
""")
            trace = root / 'worker-exits.json'
            env = {**os.environ, 'NODE_OPTIONS': '--require "./observe-workers.cjs"'}
            trapped_source = root / 'trapped.crk'
            # Both runners assign the last spawn to a worker. It traps in
            # the second submission, after the cancelled first group joined.
            trapped_source.write_text(fixture.read_text().replace(
                'let d = try spawn group, total(ref second.jobs, false)',
                'let d = try spawn group, trap_after_drain(ref second.jobs)') + """

fn trap_after_drain(jobs: ref work.Batch) -> u64 {
    let sum = total(ref jobs, false)
    return sum / (sum % 1)
}
""")

            for backend in ('clang', 'direct'):
                with self.subTest(backend=backend):
                    options = ('--wasm-backend', backend, '--workers', '2')
                    run = self.cli(folder, 'run-wasm-workers', fixture, *options, env=env)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    report = json.loads(run.stdout)
                    self.assertEqual((report['result'], report['submissions']), (0, 2))
                    ids = report['threadIds']
                    self.assertEqual(ids, [report['threadId']])
                    self.assertGreater(ids[0], 0)
                    self.assertEqual(json.loads(trace.read_text()),
                                     [{'id': tid, 'code': 0, 'retired': True} for tid in ids])

                    trace.unlink()
                    trapped = self.cli(folder, 'run-wasm-workers', trapped_source, *options, env=env)
                    self.assertEqual(trapped.returncode, 1)
                    self.assertEqual(trapped.stdout, '')
                    self.assertIn('Wasm worker trapped in task group 2', trapped.stderr)
                    exits = json.loads(trace.read_text())
                    self.assertEqual(len(exits), 1)
                    self.assertTrue(all(row['retired'] for row in exits), exits)

                    trace.unlink()
                    refused = self.cli(folder, 'run-wasm-workers', fixture, *options,
                                       env={**env, 'CRANK_TEST_NO_SHARED_MEMORY': '1'})
                    self.assertEqual(refused.returncode, 1)
                    self.assertEqual(refused.stdout, '')
                    self.assertIn('test host does not support shared Wasm memory', refused.stderr)
                    self.assertEqual(json.loads(trace.read_text()), [])

    @unittest.skipUnless(shutil.which('node'), 'needs Node')
    def test_direct_is_explicit_and_runs_recursive_groups(self):
        with tempfile.TemporaryDirectory() as folder:
            for flags in [(), ('--wasm-backend', 'clang')]:
                refused = self.cli(folder, 'run-wasm-workers', RECURSIVE, *flags)
                self.assertEqual(refused.returncode, 1)
                self.assertIn('recursive calls', refused.stderr)
                self.assertEqual(refused.stdout, '')
            for workers in (1, 2, 8):
                with self.subTest(workers=workers):
                    result = self.cli(folder, 'run-wasm-workers', RECURSIVE, '--wasm-backend', 'direct',
                                      '--workers', str(workers))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    row = json.loads(result.stdout)
                    self.assertEqual((row['result'], row['submissions']), (0, 32))
                    self.assertEqual('threadIds' in row, workers > 1)
                    ids = row.get('threadIds', [row['threadId']])
                    self.assertEqual(row['threadId'], ids[0])
                    self.assertEqual(len(set(ids)), workers)
                    self.assertGreater(min(ids), 0)

    @unittest.skipUnless(shutil.which('node'), 'needs Node')
    def test_direct_starts_only_executing_peers_and_preserves_signed_result(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'worker example.crk'
            # The wider group is reachable but its executor can be sequential.
            prefix = TRIPLE.read_text().split('fn main(')[0] + PROGRAM.split('fn main(')[0]
            for executor, groups, count in [('task.sequential()', 2, 1), ('task.parallel(host)', 6, 2)]:
                source.write_text(prefix + """
fn main(host: Host) -> i32 {
    let a = compute(task.parallel(host), 17) catch return 1
    if check(%s) != 0 { return 2 }
    let b = compute(task.parallel(host), 3) catch return 3
    return b - a
}
""" % executor)
                result = self.cli(folder, 'run-wasm-workers', source.name, '--wasm-backend', 'direct', '--workers', '8')
                self.assertEqual(result.returncode, 0, result.stderr)
                row = json.loads(result.stdout)
                self.assertEqual((row['result'], row['submissions']), (-280, groups))
                self.assertEqual(len(row['threadIds']), count)
                self.assertEqual(row['threadId'], row['threadIds'][0])

    def test_direct_requires_project_thread_permission(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'restricted.crk'
            source.write_text(PROGRAM)
            (source.parent / 'crank.toml').write_text('[permissions]\nproject = []\n')
            refused = self.cli(folder, 'run-wasm-workers', source.name, '--wasm-backend', 'direct')
            self.assertEqual(refused.returncode, 1)
            self.assertIn('E410', refused.stderr)
            self.assertIn('project uses threads', refused.stderr)
            self.assertEqual(refused.stdout, '')

    def test_c_exports_and_imports_are_refused_where_they_are_declared(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'library.crk'
            for text, code in (('export extern "C" fn nothing() { }\n', 'E209'), ('extern "C" fn nothing();\n', 'E212')):
                source.write_text(text + PROGRAM)
                for backend in ('direct', 'clang') if TOOLCHAIN else ('direct',):
                    with self.subTest(code=code, backend=backend):
                        refused = self.cli(folder, 'run-wasm-workers', source.name, '--wasm-backend', backend)
                        self.assertEqual((refused.returncode, refused.stdout), (1, ''))
                        self.assertIn('library.crk:1:', refused.stderr)
                        self.assertIn(f'error[{code}]', refused.stderr)

    def test_direct_refuses_effects_and_loan_conflicts(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'bad.crk'
            for program, reason in [
                (PROGRAM.replace('return sum', 'print(limit) return sum', 1), 'unsupported host effects: output'),
                (WIDE.read_text().replace('mut p2, 2', 'mut p1, 2'), 'E172'),
            ]:
                source.write_text(program)
                refused = self.cli(folder, 'run-wasm-workers', source.name, '--wasm-backend', 'direct')
                self.assertEqual(refused.returncode, 1)
                self.assertIn(reason, refused.stderr)
                self.assertEqual(refused.stdout, '')
                self.assertNotIn('Traceback', refused.stderr)

    def test_worker_effect_limit_reports_transitive_allocator_origin(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'allocation.crk'
            source.write_text(
                'fn reserve() { let heap = system_allocator() }\n'
                'fn relay() { reserve() }\n'
                + PROGRAM.replace('return sum', 'relay() return sum', 1))
            for backend in ('direct', 'clang'):
                with self.subTest(backend=backend):
                    refused = self.cli(folder, 'run-wasm-workers', source, '--wasm-backend', backend)
                    self.assertEqual(refused.returncode, 1)
                    self.assertIn('compute-only worker forbids allocate', refused.stderr)
                    self.assertIn('call chain: tally -> relay -> reserve -> allocation:system_allocator',
                                  refused.stderr)
                    self.assertIn('allocation.crk:1:', refused.stderr)
                    self.assertEqual(refused.stdout, '')

    @unittest.skipUnless(shutil.which('node'), 'needs Node')
    def test_direct_timeout_and_later_trap_have_no_result(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'trap.crk'
            source.write_text(PROGRAM.replace('return sum', 'return 120 / (18 - limit)', 1)
                              .replace('let result =', 'let warmup = compute(task.parallel(host), 14) catch return 1\n'
                                                       '    let result ='))
            for ms, reason in [('1', 'invocation exceeded 1 ms'), ('30000', 'worker trapped in task group 2')]:
                result = self.cli(folder, 'run-wasm-workers', source.name, '--wasm-backend', 'direct', '--timeout-ms', ms)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertIn(reason, result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    @unittest.skipUnless(TOOLCHAIN and sys.platform in {"linux", "darwin"},
                         'needs Clang, wasm-ld, Node and POSIX directory grants')
    def test_directory_listing_and_metadata_groups(self):
        source = ROOT / 'tests/fixtures/wasm-worker-dir.crk'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'tree'
            (root / 'z').mkdir(parents=True)
            (root / 'a').write_bytes(b'abc')
            (root / 'z' / 'b').write_bytes(b'd')
            (root / 'link').symlink_to('z', target_is_directory=True)
            for backend in ('clang', 'direct'):
                with self.subTest(backend=backend):
                    run = self.cli(folder, 'run-wasm-workers', source, '--wasm-backend', backend,
                                   '--read-dir', 'tree')
                    self.assertEqual(run.returncode, 0, run.stderr)
                    report = json.loads(run.stdout)
                    self.assertEqual((report['result'], report['submissions']), (42, 1))
                    self.assertGreater(report['threadId'], 0)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_worker_result_and_scalar_default(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'worker example.crk'
            source.write_text(PROGRAM.replace('return 0', 'return -37'))
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertEqual((row['result'], row['submissions']), (-37, 1))
            self.assertGreater(row['threadId'], 0)
            self.assertNotIn('threadIds', row)
            plain = self.cli(folder, 'build', source.name, '--target', 'wasm', '-o', 'plain')
            self.assertEqual(plain.returncode, 0, plain.stderr)
            module = (Path(folder) / 'plain/module.wasm').read_bytes()
            self.assertNotIn(b'start_worker', module)
            self.assertNotIn(b'run_peer', module)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_runtime_sequential_executor_finishes_each_task_at_spawn(self):
        source = ROOT / 'tests' / 'fixtures' / 'task-runtime-sequential.crk'
        with tempfile.TemporaryDirectory() as folder:
            for backend in ('clang', 'direct'):
                for workers in (1, 2, 8):
                    with self.subTest(backend=backend, workers=workers):
                        result = self.cli(folder, 'run-wasm-workers', source, '--wasm-backend', backend,
                                          '--workers', str(workers))
                        self.assertEqual(result.returncode, 0, result.stderr)
                        row = json.loads(result.stdout)
                        self.assertEqual((row['result'], row['submissions']), (6, 2))
                        if workers > 1:
                            self.assertEqual(row['threadIds'], [row['threadId']])

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_atomic_cells_shared_between_caller_and_three_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            result = self.cli(folder, 'run-wasm-workers', ATOMIC, '--workers', '3')
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertEqual((row['result'], row['submissions']), (0, 8))
            self.assertEqual(len(set(row['threadIds'])), 3)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_record_messages_and_receipts_on_two_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            result = self.cli(folder, 'run-wasm-workers', RECORDS, '--workers', '2')
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertEqual((row['result'], row['submissions']), (0, 16))
            self.assertEqual(len(set(row['threadIds'])), 2)

    def test_records_do_not_hide_unsupported_field_types(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'invalid.crk'
            source.write_text(RECORDS.read_text().replace('ticket: u32 }', 'ticket: u32, nested: Message }')
                              .replace('Receipt { value, ticket }', 'Receipt { value, ticket, nested: Message { value: 0, negate: false } }'))
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('unsupported task program type Receipt', result.stderr)

    def test_shared_cells_require_atomic_lowering(self):
        from crank_lang.backends.c import wasm_tasks
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(ATOMIC, target='wasm')
        self.assertEqual(diagnostics, [])
        with tempfile.TemporaryDirectory() as folder, patch.object(wasm_tasks.CBackend, 'atomic_body', return_value=None):
            with self.assertRaisesRegex(ValueError, 'no shared atomic lowering'):
                wasm_tasks.build(checker, Path(folder))

    def test_shared_cells_still_require_valid_orderings(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'invalid.crk'
            source.write_text(ATOMIC.read_text().replace('atomic.MemoryOrder.relaxed', 'atomic.MemoryOrder.acquire'))
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertEqual(result.returncode, 1)
            self.assertIn('E763', result.stderr)

    def test_bad_worker_count_rejected_before_compilation(self):
        with tempfile.TemporaryDirectory() as folder:
            for count in ('0', '9', '-1', '1.5'):
                result = self.cli(folder, 'run-wasm-workers', 'missing.crk', '--workers', count)
                self.assertEqual(result.returncode, 2)
                self.assertIn('--workers', result.stderr)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_wide_group_reuses_distinct_stacks_and_handles_partial_capacity(self):
        with tempfile.TemporaryDirectory() as folder:
            for count in (3, 8):
                with self.subTest(count=count):
                    result = self.cli(folder, 'run-wasm-workers', WIDE, '--workers', str(count))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    row = json.loads(result.stdout)
                    self.assertEqual((row['result'], row['submissions']), (0, 32))
                    self.assertEqual(len(row['threadIds']), count)
                    self.assertEqual(len(set(row['threadIds'])), count)
                    self.assertEqual(row['threadId'], row['threadIds'][0])
                    self.assertGreater(min(row['threadIds']), 0)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_last_slot_trap_aborts_the_whole_group(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'last.crk'
            # The caller receives step 1. Worker eight receives step 2.
            program.write_text(WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 2)'))
            result = self.cli(folder, 'run-wasm-workers', program.name, '--workers', '8')
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('Wasm worker trapped in task group 1', result.stderr)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_two_workers_reuse_borrowed_frames_and_skip_pairs(self):
        # Four triples, one pair, another four triples and a final pair.
        # The second worker skips generations 5 and 10. check() verifies
        # both joined values and the exact mutated ranges on each call.
        pair = PROGRAM.split('fn main(')[0]
        source = TRIPLE.read_text().split('fn main(')[0] + pair + """
fn main(host: Host) -> i32 {
    for i in 0..2 {
        if check(task.parallel(host)) != 0 { return 1 }
        let total = compute(task.parallel(host), 17) catch return 2
        if total != 289 { return 3 }
    }
    return 0
}
"""
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'mixed.crk'
            program.write_text(source)
            result = self.cli(folder, 'run-wasm-workers', program.name, '--workers', '2')
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertEqual((row['result'], row['submissions']), (0, 10))
            self.assertEqual(len(row['threadIds']), 2)
            first, second = row['threadIds']
            self.assertEqual(row['threadId'], first)
            self.assertNotEqual(first, second)
            self.assertGreater(min(first, second), 0)

            # A limit of two workers does not create an idle second peer.
            program.write_text(PROGRAM)
            pair = self.cli(folder, 'run-wasm-workers', program.name, '--workers', '2')
            self.assertEqual(pair.returncode, 0, pair.stderr)
            row = json.loads(pair.stdout)
            self.assertEqual((row['result'], row['submissions']), (0, 1))
            self.assertEqual(row['threadIds'], [row['threadId']])

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_either_peer_can_trap_without_publishing_a_result(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'trap.crk'
            # The right and middle frames receive 12 and 11 respectively.
            for rounds in (11, 12):
                with self.subTest(rounds=rounds):
                    program.write_text(TRIPLE.read_text().replace(
                        'return part[0] + part[1]', f'return part[0] / (rounds % {rounds})'))
                    result = self.cli(folder, 'run-wasm-workers', program.name, '--workers', '2')
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, '')
                    self.assertIn('Wasm worker trapped in task group 1', result.stderr)
                    self.assertNotIn('Traceback', result.stderr)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_owner_trap_retires_both_pending_tickets(self):
        self.check_owner_trap(2, TRIPLE.read_text().replace(
            'return part[0] + part[1]', 'return part[0] / (rounds % 10)'))

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_owner_trap_retires_eight_pending_tickets(self):
        self.check_owner_trap(8, WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 1)'))

    def check_owner_trap(self, workers, source):
        from crank_lang.backends.c import wasm_tasks
        from crank_lang.frontend.modules import compile_path

        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'owner.crk'
            program.write_text(source)
            _, checker, diagnostics, _ = compile_path(program, target='wasm')
            self.assertEqual(diagnostics, [])
            wasm_tasks.build(checker, Path(folder), workers=workers)
            # Delay all real workers' deliveries until the owner abandons
            # its frame. No ticket may still be claimable on teardown.
            harness = Path(folder) / 'hold.mjs'
            harness.write_text("""
import assert from 'node:assert/strict';
import {Worker} from 'node:worker_threads';
const {execute, load} = await import(process.argv[2]);
const module = load('.', 'threaded');
const workers = Number(process.argv[3]);
let memory;
WebAssembly.Memory = class extends WebAssembly.Memory {
    constructor(layout) { super(layout); memory = this; }
};
const held = [], peers = [];
const send = Worker.prototype.postMessage;
Worker.prototype.postMessage = function(message, ...rest) {
    if (message.ticket) { held.push(message.ticket); peers.push(this); }
    else send.call(this, message, ...rest);
};
await assert.rejects(execute(module, true, 7), /worker count differs/);
await assert.rejects(execute(module, true, workers), WebAssembly.RuntimeError);
assert(peers.every(worker => worker.threadId === -1));
assert.equal(held.length, workers);
const words = new Uint32Array(memory.buffer, 65536, workers);
const cancelled = (1 << 16) | 3;
assert.deepEqual([...words], Array(workers).fill(cancelled));
const late = new WebAssembly.Instance(module, {env: {memory, start_worker() {assert.fail();}}});
for (const [slot, ticket] of held.entries()) {
    assert.equal(late.exports.run_peer_at(slot, ticket), 0);
    assert.equal(late.exports.cancel_peer_at(slot, ticket), 0);
}
assert.equal(late.exports.run_peer(held[0]), 0);
assert.equal(late.exports.run_peer_second(held[1]), 0);
""")
            host = ROOT / 'runtime/js/wasm-tasks.mjs'
            subprocess.run(['node', harness, host.as_uri(), str(workers)], cwd=folder, check=True, timeout=30)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_peer_trap_wakes_join_and_identifies_failing_group(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'peer.crk'
            # The first pair succeeds. In the next pair only the peer sees
            # limit == 18. No result or completion report may escape.
            program = PROGRAM.replace('return sum', 'return 120 / (18 - limit)', 1)
            program = program.replace('let result =', 'let warmup = compute(task.parallel(host), 14) catch return 1\n'
                                                      '    let result =')
            source.write_text(program)
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('Wasm worker trapped in task group 2', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_invocation_timeout_discards_result_and_next_run_is_fresh(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'timed.crk'
            source.write_text(PROGRAM)
            result = self.cli(folder, 'run-wasm-workers', source.name, '--timeout-ms', '1')
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('Wasm worker invocation exceeded 1 ms', result.stderr)
            fresh = self.cli(folder, 'run-wasm-workers', source.name, '--timeout-ms', '30000')
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertEqual(json.loads(fresh.stdout)['result'], 0)

    @unittest.skipUnless(TOOLCHAIN and sys.platform in ('linux', 'darwin'), 'needs Clang, Node and POSIX file grants')
    def test_read_group_runs_on_caller_and_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'left').write_bytes(b'Ax')
            (root / 'right').write_bytes(b'yB')
            # Hold each Wasm read import until the other thread enters its
            # read. Both then call the original host read on their own FD.
            gate = root / 'read-gate.cjs'
            gate.write_text("""
const fs = require('node:fs');
const {syncBuiltinESMExports} = require('node:module');
const {isMainThread, getEnvironmentData, setEnvironmentData} = require('node:worker_threads');
if (isMainThread) setEnvironmentData('read gate', new SharedArrayBuffer(4));
const arrived = new Int32Array(getEnvironmentData('read gate'));
const read = fs.readSync;
fs.readSync = function(fd, buffer, ...args) {
    if (buffer?.buffer instanceof SharedArrayBuffer) {
        Atomics.add(arrived, 0, 1);
        Atomics.notify(arrived, 0);
        if (Atomics.wait(arrived, 0, 1, 20000) === 'timed-out')
            throw new Error('the other read did not run concurrently');
    }
    return read.call(this, fd, buffer, ...args);
};
syncBuiltinESMExports();
""")
            run = self.cli(folder, 'run-wasm-workers', READS, '--read-file', 'left', '--read-file', 'right',
                           env={**os.environ, 'NODE_OPTIONS': '--require "./read-gate.cjs"'})
            self.assertEqual(run.returncode, 0, run.stderr)
            row = json.loads(run.stdout)
            self.assertEqual((row['result'], row['submissions']), (131, 1))
            self.assertGreater(row['threadId'], 0)
            self.assertEqual(row['fileReadsByLane'], [1, 1])

            (root / 'right').unlink()
            (root / 'right').hardlink_to(root / 'left')
            duplicate = self.cli(folder, 'run-wasm-workers', READS, '--read-file', 'left', '--read-file', 'right')
            self.assertEqual(duplicate.returncode, 1)
            self.assertIn('duplicate --read-file identity', duplicate.stderr)
            self.assertEqual(duplicate.stdout, '')

            ungranted = self.cli(folder, 'run-wasm-workers', READS, '--read-file', 'left')
            self.assertEqual(ungranted.returncode, 1)
            self.assertIn('no parallel group executed', ungranted.stderr)
            self.assertEqual(ungranted.stdout, '')

    @unittest.skipUnless(shutil.which('node') and sys.platform in ('linux', 'darwin'),
                         'needs Node and POSIX file grants')
    def test_direct_worker_accepts_read_grants(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'left').write_bytes(b'Ax')
            (root / 'right').write_bytes(b'yB')
            run = self.cli(folder, 'run-wasm-workers', READS, '--wasm-backend', 'direct',
                           '--read-file', 'left', '--read-file', 'right')
            self.assertEqual(run.returncode, 0, run.stderr)
            row = json.loads(run.stdout)
            self.assertEqual((row['result'], row['submissions']), (131, 1))

    @unittest.skipUnless(TOOLCHAIN and sys.platform in ('linux', 'darwin'), 'needs Clang, Node and POSIX file grants')
    def test_read_group_refuses_unsupported_modes_and_loans(self):
        with tempfile.TemporaryDirectory() as folder:
            no_grant = self.cli(folder, 'run-wasm-workers', READS)
            self.assertEqual(no_grant.returncode, 1)
            self.assertIn('unsupported host effects: anywhere, files', no_grant.stderr)

            source = Path(folder) / 'invalid.crk'
            source.write_text(READS.read_text().replace('mut right, mut b', 'mut right, mut a'))
            alias = self.cli(folder, 'run-wasm-workers', source, '--read-file', 'left')
            self.assertEqual(alias.returncode, 1)
            self.assertIn('E172', alias.stderr)

            source.write_text(READS.read_text().replace('task.Policy.join_all', 'task.Policy.fail_fast'))
            policy = self.cli(folder, 'run-wasm-workers', source, '--read-file', 'left')
            self.assertEqual(policy.returncode, 1)
            self.assertIn('E311', policy.stderr)

            source.write_text(READS.read_text().replace('mut right, mut b, 1)\n',
                                                       'mut right, mut b, 1)\n        let count = try task.join(move second)\n'))
            explicit = self.cli(folder, 'run-wasm-workers', source, '--read-file', 'left')
            self.assertEqual(explicit.returncode, 1)
            self.assertIn('complete parallel join_all scope', explicit.stderr)

    def test_bad_deadline_rejected_before_build(self):
        from crank_lang.backends.c import wasm_tasks
        with patch.object(wasm_tasks, 'build') as build:
            for ms in (-1, 0, 30001):
                with self.assertRaisesRegex(ValueError, '--timeout-ms'):
                    wasm_tasks.run(object(), timeout_ms=ms)
            build.assert_not_called()

    def test_refuse_io_and_invalid_source(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'bad.crk'
            for change, reason in [('print(123)', 'unsupported host effects: output'),
                                   ('return unknown_value', 'E101')]:
                source.write_text(PROGRAM.replace('return 0', change + '\n    return 0'))
                result = self.cli(folder, 'run-wasm-workers', source.name)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertIn(reason, result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_failed_launch_has_no_scalar_retry(self):
        from crank_lang.backends.c import wasm_tasks
        with patch.object(wasm_tasks, 'build') as build, \
                patch.object(wasm_tasks, 'command', side_effect=ValueError('lost worker report')) as launch:
            with self.assertRaisesRegex(ValueError, 'lost worker report'):
                wasm_tasks.run(object())
            build.assert_called_once()
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0], 'node')
