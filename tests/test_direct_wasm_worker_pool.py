"""Opt-in Direct task_scope lowering and host lifecycle, including real Node workers."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import wasm_tasks
from crank_lang.backends.direct_wasm import wasm_worker_pool
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_worker_pool import TaskEmitter
from crank_lang.backends.shared.resource_profile import verify_wasm_memory
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.checks.wasm_thread_probe import direct_pool
from tools.checks.wasm_thread_probe.test_program import MULTI, PROGRAM
from tools.profiling import wasm_instruction_profile as profile


HERE = Path(direct_pool.__file__).parent
WIDE = HERE / 'spawn_nine.crk'
RECURSIVE = HERE / 'spawn_recursive.crk'
RECORDS = HERE / 'spawn_records.crk'
ATOMIC = HERE / 'spawn_atomic.crk'
FLOAT = HERE / 'spawn_float.crk'
NODE = shutil.which('node')
CLANG = all(shutil.which(name) for name in ('clang', 'wasm-ld'))


def checker(path):
    _, checked, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError(diagnostics)
    checked.include_tests = False
    return checked


class DirectTaskValidation(unittest.TestCase):
    def test_worker_artifacts_stay_out_of_scalar_paths(self):
        for invalid in [True, -1, 0, 9, 1.5]:
            with self.subTest(workers=invalid), self.assertRaisesRegex(ValueError, '1 to 8'):
                direct_pool.build(WIDE, invalid)
        shared = direct_pool.build(WIDE, 8)
        with self.assertRaisesRegex(ValueError, 'imported memory'):
            verify_wasm_memory(shared, 9)
        with self.assertRaisesRegex(ValueError, 'Unsupported Wasm opcode 0xfe'):
            profile.instrument(shared)
        plain, _ = DirectWasmBackend(checker(WIDE)).generate()
        for name in (b'begin_group', b'join_group', b'run_peer', b'claim_stack', b'atomics'):
            self.assertIn(name, shared)
            self.assertNotIn(name, plain)

    def test_reserve_only_reachable_peer_pages(self):
        for source, expected in [(HERE / 'spawn_pair.crk', 1), (RECORDS, 2), (WIDE, 8)]:
            with self.subTest(source=source):
                binary, slots = wasm_worker_pool.build(checker(source), workers=8)
                self.assertEqual(slots, expected)
                self.assertEqual(binary, direct_pool.build(source, expected))

    def test_repeat_emission_preserves_unreachable_task_functions(self):
        source = MULTI.split('fn check(')[0] + '''
fn main(host: Host) -> i32 { return weighted(task.parallel(host), 2) catch -1 }
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'repeat.crk'
            path.write_text(source)
            ir = lower(checker(path))
            functions, task_functions = dict(ir.functions), set(ir.task_functions)
            self.assertIn('compute', task_functions)
            first = wasm_worker_pool.build(ir, io=True)
            self.assertEqual(wasm_worker_pool.build(ir, io=True), first)
            self.assertEqual(ir.functions, functions)
            self.assertEqual(ir.task_functions, task_functions)
            self.assertFalse(hasattr(ir, 'include_tests'))

    def test_failed_or_silent_launch_is_terminal(self):
        for code, reason in [(1, 'lost worker'), (0, 'missing Direct Wasm worker report')]:
            result = subprocess.CompletedProcess(['node'], code, '', 'lost worker')
            with self.subTest(code=code), patch.object(subprocess, 'run', return_value=result) as launch:
                with self.assertRaisesRegex(ValueError, reason):
                    wasm_worker_pool.run(checker(WIDE), workers=2)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0][0], 'node')

    def test_shared_refs_never_fall_back_to_scalar_atomic_bodies(self):
        with patch.object(TaskEmitter, 'atomic_body', return_value=None):
            with self.assertRaisesRegex(ValueError, 'no shared atomic lowering'):
                direct_pool.build(ATOMIC, 3)

    def test_refusals_before_any_worker_is_started(self):
        capability = 'import "core:host"\n' + (PROGRAM.split('test "')[0]
            .replace('host', 'system')
            .replace('limit: i32)', 'limit: i32, files: ref host.DirectoryAccess)')
            .replace('n: i32)', 'n: i32, files: ref host.DirectoryAccess)')
            .replace('tally(n)', 'tally(n, files)').replace('tally(n + 1)', 'tally(n + 1, files)')
            .replace('system), 17)', 'system), 17, system.files)'))
        cases = [
            (capability, 'unsupported worker host capability'),
            (PROGRAM.replace('return sum', 'effect(limit) return sum', 1)
             + '\nfn effect(n: i32) { if n > 100 { print(n) } }', 'unsupported host effects: output'),
            (PROGRAM.replace('return compute', 'print("effect") return compute'), 'host effects'),
            (PROGRAM.replace('return sum', 'mut heap = system_allocator() return sum', 1),
             'compute-only worker forbids allocate.*system_allocator'),
            (MULTI.replace('scaled(n, 3)', 'nested(executor, n)') +
             '\nfn nested(ex: task.Executor, n: i32) -> i32 { return compute(ex, n) catch -1 }', 'nested task groups'),
            (RECORDS.read_text().replace('ticket: u32 }', 'ticket: u32, nested: Message }')
             .replace('Receipt { value, ticket }', 'Receipt { value, ticket, nested: Message { value: 0, negate: false } }'), 'unsupported task program type'),
            (PROGRAM.replace('task.parallel(host)', 'task.sequential()'), 'task.parallel'),
            (PROGRAM.replace('let second = try spawn group, tally(n + 1)', 'let second = tally(n + 1)')
             .replace('try task.join(move second)', 'second'), 'at least two'),
            (PROGRAM.replace('return sum', 'let a = [8192]u64 { repeat 0 } return sum + a[limit as usize] as i32', 1),
             'exceeds one stack'),
        ]
        for source, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'invalid.crk'
                path.write_text(source)
                with patch.object(subprocess, 'run') as launch, self.assertRaisesRegex(ValueError, reason):
                    direct_pool.run(path, 2)
                launch.assert_not_called()


@unittest.skipUnless(NODE, 'requires Node')
class DirectTaskRuns(unittest.TestCase):
    def run_group(self, source, workers, groups, active, expected=0):
        result = json.loads(direct_pool.run(source, workers))
        self.assertEqual((result['result'], result['submissions']), (expected, groups))
        ids = result.get('threadIds', [result['threadId']])
        self.assertEqual(len(ids), active)
        self.assertEqual(len(set(ids)), active)
        self.assertGreater(min(ids), 0)

    def test_direct_and_scalar_groups(self):
        for path, groups, width in [(WIDE, 32, 9), (RECURSIVE, 32, 9), (RECORDS, 16, 3), (ATOMIC, 8, 4), (FLOAT, 8, 9)]:
            with self.subTest(path=path.name), tempfile.TemporaryDirectory() as folder:
                plain, _ = DirectWasmBackend(checker(path)).generate()
                binary = Path(folder) / 'plain.wasm'
                binary.write_bytes(plain)
                scalar = subprocess.run([NODE, '-e', '''
const guest = new WebAssembly.Module(require('node:fs').readFileSync(process.argv[1]));
console.log(new WebAssembly.Instance(guest).exports.uni_run());
''', binary], check=True, capture_output=True, text=True, timeout=60)
                self.assertEqual(int(scalar.stdout), 0)
                for workers in (1, 2, 8):
                    with self.subTest(workers=workers):
                        self.run_group(path, workers, groups, min(workers, width - 1))

    @unittest.skipUnless(CLANG, 'requires Clang and wasm-ld')
    def test_clang_group_parity(self):
        # The same source fixtures are checked against zero on Direct and
        # scalar Wasm above. Clang's bounded runner excludes recursion.
        for workers in (1, 2, 8):
            for source, groups in [(WIDE, 32), (RECORDS, 16), (ATOMIC, 8), (FLOAT, 8)]:
                with self.subTest(workers=workers, source=source.name):
                    report = json.loads(wasm_tasks.run(checker(source), workers=workers))
                    self.assertEqual((report['result'], report['submissions']), (0, groups))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'recursive calls'):
                wasm_tasks.build(checker(RECURSIVE), Path(folder))

    @unittest.skipUnless(CLANG, 'requires Clang and wasm-ld')
    def test_peer_trap_parity_at_one_two_and_eight_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'peer.crk'
            # The last task always runs on worker one and has already
            # mutated its disjoint slice by the time the division traps.
            path.write_text(WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 9)'))
            for workers in (1, 2, 8):
                for backend in (wasm_tasks, wasm_worker_pool):
                    with self.subTest(workers=workers, backend=backend.__name__):
                        with self.assertRaisesRegex(ValueError, 'worker trapped in task group 1'):
                            backend.run(checker(path), workers=workers)

    @unittest.skipUnless(CLANG, 'requires Clang and wasm-ld')
    def test_float_special_values_and_invalid_cast_on_peer(self):
        source = """fn classify(zero: f32, divisor: f64) -> i32 {
    mut inf: f32 = 0.0
    for i in 0..32 { inf += 1.0 / zero }
    let nan = divisor / divisor
    if inf >= 0.0 or nan == nan { return 1 }
    return 0
}

