"""A runtime-sized job range and a fixed number of joined claimants."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tools/checks/wasm_thread_probe/spawn_batch.crk'
TEAM = ROOT / 'tests/fixtures/work-team.crk'


# Test-only hooks on the compiler output. The caller yields the first queued
# frame to the worker before running its own frame, so participation does not
# depend on which thread the OS schedules first.
POOL_OBSERVATION = (
    ('static UNI_POOL_WORKER_RESULT uni_pool_worker(void *unused) {',
     'static int refuse_start, startup_attempts, worker_starts, worker_batches;\n'
     'static UNI_POOL_WORKER_RESULT uni_pool_worker(void *unused) {\n'
     '    worker_starts++;'),
    ('    if (!uni_pool.started) {',
     '    if (!uni_pool.started) {\n'
     '        startup_attempts++;'),
    ('CreateThread(0, UNI_WORKER_STACK, uni_pool_worker, 0, UNI_STACK_RESERVATION, 0)',
     '(refuse_start ? 0 : CreateThread(0, UNI_WORKER_STACK, uni_pool_worker, 0, UNI_STACK_RESERVATION, 0))'),
    ('pthread_create(&thread, &guarded, uni_pool_worker, 0)',
     '(refuse_start || pthread_create(&thread, &guarded, uni_pool_worker, 0))'),
    ('pthread_create(&thread, 0, uni_pool_worker, 0)',
     '(refuse_start || pthread_create(&thread, 0, uni_pool_worker, 0))'),
    ('        task->state = 1;\n        UNI_POOL_UNLOCK();\n        uni_run_task(task);',
     '        task->state = 1;\n'
     '        UNI_POOL_WAKE_ALL(done);\n'
     '        UNI_POOL_UNLOCK();\n'
     '        uni_run_task(task);'),
    ('    UNI_POOL_UNLOCK();\n    uni_run_task(tasks[0]);',
     '    if (queued) {\n'
     '        while (!tasks[1]->state) UNI_POOL_WAIT(done);\n'
     '        worker_batches++;\n'
     '    }\n'
     '    UNI_POOL_UNLOCK();\n'
     '    uni_run_task(tasks[0]);'),
    ('int main(void) { UNI_WATCH_MAIN(0);', 'static int run_guest(void) { UNI_WATCH_MAIN(0);'),
)

# Hold the worker inside its first nonempty claim until the caller has
# cancelled admission and returned. Both still have to account for their
# chunks. Check completion before the next submission can enter the queue.
CANCEL_BARRIER = r"""
    if (hold_claim) {
        UNI_POOL_LOCK();
        if (uni_running->index == 1) {
            worker_claims++;
            UNI_POOL_WAKE_ALL(done);
            while (!caller_returned) UNI_POOL_WAIT(done);
        } else {
            while (!worker_claims) UNI_POOL_WAIT(done);
        }
        UNI_POOL_UNLOCK();
    }
