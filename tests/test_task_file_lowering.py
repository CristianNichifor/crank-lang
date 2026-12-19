"""Exercise guarded native file reads with real files and generated C."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.modules import compile_path
from crank_lang.semantics.task_report import report
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_BUILD = ROOT / 'benchmarks/paired-file-read/build.py'
FIXTURE = ROOT / 'tests/fixtures/task-file-read-parallel.crk'
BRANCH_FIXTURE = ROOT / 'tests/fixtures/task-file-read-branches.crk'
OFFSETS_FIXTURE = ROOT / 'tests/fixtures/task-file-read-offsets.crk'
RIGHTS_FIXTURE = ROOT / 'tests/fixtures/task-file-read-errors.crk'
OPT_IN = ('import sys; sys.path.insert(0, ' + repr(str(ROOT)) + '); '
          'import crank; from crank_lang.backends.c import backend; '
          'backend.TASK_FILE_PAIR_EXPERIMENT=True; sys.exit(crank.main())')
EXPECTED = '''97 120
98 122
99 121
97 97
98 99
99 98
97 97
98 99
99 98
Error.ReadFailed
0 120
'''
RIGHTS_EXPECTED = '''Error.NoReadRight
0 120
Error.NoReadRight
0 120
'''

# Test-only hooks around the dispatcher and actual read entry points. The caller
# waits for the worker for the first two pairs, so a caller-only implementation
# cannot pass by producing the same bytes. An explicit timeout bounds failure.
TRACE = r'''
#include <assert.h>
static pthread_t trace_caller;
static int trace_pair, trace_active, trace_left, trace_right, trace_reads, trace_worker;
static void trace_start(int left, int right, int executor) {
    assert(executor);
    ++trace_pair;
    trace_active=1;
    trace_caller=pthread_self();
    trace_left=left;
    trace_right=right;
    trace_reads=trace_worker=0;
}
static void trace_read(int file) {
    if (!trace_active) return;
    int order=__atomic_fetch_add(&trace_reads,1,__ATOMIC_RELAXED);
    if (trace_pair<=2) {
        assert(uni_running);
        if (file==trace_left) {
            assert(uni_running->index==0 && pthread_equal(pthread_self(),trace_caller));
            while (!__atomic_load_n(&trace_worker,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        } else {
            assert(file==trace_right && uni_running->index==1);
            assert(!pthread_equal(pthread_self(),trace_caller));
            __atomic_store_n(&trace_worker,1,__ATOMIC_RELEASE);
        }
    } else if (trace_pair<=6) {
        // Separately opened same path and hardlink must remain on the caller.
        assert(!uni_running && pthread_equal(pthread_self(),trace_caller));
        assert(file==(order==0 ? trace_left : trace_right));
    } else {
        // A bad offset in the first task does not prevent the second read.
        assert(file==trace_left || file==trace_right);
    }
}
static void trace_end(void) {
    assert(trace_reads==2);
    trace_active=0;
    assert(trace_pair<=TRACE_PAIRS);
    if (trace_pair==TRACE_PAIRS) fputs("all pairs traced\n",stderr);
}
'''


class TaskFileLoweringTests(unittest.TestCase):
    def prepare(self, folder):
        (folder / 'left').write_bytes(b'abc')
        (folder / 'right').write_bytes(b'xyz')
        (folder / 'alias').hardlink_to(folder / 'left')

    def run_program(self, command, folder, expected, *, traced=False):
        self.prepare(folder)
        result = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected)
        if traced:
            self.assertIn('all pairs traced', result.stderr)

    def generated(self, enabled, fixture=FIXTURE):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', enabled):
            emitter = backend.CBackend(checked(fixture))
            source, _ = emitter.generate()
        self.assertEqual('c_task_file_identity.h' in emitter.runtime_headers, enabled)
        self.assertEqual('uni_task_file_pair(' in source, enabled)
        return source

    def instrument(self, source, pairs):
        source = f"#define TRACE_PAIRS {pairs}\n" + source
        for marker, replacement in (
            ('static int uni_file_read_some(', TRACE + '\nstatic int uni_file_read_some('),
            ('uni_u64 capacity) {\n    int got=uni_file_input(file,',
             'uni_u64 capacity) {\n    trace_read(file);\n    int got=uni_file_input(file,'),
            ('uni_u64 at) {\n    int got=uni_file_input_at(file,',
             'uni_u64 at) {\n    trace_read(file);\n    int got=uni_file_input_at(file,'),
            ('uni_task *pair[2]={first,second};',
             'trace_start(left,right,executor);\n    uni_task *pair[2]={first,second};'),
            ('uni_task_group(pair,2,executor);', 'uni_task_group(pair,2,executor);\n    trace_end();'),
        ):
            self.assertEqual(source.count(marker), 1, marker)
            source = source.replace(marker, replacement)
        return source

    def run_generated(self, source, expected, threads, extra, trace_pairs):
        target = host_target()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            code, binary = folder / 'program.c', folder / target.program_name
            code.write_text(self.instrument(source, trace_pairs) if trace_pairs else source, encoding='utf-8')
            result = subprocess.run(['clang', '-std=c11', *target.thread_options(threads),
                                     *extra, str(code), '-o', str(binary), *target.link_options(),
                                     *target.math_library()], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.run_program([str(binary)], folder, expected, traced=bool(trace_pairs))

    def test_experimental_generated_c(self):
        source = self.generated(True)
        self.generated(False)
        variants = [(0, (), 0), (1, (), 0), (2, ('-DUNI_MEMORY_LIMIT=1048576ULL',), 0),
                    (2, (), 7 if sys.platform in ('linux', 'darwin') else 0)]
        for threads, extra, pairs in variants:
            with self.subTest(threads=threads, extra=extra):
                self.run_generated(source, EXPECTED, threads, ('-O0', *extra), pairs)

    def test_guarded_reads_in_selected_branches(self):
        ir = checked(BRANCH_FIXTURE)
        preview = report(ir, experimental_file_pairs=True)
        self.assertEqual([entry['conditional']['companion'] for entry in preview], ['second', 'first'] * 2)
        self.assertEqual([entry['runs'] for entry in preview], ['caller'] * 4)
        self.generated(False, BRANCH_FIXTURE)
        source = self.generated(True, BRANCH_FIXTURE)
        self.assertEqual(source.count('uni_task_file_pair('), 3)  # helper and one dispatch per arm
        expected = '98 121\n99 120\n97 120\n'
        self.run_generated(source, expected, 2, ('-O2',), 2 if sys.platform in ('linux', 'darwin') else 0)

    def check_loop_pair(self, path, expected):
        ir = checked(path)
        self.assertFalse(any('conditional' in entry for entry in report(ir)))
        preview = report(ir, experimental_file_pairs=True)
        self.assertEqual([entry['conditional']['companion'] for entry in preview], ['second', 'first'])
        ordinary = self.generated(False, path)
        source = self.generated(True, path)
        self.assertEqual(source.count('uni_task_file_pair('), 2)  # helper and one static site
        # The third open uses a hardlink to the first file. Trace requires
        # worker dispatch twice, then source-order caller fallback. The last
        # byte on each iteration checks that read_at left the cursor alone.
        self.run_generated(ordinary, expected, 2, ('-O2',), 0)
        self.run_generated(source, expected, 2, ('-O2',), 3 if sys.platform in ('linux', 'darwin') else 0)

    def test_read_pair_rechecks_held_identity_each_iteration(self):
        self.check_loop_pair(OFFSETS_FIXTURE, '97 122\n120\n98 120\n120\n99 98\n97\n')

    def test_range_rechecks_positions_and_identity_before_each_step(self):
        # The defer around the right handle gives each iteration its own
        # cleanup scope. Use the u64 counter directly as the read_at offset.
        text = OFFSETS_FIXTURE.read_text().replace('let offsets = [3]u64 { 2, 0, 1 }', 'let limit: u64 = 3')
        text = text.replace('for offset in offsets', 'for offset in 0..limit').replace('offset == 1', 'offset == 2')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'range.crk'
            path.write_text(text)
            self.check_loop_pair(path, '97 120\n120\n98 121\n120\n99 99\n97\n')

    def test_private_driver_keeps_capability_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            entry = folder / 'main.crk'
            entry.write_text(FIXTURE.read_text())
            for allowed, denied in (('files', 'threads'), ('threads', 'files')):
                with self.subTest(denied=denied):
                    (folder / 'crank.toml').write_text(f'[permissions]\nproject = ["output","anywhere","{allowed}"]\n')
                    result = subprocess.run([sys.executable, PRIVATE_BUILD, entry, folder / 'out'],
                                            cwd=folder, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f'error[E410]: project uses {denied}', result.stderr)
                    self.assertFalse((folder / 'out').exists())

    def test_private_build_rejects_bad_budgets_and_targets(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE, target='native')
        self.assertFalse(diagnostics)
        with tempfile.TemporaryDirectory() as temp:
            for threads in (True, '2', -1, 2**31):
                with self.subTest(threads=threads), self.assertRaisesRegex(ValueError, 'experimental_file_threads'):
                    backend.build(checker, temp, target='native', experimental_file_threads=threads)
            for options in ({'target': 'both'}, {'target': 'wasm'}, {'target': 'native', 'emit': 'c'},
                            {'target': 'native', 'profile': 'freestanding'}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'hosted native'):
                    backend.build(checker, temp, experimental_file_threads=2, **options)
            self.assertFalse(list(Path(temp).iterdir()))

    def test_private_build_is_scoped_and_falls_back_in_same_cache(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE, target='native')
        self.assertFalse(diagnostics)
        supported = sys.platform in ('linux', 'darwin')
        with tempfile.TemporaryDirectory() as temp, patch.object(backend, 'NATIVE_THREADS', 0):
            output = Path(temp) / 'build'
            for index, options in enumerate(({'experimental_file_threads': 2},
                                             {'experimental_file_threads': 1},
                                             {'experimental_file_threads': 2, 'memory_limit': 1048576},
                                             {}, {'experimental_file_threads': 2})):
                with self.subTest(index=index):
                    backend.build(checker, output, target='native', native_artifact='exe', build_facts=True, **options)
                    self.assertEqual(backend.NATIVE_THREADS, 0)
                    self.assertFalse(backend.TASK_FILE_PAIR_EXPERIMENT)
                    source = (output / 'module.c').read_text()
                    facts = json.loads((output / 'build.json').read_text())
                    enabled = supported and index in (0, 4)
                    self.assertEqual('guarded_file_reads' in facts, enabled)
                    self.assertEqual('uni_task_file_pair(' in source, enabled)
                    threads = options.get('experimental_file_threads', 0)
                    commands = [flag for flag in facts['compile'] if flag.startswith('-DUNI_THREADS=')]
                    self.assertEqual(commands, [f'-DUNI_THREADS={threads}'] if threads else [])
                    folder = Path(temp) / str(index)
                    folder.mkdir()
                    self.run_program([str(output / host_target().program_name)], folder, EXPECTED)
                    if enabled and index == 0:
                        # Recompile an instrumented copy of this exact module
                        # to require worker reads and same-file caller fallback.
                        self.run_generated(source, EXPECTED, 2, ('-O2',), 7)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX cancellable pair probe')
    def test_caller_only_control_does_not_claim_worker_dispatch(self):
        _, checker, diagnostics, _ = compile_path(BRANCH_FIXTURE, target='native')
        self.assertFalse(diagnostics)
        with tempfile.TemporaryDirectory() as temp, patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', True):
            output = Path(temp)
            for threads in (1, 0):
                with self.subTest(threads=threads):
                    backend.build(checker, output, target='native', native_artifact='exe',
                                  build_facts=True, experimental_file_threads=threads)
                    self.assertEqual('uni_task_file_requested' in (output / 'module.c').read_text(), threads == 1)
                    self.assertNotIn('guarded_file_reads', json.loads((output / 'build.json').read_text()))

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'native POSIX file guard')
    def test_parallel_file_reads_cli_worker_and_alias_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            output = folder / 'build'
            result = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '--parallel-file-reads',
                                     '--target', 'native', '--threads', '2', '--build-facts', '--release',
                                     '-o', output], cwd=ROOT, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            facts = json.loads((output / 'build.json').read_text())
            self.assertEqual(facts['guarded_file_reads'], report(checked(FIXTURE), experimental_file_pairs=True))
            self.run_program([str(output / host_target().program_name)], folder, EXPECTED)
            # Output alone cannot distinguish sequential execution. Require a
            # worker for distinct files, then caller order for a second open
            # and a hard link, using the module produced by the public CLI.
            source = (output / 'module.c').read_text(encoding='utf-8')
            self.assertNotIn('uni_task_file_requested', source)
            self.run_generated(source, EXPECTED, 2, ('-O2',), 7)

    def test_native_build_modes(self):
        variants = [(FIXTURE, (), EXPECTED), (FIXTURE, ('--release',), EXPECTED),
                    (FIXTURE, ('--memory-limit', '1MiB'), EXPECTED)]
        # The rights case needs core:dir, which is unsupported on Windows.
        if sys.platform in ('linux', 'darwin'):
            variants.append((RIGHTS_FIXTURE, (), RIGHTS_EXPECTED))
        for fixture, extra, wanted in variants:
            with self.subTest(fixture=fixture.name, extra=extra), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp).resolve()
                output = folder / 'build'
                result = subprocess.run([sys.executable, '-c', OPT_IN, 'build', str(fixture),
                                         '--target', 'native', '--threads', '2', '--build-facts', '-o', str(output), *extra],
                                        cwd=ROOT, capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                pair_calls = (4 if fixture == FIXTURE else 2) if '--memory-limit' not in extra else 0
                marker = 'uni_task_file_pair('
                source = (output / 'module.c').read_text(encoding='utf-8')
                self.assertEqual(source.count(marker), pair_calls + bool(pair_calls))
                facts = json.loads((output / 'build.json').read_text())
                if pair_calls and sys.platform in ('linux', 'darwin'):
                    entries = facts['guarded_file_reads']
                    self.assertEqual(len(entries), 2 * pair_calls)
                    self.assertEqual(entries, report(checked(fixture), experimental_file_pairs=True))
                else:
                    self.assertNotIn('guarded_file_reads', facts)
                if not extra:
                    cache = output / '.native-cache'
                    headers = [path.read_text(encoding='utf-8') for path in cache.glob('*.h')]
                    units = [path.read_text(encoding='utf-8') for path in cache.glob('*.c')]
                    self.assertEqual(sum(text.count(marker) for text in headers), 1)
                    self.assertEqual(sum(text.count(marker) for text in units), pair_calls)
                self.run_program([str(output / host_target().program_name)], folder, wanted)

    def test_conditional_facts_filter_the_compiler_target(self):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
            emitter = backend.CBackend(checked(BRANCH_FIXTURE))
        facts = {'compile': ['clang', '-DUNI_THREADS=2']}
        for target in ('x86_64-pc-linux-gnu', 'arm64-apple-darwin25.0.0'):
            with self.subTest(target=target):
                entries = backend._guarded_file_read_facts(emitter, dict(facts, target=target))
                self.assertEqual(len(entries), 4)
        for target in ('', 'wasm32-unknown-wasi', 'x86_64-pc-windows-msvc', 'aarch64-unknown-freebsd'):
            with self.subTest(target=target):
                self.assertEqual(backend._guarded_file_read_facts(emitter, dict(facts, target=target)), [])

    def test_build_facts_follow_selected_variant_in_reused_directory(self):
        ordinary = report(checked(BRANCH_FIXTURE))
        controlled = OPT_IN.replace('sys.exit', 'backend.TASK_FILE_CANCEL_EXPERIMENT=True; sys.exit')
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            for program, threads in ((controlled, 2), (OPT_IN, 1), ('import crank, sys; sys.exit(crank.main())', 2)):
                with self.subTest(program=program, threads=threads):
                    result = subprocess.run([sys.executable, '-c', program, 'build', str(BRANCH_FIXTURE),
                                             '--target', 'native', '--threads', str(threads), '--build-facts',
                                             '-o', temp], cwd=ROOT, capture_output=True, text=True, timeout=120)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    facts = json.loads((output / 'build.json').read_text())
                    if program != controlled or sys.platform not in ('linux', 'darwin'):
                        self.assertNotIn('guarded_file_reads', facts)
                        continue
                    entries = facts['guarded_file_reads']
                    self.assertEqual(len(entries), 4)
                    # Both branches reuse the handle names. Each entry must
                    # identify its own peer and preserve the ordinary report.
                    for index, entry in enumerate(entries):
                        metadata = entry.pop('conditional')
                        peer = entries[index ^ 1]
                        self.assertEqual(metadata['companion'], peer['task'])
                        self.assertEqual(metadata['companion_line'], peer['line'])
                        self.assertIn('read rights', metadata['condition'])
                        self.assertIn('cancellation', metadata['condition'])
                    self.assertEqual(entries, ordinary)

    def test_ordinary_backends(self):
        for name in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=name), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp).resolve()
                # Even with the experiment selected, the ordinary run path
                # retains its existing scheduling and output on every backend.
                self.run_program([sys.executable, '-c', OPT_IN, 'run', '--backend', name, str(FIXTURE)],
                                 folder, EXPECTED)

    def test_wasm_build_omits_the_private_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            result = subprocess.run([sys.executable, '-c', OPT_IN, 'build', str(FIXTURE),
                                     '--target', 'wasm', '--build-facts', '-o', str(output)], cwd=ROOT,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('uni_task_file_pair(', (output / 'module.c').read_text(encoding='utf-8'))
            self.assertNotIn('guarded_file_reads', json.loads((output / 'build.json').read_text()))