fn pair(executor: task.Executor) -> task.Error!i32 {
    let negative: f32 = -0.0
    let minus: f64 = -0.0
    mut result = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let a = try spawn group, classify(negative, 0.0)
        let b = try spawn group, classify(negative, minus)
        result = try task.join(move a) + try task.join(move b)
    }
    return result
}

fn main(host: Host) -> i32 { return pair(task.parallel(host)) catch 3 }
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'special.crk'
            for backend in (wasm_tasks, wasm_worker_pool):
                with self.subTest(backend=backend.__name__):
                    path.write_text(source)
                    report = json.loads(backend.run(checker(path), workers=1))
                    self.assertEqual((report['result'], report['submissions']), (0, 1))
                    path.write_text(source.replace('    return 0', '    if 1.0 / divisor < 0.0 { return nan as i32 }\n    return 0'))
                    with self.assertRaisesRegex(ValueError, 'worker trapped in task group 1'):
                        backend.run(checker(path), workers=1)

    def test_live_caller_and_eight_workers_meet_before_any_returns(self):
        # A caller-only execution of even one peer would deadlock. A lost
        # or repeated atomic increment also fails the result or deadline.
        source = '''import "base:atomic"

fn arrive(ready: ref atomic.AtomicCell(u32)) -> u32 {
    let order = atomic.wrapping_add(ready, 1, atomic.MemoryOrder.relaxed)
    while atomic.load(ready, atomic.MemoryOrder.relaxed) < 9 {}
    return order
}

fn meet(executor: task.Executor) -> task.Error!i32 {
    let ready = atomic.cell(u32, 0)
    mut total: u32 = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
'''
        for i in range(9):
            source += f'        let h{i} = try spawn group, arrive(ready)\n'
        for i in range(9):
            source += f'        total += try task.join(move h{i})\n'
        source += '''    }
    if atomic.load(ready, atomic.MemoryOrder.relaxed) != 9 { return -2 }
    return total as i32
}
fn main(host: Host) -> i32 { return meet(task.parallel(host)) catch -1 }
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'meet.crk'
            path.write_text(source)
            self.run_group(path, 8, 1, 8, 36)
            if CLANG:
                report = json.loads(wasm_tasks.run(checker(path), workers=8))
                self.assertEqual((report['result'], report['submissions']), (36, 1))

    def test_caller_and_single_peer_can_each_drain_the_shared_queue(self):
        # Pin the first task on one participant until the other has run
        # its own task and both surplus tasks. Reverse roles every round.
        source = """import "base:atomic"

fn arrive(ready: ref atomic.AtomicCell(u32), hold: bool) -> u32 {
    if hold {
        while atomic.load(ready, atomic.MemoryOrder.relaxed) < 3 {}
    }
    return atomic.wrapping_add(ready, 1, atomic.MemoryOrder.relaxed)
}

fn meet(executor: task.Executor, caller: bool) -> task.Error!i32 {
    let ready = atomic.cell(u32, 0)
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let a = try spawn group, arrive(ready, caller)
        let b = try spawn group, arrive(ready, false)
        let c = try spawn group, arrive(ready, false)
        let d = try spawn group, arrive(ready, !caller)
        let first = try task.join(move a)
        let second = try task.join(move b)
        let third = try task.join(move c)
        let last = try task.join(move d)
        assert_equal(first + last, 3)
        assert_equal(second, 1)
        assert_equal(third, 2)
        if caller { assert_equal(first, 3) }
        assert_equal(atomic.load(ready, atomic.MemoryOrder.relaxed), 4)
    }
    return 0
}

fn main(host: Host) -> i32 {
    for round in 0..64 {
        let result = meet(task.parallel(host), round % 2 == 0) catch return 4
        if result != 0 { return result }
    }
    return 0
}
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'shared.crk'
            path.write_text(source)
            self.run_group(path, 1, 64, 1)
            # Round zero holds the caller until the peer increments ready
            # on its second queued task. A trap there must fail the ticket.
            path.write_text(source.replace('return atomic.wrapping_add(ready, 1, atomic.MemoryOrder.relaxed)',
                                           'let old = atomic.wrapping_add(ready, 1, atomic.MemoryOrder.relaxed)\n'
                                           '    return old / (old ^ 2)'))
            with self.assertRaisesRegex(ValueError, 'worker trapped in task group 1'):
                direct_pool.run(path, 1)

    def test_reuse_distinct_thunks_and_runtime_sequential_executor(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'mixed.crk'
            path.write_text(MULTI.replace('return check(task.parallel(host))',
                                          'if (check(task.sequential()) catch -1) != 703 { return -2 } '
                                          'return check(task.parallel(host))'))
            self.run_group(path, 2, 3, 2, 703)

    def test_mutable_parameter_caches_and_i64_error_payloads(self):
        source = '''fn add(value: mut i64, rounds: i64) -> task.Error!i64 {
    for k in 0..rounds { value += 1 }
    return value
}
fn update(ex: task.Executor, left: mut i64, right: mut i64) -> task.Error!i32 {
    for i in 0..4 {
        left += 2
        right += 3
        mut total: i64 = 0
        try task_scope group = task.scope(ex, task.Policy.join_all) {
            let a = try spawn group, add(mut left, 5)
            let b = try spawn group, add(mut right, 7)
            total = try task.join(move a) + try task.join(move b)
        }
        if total != left + right { return 1 }
    }
    return 0
}
fn main(host: Host) -> i32 {
    mut left: i64 = 4294967296
    mut right: i64 = 8589934592
    let result = update(task.parallel(host), mut left, mut right) catch return 3
    if left != 4294967324 or right != 8589934632 { return 2 }
    return result
}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'mutable.crk'
            path.write_text(source)
            self.run_group(path, 1, 4, 1)

    def test_caller_peer_and_stack_traps_are_terminal(self):
        cases = [
            (WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 1)'), 'divide by zero'),
            (WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 2)'), 'worker trapped in task group 1'),
            (RECURSIVE.read_text().replace('depth + 2, cancel)', 'depth + 512, cancel)'), 'worker trapped in task group 1'),
        ]
        for source, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'trap.crk'
                path.write_text(source)
                with self.assertRaisesRegex(ValueError, reason):
                    direct_pool.run(path, 8)

    def test_ticket_and_failure_protocol(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            path = output / 'owner.crk'
            path.write_text(WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 1)'))
            (output / 'wide.wasm').write_bytes(direct_pool.build(WIDE, 8))
            (output / 'owner-trap.wasm').write_bytes(direct_pool.build(path, 8))
            path.write_text(WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 2)'))
            (output / 'queued-trap.wasm').write_bytes(direct_pool.build(path, 1))
            path.write_text(WIDE.read_text().replace('return part[0]', 'return part[0] / (step ^ 9)'))
            (output / 'peer-trap.wasm').write_bytes(direct_pool.build(path, 8))
            result = subprocess.run([NODE, HERE / 'direct-pool.test.mjs', folder],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_generation_exhaustion_runs_remaining_groups_once_on_the_caller(self):
        source = MULTI.split('fn check(')[0] + '''
fn main(host: Host) -> i32 {
    mut total = 0
    for i in 0..65537 {
        total += weighted(task.parallel(host), 2) catch return -1
    }
    return total
}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'many.crk'
            path.write_text(source)
            self.run_group(path, 1, 65535, 1, 9 * 65537)

    def test_timeout_covers_busy_caller(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'spin.crk'
            path.write_text(PROGRAM.replace('return sum', 'while limit > 0 {} return sum', 1))
            with self.assertRaisesRegex(ValueError, 'invocation exceeded 1000 ms'):
                direct_pool.run(path, 1, 1000)