"""

DRAIN_OBSERVATION = (
    ('static int refuse_start,',
     'static int hold_claim, worker_claims, caller_returned, worker_done, drained_before_reuse;\n'
     'static int refuse_start,'),
    ('    uni_run_task(tasks[0]);',
     '    uni_run_task(tasks[0]);\n'
     '    UNI_POOL_LOCK();\n'
     '    caller_returned = 1;\n'
     '    UNI_POOL_WAKE_ALL(done);\n'
     '    UNI_POOL_UNLOCK();'),
    ('        task->state = 2;',
     '        if (caller_returned && worker_claims) worker_done++;\n'
     '        task->state = 2;'),
    ('    unsigned start = uni_pool.head + uni_pool.count;',
     '    if (worker_batches == 1) drained_before_reuse = worker_done == 1 && !uni_pool.count;\n'
     '    unsigned start = uni_pool.head + uni_pool.count;'),
)

POOL_CHECK = r"""
int main(int argc, char **argv) {
    refuse_start = argc == 2 && !strcmp(argv[1], "refuse-workers");
    hold_claim = argc == 2 && !strcmp(argv[1], "hold-claim");
    int result = run_guest();
    if (result) return result;
    UNI_POOL_LOCK();
    int observed = refuse_start
        ? worker_starts == 0 && worker_batches == 0 && uni_pool.started < 0
        : worker_starts == 1 && worker_batches == EXPECTED_BATCHES && uni_pool.started > 0;
    if (hold_claim && (worker_claims != 1 || !drained_before_reuse || worker_done != EXPECTED_BATCHES)) {
        fprintf(stderr, "worker claims=%d drained before reuse=%d completed=%d\n",
                worker_claims, drained_before_reuse, worker_done);
        observed = 0;
    }
    int drained = uni_pool.count == 0 && !uni_running;
    for (unsigned i = 0; i < UNI_TASK_QUEUE; i++) drained &= !uni_pool.queue[i];
    UNI_POOL_UNLOCK();
    if (!observed || !drained || startup_attempts != 1) {
        fprintf(stderr, "starts=%d workers=%d batches=%d drained=%d\n",
                startup_attempts, worker_starts, worker_batches, drained);
        return 99;
    }
    return 0;
}
"""


# Count calls from emitted C, excluding any allocations the C library makes
# internally. The existing pool startup hook traces the thread-start path.
UNUSED_HEAP_OBSERVATION = r"""
#include <stdlib.h>
#ifdef _WIN32
#include <malloc.h>
#endif
static int heap_calls;
static void *observe_malloc(size_t size) {
    ++heap_calls;
    return malloc(size);
}
static void *observe_realloc(void *ptr, size_t size) {
    ++heap_calls;
    return realloc(ptr, size);
}
#define malloc observe_malloc
#define realloc observe_realloc
"""

UNUSED_TEAM_CHECK = r"""
int main(void) {
    int result = run_guest();
    if (result != 7 || startup_attempts || worker_starts || heap_calls ||
        uni_pool.started || uni_pool.count) {
        fprintf(stderr, "result=%d startup=%d workers=%d heap=%d pool=%d queue=%u\n",
                result, startup_attempts, worker_starts, heap_calls, uni_pool.started, uni_pool.count);
        return 99;
    }
    /* Exercise the same allocation paths outside the measured guest run. */
    void *block = uni_allocate(32);
    if (!block) return 98;
    void *grown = uni_resize(block, 64);
    if (!grown) { uni_release(block); return 98; }
    uni_release(grown);
    return heap_calls == 2 ? 0 : 97;
}
"""


class WorkBatchTests(unittest.TestCase):
    def cli(self, cwd, *args):
        return subprocess.run([sys.executable, ROOT / 'crank', *args], cwd=cwd,
                              capture_output=True, text=True, timeout=120)

    def test_clang_worker_emits_only_reachable_task_thunks(self):
        from crank_lang.backends.c.wasm_tasks import WasmTaskBackend, validate
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(TEAM, target='wasm')
        self.assertEqual(diagnostics, [])
        checker.include_tests = False
        backend = WasmTaskBackend(checker)
        self.assertIn('ordered', backend.program.task_functions)
        self.assertNotIn('ordered', backend.ir.functions)
        sites = validate(backend.ir, cancellation=True, effect_ir=backend.program)
        self.assertEqual(sites, {2: 2})
        source, _ = backend.generate()
        self.assertEqual(source.count('static void uni_task_run_'), 4)

    def unused_team_sources(self):
        main = 'fn main() -> i32 { return 7 }\n'
        dormant = TEAM.read_text(encoding='utf-8')
        self.assertEqual(dormant.count('fn main(host: Host)'), 1)
        dormant = dormant.replace('fn main(host: Host)', 'fn unreachable_team(host: Host)')
        return (('plain', main), ('imported', 'import "core:work"\n' + main),
                ('unreachable', dormant + '\n' + main))

    @unittest.skipUnless(shutil.which('clang'), 'needs Clang and its native toolchain')
    def test_unused_team_has_no_native_startup_or_heap_calls(self):
        target = host_target()
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / 'main.crk'
            for variant, program in self.unused_team_sources():
                with self.subTest(variant=variant):
                    entry.write_text(program, encoding='utf-8')
                    out = Path(folder) / variant
                    built = self.cli(folder, 'build', entry, '--release', '--target', 'native',
                                     '--threads', '2', '--native-lto', 'none', '-o', out)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    source = (out / 'module.c').read_text(encoding='utf-8')
                    for before, after in POOL_OBSERVATION:
                        self.assertEqual(source.count(before), 1, before)
                        source = source.replace(before, after)
                    traced = out / 'trace.c'
                    traced.write_text(UNUSED_HEAP_OBSERVATION + source + UNUSED_TEAM_CHECK, encoding='utf-8')
                    exe = out / ('trace-' + target.program_name)
                    command = ['clang', '-std=c11', '-O2', *target.thread_options(2), traced, '-o', exe,
                               *target.link_options(), *target.math_library()]
                    subprocess.run(command, cwd=folder, check=True, timeout=60)
                    done = subprocess.run([exe], cwd=folder, capture_output=True, text=True, timeout=20)
                    self.assertEqual(done.returncode, 0, done.stderr)

    def assert_unused_team_wasm(self, backend):
        from crank_lang.backends.shared.resource_profile import _sections, verify_freestanding_wasm

        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / 'main.crk'
            baseline = None
            for variant, program in self.unused_team_sources():
                with self.subTest(backend=backend, variant=variant):
                    entry.write_text(program, encoding='utf-8')
                    out = Path(folder) / variant
                    built = self.cli(folder, 'build', entry, '--release', '--target', 'wasm',
                                     '--wasm-backend', backend, '-o', out)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    binary = (out / 'module.wasm').read_bytes()
                    self.assertEqual(verify_freestanding_wasm(binary), {'imports': 0, 'memory_grow': 0})
                    sections = _sections(binary)
                    # Compare all core sections. Source filenames and debug
                    # metadata can still differ in custom sections.
                    if variant == 'plain':
                        baseline = sections
                    else:
                        self.assertEqual(sections, baseline)

    @unittest.skipUnless(all(shutil.which(name) for name in ('clang', 'wasm-ld')), 'needs Clang Wasm')
    def test_unused_team_preserves_clang_wasm_core_sections(self):
        self.assert_unused_team_wasm('clang')

    def test_unused_team_preserves_direct_wasm_core_sections(self):
        self.assert_unused_team_wasm('direct')

    def test_batch_is_never_copied_out_of_a_borrow(self):
        for body in [
            'fn steal(x: ref work.Batch) -> work.Batch { return move x }',
            'fn steal(x: ref work.Batch) -> [1]work.Batch { return [1]work.Batch { x } }',
            'type Box { job: work.Batch } fn steal(x: ref work.Batch) -> Box { return Box { job: x } }',
            'fn accept(x: work.Batch) {} fn steal(x: ref work.Batch) { accept(x) }',
            'fn reuse(x: work.Batch) -> u32 { let y = move x return work.claimed(ref x) }',
        ]:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'main.crk'
                path.write_text('import "core:work"\n' + body + '\nfn main() {}\n')
                result = self.cli(folder, 'check', path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('E160', result.stderr)

    def test_native_batch_uses_one_group_for_each_dynamic_range(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'out'
            result = self.cli(folder, 'build', PROBE, '--release', '--target', 'native', '--threads', '4', '-o', out)
            self.assertEqual(result.returncode, 0, result.stderr)
            code = ''.join(p.read_text(encoding='utf-8') for p in (out / '.native-cache').glob('*.c'))
            self.assertEqual(re.findall(r'uni_task_group\(u_task_group_\d+, (\d+),', code), ['9'])
            self.assertIn('__atomic_compare_exchange_n', code)
            for _ in range(4):
                subprocess.run([out / host_target().program_name], timeout=30, check=True)

    def assert_native_pool(self, fixture, groups):
        target = host_target()
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'out'
            result = self.cli(folder, 'build', fixture, '--release', '--target', 'native',
                              '--threads', '2', '--native-lto', 'none', '-o', out)
            self.assertEqual(result.returncode, 0, result.stderr)
            source = (out / 'module.c').read_text(encoding='utf-8')
            for before, after in POOL_OBSERVATION + DRAIN_OBSERVATION:
                self.assertEqual(source.count(before), 1, before)
                source = source.replace(before, after)
            source, sites = re.subn(r'(?m)^.* = u_function_core_work_cancel_[0-9a-f]+\(.*$',
                                    lambda m: CANCEL_BARRIER + m[0], source)
            self.assertEqual(sites, 1)
            traced = Path(folder) / 'trace.c'
            traced.write_text(f'#define EXPECTED_BATCHES {groups}\n' + source + POOL_CHECK, encoding='utf-8')
            exe = Path(folder) / target.program_name
            command = ['clang', '-std=c11', '-O2', *target.thread_options(2), traced, '-o', exe,
                       *target.link_options(), *target.math_library()]
            subprocess.run(command, cwd=folder, check=True, timeout=60)
            for args in ([], ['refuse-workers'], ['hold-claim']):
                with self.subTest(args=args):
                    done = subprocess.run([exe, *args], cwd=folder, capture_output=True, text=True, timeout=20)
                    self.assertEqual(done.returncode, 0, done.stderr)

    @unittest.skipUnless(shutil.which('clang'), 'needs Clang and its native toolchain')
    def test_native_pool_participates_drains_and_reuses_or_falls_back(self):
        self.assert_native_pool(TEAM, 2)

    @unittest.skipUnless(all(shutil.which(name) for name in ('clang', 'wasm-ld', 'node')),
                         'needs native Clang, Clang Wasm and Node')
    def test_reused_team_overwrites_cancelled_outputs(self):
        fixture = TEAM.with_name('work-team-reuse.crk')
        with tempfile.TemporaryDirectory() as folder:
            oracle = self.cli(folder, 'test', fixture, '--backend', 'all')
            self.assertEqual(oracle.returncode, 0, oracle.stderr)
            out = Path(folder) / 'out'
            native = self.cli(folder, 'build', fixture, '--release', '--target', 'native',
                              '--threads', '2', '-o', out)
            self.assertEqual(native.returncode, 0, native.stderr)
            subprocess.run([out / host_target().program_name], timeout=30, check=True)
            for backend in ('direct', 'clang'):
                with self.subTest(backend=backend):
                    run = self.cli(folder, 'run-wasm-workers', fixture, '--wasm-backend', backend,
                                   '--workers', '1')
                    self.assertEqual(run.returncode, 0, run.stderr)
                    report = json.loads(run.stdout)
                    self.assertEqual((report['result'], report['submissions']), (0, 2))
                    self.assertGreater(report['threadId'], 0)

    @unittest.skipUnless(shutil.which('node'), 'needs Node')
    def test_direct_worker_split_requires_bundled_views(self):
        fixture = TEAM.with_name('work-team-reuse.crk').read_text(encoding='utf-8')
        source = fixture.replace('import "core:views"', '').replace('views.split_mut', 'split_mut')
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'main.crk'
            program.write_text(source + """
