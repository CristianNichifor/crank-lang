"""Checked read groups, guarded dispatch and publication through the native pool."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import host_target
from crank_lang.semantics.task_file_candidates import file_read_group
from crank_lang.semantics.task_report import report
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/task-file-read-group.crk'
POSIX = sys.platform in ('linux', 'darwin')
SUCCESS = b'97 121 49 100\n98 120 50 101\n'
ALIASED = b'97 121 49 97\n98 120 50 98\n'
STOPPED = b'Error.ReadFailed\n0 0 0 0\n97 120 49 100\n'


def program(count):
    files = '\n'.join(f'mut f{i} = try fs.open_path(host.anywhere, "f{i}")\n'
                      f'defer fs.discard(move f{i})\nmut b{i} = [1]u8 {{ 0 }}' for i in range(count))
    spawns = '\n'.join(f'let t{i} = try spawn tasks, fs.read_at(mut f{i}, mut b{i}, offset)'
                       for i in range(count))
    values = ', '.join(f'b{i}[0]' for i in range(count))
    return f'''import "core:fs"
error Error {{ include task.Error, include fs.Error }}
fn main(host: Host) -> Error!void {{
    {files}
    let offset: u64 = 0
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {{
        {spawns}
    }}
    print({values})
}}
'''


class FileGroupSelectionTests(unittest.TestCase):
    def test_limit_and_shared_position_input(self):
        for count in (3, 8, 9):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'main.crk'
                path.write_text(program(count))
                ir = checked(path)
                entries = report(ir, explain_file_pairs=True)
                self.assertEqual(len(entries), count)
                with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
                    source, _ = backend.CBackend(ir).generate()
                self.assertEqual('uni_task_file_group(' in source, count <= 8)
                for index, entry in enumerate(entries):
                    self.assertEqual(entry['runs'], 'caller')
                    if count > 8:
                        self.assertNotIn('conditional', entry)
                        self.assertIn('2 to 8 adjacent', entry['file_pair_excluded'])
                        self.assertNotIn('uni_task_file_pair(', source)
                        continue
                    candidate = entry['conditional']
                    self.assertEqual(candidate['kind'], 'guarded_file_read_group')
                    self.assertEqual(candidate['fallback'], 'caller in spawn order')
                    self.assertEqual(candidate['companions'],
                                     [dict(task=peer['task'], line=peer['line'])
                                      for i, peer in enumerate(entries) if i != index])

    def test_last_read_must_be_independent_of_every_earlier_input(self):
        for fault in ('missing', 'alias', 'offset', 'sequence', 'joins', 'wait'):
            with self.subTest(fault=fault):
                ir = checked(FIXTURE)
                scope = next(n for n in ir.functions['reads'].children if n.attrs.get('match_scope'))
                body = scope.attrs['body']
                self.assertEqual(file_read_group(scope, ir), tuple(body[:5]))
                _, first, second, _, last = body[:5]
                call = last.children[0]
                if fault == 'missing':
                    del call.attrs['task_holds']
                elif fault in ('alias', 'offset'):
                    if fault == 'alias':
                        conflict = first.children[0].attrs['task_holds'][0]
                    else:
                        _, args = ir.call_parts(second.children[0])
                        conflict = args[2].attrs['binding']
                    held = [*call.attrs['task_holds'], conflict]
                    call.attrs['task_holds'] = held
                    ir.binding_info[last.attrs['binding']]['origins'] = set(held)
                elif fault == 'sequence':
                    call.attrs['task_spawn'] = (last.value, 42)
                elif fault == 'joins':
                    body[-1], body[-2] = body[-2], body[-1]
                else:
                    last.attrs['task_wait'] = ['outer']
                self.assertIsNone(file_read_group(scope, ir))
                self.assertEqual(report(ir, experimental_file_pairs=True), report(ir))


# Exercise the exact public CLI module. The first call holds the caller until
# the last task starts on a worker. For a failed guard or worker startup we
# require the original order, with exactly one invocation per read.
TRACE = r'''
#include <assert.h>
static pthread_t caller;
static const int *group_files;
static int visits[4], ordered, last_started;
static void trace_read(int file) {
    if (!group_files) return;
    unsigned i=0;
    while (i<4 && file!=group_files[i]) ++i;
    assert(i<4 && !__atomic_fetch_add(&visits[i],1,__ATOMIC_RELAXED));
    if (getenv("CRANK_TEST_GROUP_FALLBACK")) {
        assert(pthread_equal(caller,pthread_self()) && ordered++==i);
        if (!getenv("CRANK_TEST_GROUP_NO_WORKERS")) assert(!uni_running);
        return;
    }
    assert(uni_running && uni_running->index==i);
    if (!i) {
        assert(pthread_equal(caller,pthread_self()));
        while (!__atomic_load_n(&last_started,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
    } else {
        assert(!pthread_equal(caller,pthread_self()));
        if (i==3) __atomic_store_n(&last_started,1,__ATOMIC_RELEASE);
    }
}
'''
WORKERS = r'''
#include <stdlib.h>
#include <errno.h>
static int create_worker(pthread_t *thread, const pthread_attr_t *attr, void *(*run)(void *), void *arg) {
    if (getenv("CRANK_TEST_GROUP_NO_WORKERS")) return EAGAIN;
    return pthread_create(thread,attr,run,arg);
}
#define pthread_create create_worker
'''
START = r'''
    assert(count==4 && executor);
    caller=pthread_self();
    group_files=files;
'''
FINISH = r'''
    for (unsigned i=0; i<count; ++i) assert(visits[i]==1);
    group_files=NULL;
    fputs("group joined\n",stderr);
'''


# The private host lends one wake and deadline to the entire group. The
# fixtures mutate the deadline only on the caller, before any submission.
CANCEL_TRACE = r'''
#include <assert.h>
static char mode;
static unsigned queries;
static int completed, descriptors[4];
static uni_cancel_read_wake wake;
static struct timespec deadline;
static int lookup(int file, struct stat *info) {
    ++queries;
    int result=fstat(file,info);
    assert(result==0);
    if (mode=='c' && queries==3) assert(uni_cancel_read_signal(&wake)==0);
    if (mode=='d' && queries==4) deadline=(struct timespec){0,0};
    return result;
}
'''
CANCEL_BEFORE = r'''
    assert(slot.index<4);
    descriptors[slot.index]=file;
    if (mode=='w') {
        assert(uni_running && uni_running->index==slot.index);
        if (!slot.index)
            while (!__atomic_load_n(&completed,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
    }
'''
CANCEL_AFTER = r'''
    if (mode=='w' && slot.index==1) {
        assert(count==1 && !completed);
        assert(uni_cancel_read_signal(&wake)==0);
        __atomic_store_n(&completed,1,__ATOMIC_RELEASE);
    }
    /* An observed expiry during the last lookup stays latched even when
       the wake is later signalled between two caller-side thunks. */
    if (mode=='d' && !slot.index) assert(uni_cancel_read_signal(&wake)==0);
'''
CANCEL_HOST = r'''
int main(int argc, char **argv) {
    assert(argc==2);
    mode=argv[1][0];
    assert(uni_cancel_read_open(&wake)==0);
    assert(clock_gettime(CLOCK_MONOTONIC,&deadline)==0);
    deadline.tv_sec+=60;
    uni_task_file_control control={.wake=&wake,.deadline=&deadline};
    uni_task_file_requested=&control;
    int result=uni_run();
    uni_task_file_requested=NULL;
    assert(!uni_task_file_active.control && queries==(mode=='c' ? 3 : 4));
    assert(uni_pool.started==(mode=='w'));
    for (unsigned i=0; i<4; ++i) {
        int stopped=mode=='d' ? UNI_CANCEL_READ_DEADLINE : UNI_CANCEL_READ_CANCELLED;
        assert(control.results[i]==(mode=='w' && i==1 ? 1 : stopped));
        assert(descriptors[i]>2 && fcntl(descriptors[i],F_GETFD)==-1 && errno==EBADF);
        for (unsigned j=0; j<i; ++j) assert(descriptors[i]!=descriptors[j]);
    }
    assert(fcntl(wake.descriptor,F_GETFD)!=-1);
    uni_cancel_read_close(&wake);
    return result;
}
'''


@unittest.skipUnless(POSIX, 'hosted Linux and macOS')
class FileGroupExecutionTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name).resolve()
        for name, contents in [('left', b'abc'), ('right', b'xyz'), ('middle', b'123'), ('last', b'def')]:
            (self.folder / name).write_bytes(contents)

    def invoke(self, *command, expected=None, **env):
        run = subprocess.run(command, cwd=self.folder, capture_output=True, timeout=90,
                             env={**os.environ, **env})
        self.assertEqual(run.returncode, 0, run.stderr)
        if expected is not None:
            self.assertEqual(run.stdout, expected)
        return run

    def compile_c(self, source, threads=2):
        target = host_target()
        code = self.folder / 'group.c'
        binary = self.folder / target.program_name
        code.write_text(source)
        self.invoke('clang', '-std=c11', '-O2', *target.thread_options(threads), code,
                    '-o', binary, *target.link_options(), *target.math_library())
        return binary

    def test_public_opt_in_dispatches_once_or_refuses_the_whole_group(self):
        output = self.folder / 'out'
        self.invoke(sys.executable, ROOT / 'crank', 'build', FIXTURE, '--target', 'native', '--threads', '2',
                    '--parallel-file-reads', '--build-facts', '--release', '-o', output)
        facts = json.loads((output / 'build.json').read_text())
        self.assertEqual(facts['guarded_file_reads'], report(checked(FIXTURE), experimental_file_pairs=True))
        self.invoke(output / host_target().program_name, expected=SUCCESS)
        source = (output / 'module.c').read_text()
        self.assertNotIn('uni_task_file_requested', source)
        for marker, before, after in (
            ('static UNI_POOL_WORKER_RESULT uni_pool_worker(', WORKERS, ''),
            ('static int uni_file_read_some(', TRACE, ''),
            ('int got=uni_file_input(file,', 'trace_read(file); ', ''),
            ('int got=uni_file_input_at(file,', 'trace_read(file); ', ''),
            ('static inline void uni_task_file_group(uni_task **tasks, const int *files, unsigned count, uni_u8 executor) {',
             '', START),
            ('uni_task_group(tasks,count,executor);', '', FINISH),
        ):
            self.assertEqual(source.count(marker), 1)
            source = source.replace(marker, before + marker + after)
        traced = self.compile_c(source)
        for mode, expected in (('pool', SUCCESS), ('exhaustion', SUCCESS), ('alias', ALIASED)):
            with self.subTest(mode=mode):
                flags = {}
                if mode != 'pool':
                    flags['CRANK_TEST_GROUP_FALLBACK'] = '1'
                if mode == 'exhaustion':
                    flags['CRANK_TEST_GROUP_NO_WORKERS'] = '1'
                if mode == 'alias':
                    (self.folder / 'last').unlink()
                    (self.folder / 'last').hardlink_to(self.folder / 'left')
                run = self.invoke(traced, expected=expected, **flags)
                self.assertIn(b'group joined', run.stderr)

    def test_ordinary_backends_and_offset_failure(self):
        source = self.folder / 'bad-offset.crk'
        source.write_text(FIXTURE.read_text().replace('mut d, 1)', 'mut d, 18446744073709551615)'))
        failed = b'Error.ReadFailed\n97 0 49 100\n98 120 50 101\n'
        for name in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=name):
                self.invoke(sys.executable, ROOT / 'crank', 'run', '--backend', name, source, expected=failed)
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
            generated, _ = backend.CBackend(checked(source)).generate()
        self.invoke(self.compile_c(generated), expected=failed)

    def test_maximum_group(self):
        source = self.folder / 'eight.crk'
        source.write_text(program(8))
        for index in range(8):
            (self.folder / f'f{index}').write_bytes(bytes([65 + index]))
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
            generated, _ = backend.CBackend(checked(source)).generate()
        self.invoke(self.compile_c(generated, threads=3), expected=b'65 66 67 68 69 70 71 72\n')

    def test_cancel_during_guard_and_after_worker_progress(self):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True), \
                patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', True):
            source, _ = backend.CBackend(checked(FIXTURE)).generate()
        for marker, before in (
            ('static inline int uni_task_file_input(', CANCEL_TRACE),
            ('int count = slot.control->stopped', CANCEL_BEFORE),
            ('slot.control->results[slot.index] = count;', CANCEL_AFTER),
        ):
            self.assertEqual(source.count(marker), 1)
            source = source.replace(marker, before + marker)
        source = source.replace('fstat(files[i],&info)', 'lookup(files[i],&info)')
        source = source.replace('int main(void)', 'int original(void)') + CANCEL_HOST
        binary = self.compile_c(source)
        worker_done = b'Error.ReadFailed\n0 121 0 0\n97 120 49 100\n'
        for mode, expected in [('c', STOPPED), ('d', STOPPED), ('w', worker_done)]:
            with self.subTest(mode=mode):
                self.invoke(binary, mode, expected=expected)

    def test_late_denial_prevents_any_identity_lookup_and_preserves_first_error(self):
        source = FIXTURE.read_text().replace('import "core:fs"', 'import "core:fs"\nimport "core:path"\nimport "core:dir"')
        source = source.replace('include task.Error', 'include path.Error, include task.Error')
        source = source.replace('mut last = try fs.open_path(host.anywhere, "last")', '''
    mut heap = system_allocator()
    let path_name = try path.parse(mut heap, "new")
    mut last = try dir.create(host.files, path_name)''')
        source = source.replace('    try fs.read(mut last, mut d)', '')
        path = self.folder / 'denied.crk'
        for offset, result in [(1, b'Error.NoReadRight\n97 121 49 0\n'), (2**64 - 1, b'Error.ReadFailed\n97 0 49 0\n')]:
            with self.subTest(offset=offset):
                path.write_text(source.replace('mut d, 1)', f'mut d, {offset})'))
                with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
                    module, _ = backend.CBackend(checked(path)).generate()
                marker = 'fstat(files[i],&info)'
                self.assertEqual(module.count(marker), 1)
                module = module.replace(marker, '(__builtin_trap(), -1)')
                self.invoke(self.compile_c(module), expected=result + b'98 120 50 0\n')
                self.assertEqual((self.folder / 'new').read_bytes(), b'')
                (self.folder / 'new').unlink()