type Split(comptime T: Type) { left: mut []T, right: mut []T }

fn split_mut(comptime T: Type, items: mut []T, middle: usize) -> Split(T) {
    return Split(T) { left: items[0..middle], right: items[middle..] }
}
""", encoding='utf-8')
            run = self.cli(folder, 'run-wasm-workers', program, '--wasm-backend', 'direct', '--workers', '1')
            self.assertNotEqual(run.returncode, 0)
            self.assertIn('unsupported task program type', run.stderr)

    def workers(self, backend):
        with tempfile.TemporaryDirectory() as folder:
            for n in (1, 2, 8):
                with self.subTest(backend=backend, workers=n):
                    result = self.cli(folder, 'run-wasm-workers', PROBE, '--wasm-backend', backend, '--workers', str(n))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    row = json.loads(result.stdout)
                    self.assertEqual((row['result'], row['submissions']), (0, 8))
                    self.assertEqual(len(set(row.get('threadIds', [row['threadId']]))), n)

    @unittest.skipUnless(shutil.which('node'), 'needs Node')
    def test_direct_batches(self):
        self.workers('direct')

    @unittest.skipUnless(all(shutil.which(name) for name in ('clang', 'wasm-ld', 'node')), 'needs Clang Wasm and Node')
    def test_clang_batches(self):
        self.workers('clang')
