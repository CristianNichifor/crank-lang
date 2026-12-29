"""Deadline-bearing read groups, with deterministic host and scope stops."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.task_file_single import deadline_group
from crank_lang.semantics.task_report import report
from tools.checks.conformance import checked


FIXTURE = Path(__file__).parent.resolve() / 'fixtures/task-file-deadline-group.crk'


POSITIONED = FIXTURE.with_name('task-file-deadline-at.crk')


def generate(ir, pair=True, cancel=True):
    with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', pair), \
            patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', cancel):
        return backend.CBackend(ir).generate()[0]


class DeadlineGroupEligibilityTests(unittest.TestCase):
    def test_requires_both_private_switches(self):
        ir = checked(FIXTURE)
        ordinary = generate(ir, False, False)
        for pair, cancel in ((True, False), (False, True)):
            self.assertEqual(generate(ir, pair, cancel), ordinary)
        self.assertNotIn('uni_task_file_requested', ordinary)
        self.assertIn('uni_task_file_group(', generate(ir))
        self.assertEqual(report(ir, experimental_file_pairs=True), report(ir))

    def test_group_bound_never_accepts_a_prefix(self):
        prefix = FIXTURE.read_text().split('fn reads(')[0]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'many.crk'
            for count in (8, 9):
                params = ', '.join(f'f{i}: mut core_host.FileAccess, b{i}: mut []u8' for i in range(count))
                spawns = '\n'.join(f'let t{i} = try spawn tasks, read(mut f{i}, mut b{i})' for i in range(count))
                path.write_text(prefix + f'''fn reads(host: ref Host, {params}) -> Error!void {{
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {{
        time.cancel_after(tasks, time.test_clock(), time.from_nanos(1))
        {spawns}
    }}
}}
fn main() {{}}
''')
                ir = checked(path)
                group = deadline_group(ir.functions['reads'].children[0].attrs['body'], ir)
                self.assertEqual(len(group.tags) if group else 0, 8 if count == 8 else 0)

    def test_reject_incomplete_proof(self):
        for fault in ('clock', 'alias', 'loan', 'sequence', 'joins', 'wait', 'gate', 'capability'):
            with self.subTest(fault=fault):
                ir = checked(FIXTURE)
                body = ir.functions['reads'].children[0].attrs['body']
                self.assertIsNotNone(deadline_group(body, ir))
                first, refresh, last = body[6], body[9], body[10]
                call = last.children[0]
                if fault == 'clock':
                    refresh.children[1].children[0].children[1].attrs['binding'] = body[2].attrs['binding']
                elif fault == 'alias':
                    held = [*call.attrs['task_holds'], first.children[0].attrs['task_holds'][0]]
                    call.attrs['task_holds'] = held
                    ir.binding_info[last.attrs['binding']]['origins'] = set(held)
                elif fault == 'loan':
                    del call.attrs['task_holds']
                elif fault == 'sequence':
                    call.attrs['task_spawn'] = (last.value, 9)
                elif fault == 'joins':
                    body[-2], body[-1] = body[-1], body[-2]
                elif fault == 'wait':
                    refresh.attrs['task_wait'] = ['outer']
                elif fault == 'gate':
                    name, _ = ir.call_parts(call)
                    ir.functions[name].children[0].attrs['else'] = [refresh]
                else:
                    file = ir.functions['read'].attrs['params'][0]
                    ir.records[file.attrs['type'].name].attrs['capability'] = False
                self.assertIsNone(deadline_group(body, ir))

    def test_position_requires_a_simple_independent_offset_and_exact_forwarding(self):
        source = POSITIONED.read_text()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'at.crk'
            for old, new in (('mut b, pos)', 'mut b, pos + 1)'),
                             ('mut into, position)', 'mut into, position + 1)'),
                             ('mut into, position)', 'mut into, 0)')):
                with self.subTest(change=new):
                    path.write_text(source.replace(old, new))
                    self.assertNotIn('uni_task_file_requested', generate(checked(path)))
        ir = checked(POSITIONED)
        body = ir.functions['reads'].children[1].attrs['body']
        self.assertIsNotNone(deadline_group(body, ir))
        offset = ir.call_parts(body[8].children[0])[1][-1]
        roots = ir.binding_info[offset.attrs['binding']]
        for other in (6, 8, 10):
            roots['origins'] = set(body[other].children[0].attrs['task_holds'])
            self.assertIsNone(deadline_group(body, ir))

    def test_reject_other_effects_and_policies(self):
        source = FIXTURE.read_text()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'extra.crk'
            for old, new in (('return try fs.read', 'print(1) return try fs.read'),
                             ('let second', 'print(1) let second'),
                             ('let third', 'task.request_cancel(tasks) let third'),
                             ('task.Policy.join_all', 'task.Policy.fail_fast'),
                             ('task.parallel(host)', 'task.sequential()'),
                             ('mut right, mut c)', 'mut right, mut c[0..1])')):
                with self.subTest(change=new):
                    path.write_text(source.replace(old, new))
                    self.assertNotIn('uni_task_file_requested', generate(checked(path)))


# Scope starts at second 10, expires exactly at 70. The host deadline is
# normally 130. Changing the clock instead of mutating the borrowed deadline
# detects failure to check the scope during lookup or inside a worker.
CLOCK = r'''
#include <assert.h>
static char mode, force_fallback;
static unsigned scope_calls, queries, ordinary;
static _Atomic int seconds=10;
static int completed, visits[3], descriptors[3];
static void scope_now(struct timespec *ts) {
    if (mode=='g' && ++scope_calls>=3) seconds=70;
    *ts=(struct timespec){seconds,0};
}
'''
LOOKUP = r'''
static int lookup(int file, struct stat *info) {
    assert(!uni_pool.started);
    int status=fstat(file,info);
    assert(status==0);
    ++queries;
    if ((mode=='f' && queries==1) || (mode=='l' && queries==3)) seconds=70;
    return status;
}
'''
BEFORE = r'''
    assert(slot.index<3 && slot.scope_deadline==70000000000LL);
    assert(!visits[slot.index]++);
    if (mode=='w' || mode=='p') {
        assert(uni_running && uni_running->index==slot.index);
        if (!slot.index)
            while (!__atomic_load_n(&completed,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
    }
'''
AFTER = r'''
    if ((mode=='w' || mode=='p') && slot.index==1) {
        assert(count==1);
        if (mode=='w') assert(!uni_cancel_read_signal(slot.control->wake));
        else seconds=70;
        __atomic_store_n(&completed,1,__ATOMIC_RELEASE);
    }
'''
PRIVATE_WAKE = r'''
    /* A later wake cannot replace a timeout latched by the caller. */
    if ((mode=='f' || mode=='l') && !slot.index)
        assert(!uni_cancel_read_signal(slot.control->wake));
'''
HOST = r'''
int main(int argc, char **argv) {
    assert(argc==2);
    mode=argv[1][0];
    uni_cancel_read_wake wake;
    assert(!uni_cancel_read_open(&wake));
    const struct timespec deadline={mode=='h' || mode=='c' ? 10 : 130,0};
    uni_task_file_control control={.wake=&wake,.deadline=&deadline};
    if (mode=='c') assert(!uni_cancel_read_signal(&wake));
    if (mode!='n' && mode!='x') uni_task_file_requested=&control;
    int status=uni_run();
    assert(!uni_task_file_active.control && control.deadline==&deadline);
    assert(uni_pool.started==(mode=='a' || mode=='p' || mode=='w'));
    assert(queries==(uni_pool.started || mode=='l' ? 3 : mode=='f' ? 1 : 0));
    assert(ordinary==(mode=='n' ? 6 : mode=='x' ? 4 : 3));
    for (unsigned i=0; i<3; ++i) {
        assert(descriptors[i]>2 && fcntl(descriptors[i],F_GETFD)==-1 && errno==EBADF);
        for (unsigned j=0; j<i; ++j) assert(descriptors[i]!=descriptors[j]);
        if (mode=='n' || mode=='x') continue;
        int stopped=mode=='w' || mode=='c' ? UNI_CANCEL_READ_CANCELLED : UNI_CANCEL_READ_DEADLINE;
        int read_byte=mode=='a' || ((mode=='w' || mode=='p') && i==1);
        assert(visits[i]==(mode!='g'));
        assert(control.results[i]==(mode=='g' ? INT_MIN : read_byte ? 1 : stopped));
    }
    assert(fcntl(wake.descriptor,F_GETFD)!=-1);
    uni_task_file_requested=NULL;
    uni_cancel_read_close(&wake);
    return status;
}
'''


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'hosted Linux and macOS')
class DeadlineGroupExecutionTests(unittest.TestCase):
    def compile_c(self, folder, source):
        target = host_target()
        binary = folder / target.program_name
        code = folder / 'program.c'
        code.write_text(source)
        subprocess.run(['clang', '-std=c11', '-O2', *target.thread_options(2), code, '-o', binary,
                        *target.link_options(), *target.math_library()], check=True, timeout=60)
        return binary

    def instrument(self, source, after):
        for marker, replacement in (
                ('static inline uni_i64 uni_monotonic_ns(void) {\n    struct timespec ts;',
                 CLOCK + 'static inline uni_i64 uni_monotonic_ns(void) {\n    struct timespec ts;'),
                ('if (clock_gettime(CLOCK_MONOTONIC, &ts)) uni_trap();', 'scope_now(&ts);'),
                ('if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) return -1;', 'now=(struct timespec){seconds,0};'),
                ('if (!slot.control) {', 'if (!slot.control) { descriptors[ordinary++%3]=file;'
                 " if (mode=='x') seconds=70;"),
                ('static inline int uni_task_files_distinct(', LOOKUP + 'static inline int uni_task_files_distinct('),
                ('fstat(files[i],&info)', 'lookup(files[i],&info)'),
                ('int count = slot.control->stopped', BEFORE + 'int count = slot.control->stopped'),
                ('slot.control->results[slot.index] = count;', after + 'slot.control->results[slot.index] = count;'),
                ('int main(void)', 'int original(void)')):
            self.assertEqual(source.count(marker), 1, marker)
            source = source.replace(marker, replacement)
        return source

    def test_public_group_lifetime_and_dispatch(self):
        self.check_public_group(FIXTURE, b'97 120 49\n98 121 50\n', b'0 120 0\n97 121 49\n')

    def test_positioned_progress_does_not_move_the_cursor(self):
        self.check_public_group(POSITIONED, b'97 121 50\n98 120 49\n', b'0 121 0\n97 120 49\n')

    def check_public_group(self, fixture, success, partial):
        emitter = backend.CBackend(checked(fixture))
        emitter.task_file_pair_experiment = emitter.task_file_cancel_experiment = emitter.file_read_deadlines = True
        source = self.instrument(emitter.generate()[0], AFTER)
        modes = list('agflp')
        if fixture == POSITIONED:
            # The cache probe and the ordinary poll/pread path must see
            # the same scripted clock as the group and its workers.
            clock = 'if (clock_gettime(CLOCK_MONOTONIC, &now)) return UNI_NOWAIT_FAILED;'
            self.assertEqual(source.count(clock), 1)
            source = source.replace(clock, 'now=(struct timespec){seconds,0};')
            if sys.platform == 'linux':
                # Also exercise a host that cannot use RWF_NOWAIT.
                probe = 'if (uname(&host) ||'
                self.assertEqual(source.count(probe), 1)
                source = source.replace(probe, 'if (force_fallback || uname(&host) ||')
                modes.extend(['af', 'pf'])
        host = r"""
int main(int argc, char **argv) {
    assert(argc==2);
    mode=argv[1][0];
    force_fallback=argv[1][1]=='f';
    int status=uni_run();
    assert(!uni_task_file_requested && !uni_task_file_active.control);
    assert(uni_pool.started==(mode=='a' || mode=='p'));
    assert(queries==(uni_pool.started || mode=='l' ? 3 : mode=='f' ? 1 : 0));
    assert(ordinary==3);
    for (unsigned i=0; i<3; ++i) {
        assert(descriptors[i]>2 && fcntl(descriptors[i],F_GETFD)==-1 && errno==EBADF);
        assert(visits[i]==(mode!='g'));
    }
    return status;
}
"""
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            binary = self.compile_c(folder, source + host)
            for name, data in [('left', b'ab'), ('middle', b'xy'), ('right', b'12')]:
                (folder / name).write_bytes(data)
            for argument in modes:
                mode = argument[0]
                with self.subTest(mode=mode, fallback=len(argument) > 1):
                    run = subprocess.run([binary, argument], cwd=folder, capture_output=True, timeout=10)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    if mode == 'a':
                        expected = success
                    else:
                        progress = partial if mode == 'p' else b'0 0 0\n97 120 49\n'
                        expected = b'Error.DeadlineExceeded\n' + progress
                    self.assertEqual(run.stdout, expected)

    def test_stops_before_dispatch_and_after_progress(self):
        source = self.instrument(generate(checked(FIXTURE)), AFTER + PRIVATE_WAKE)
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            binary = self.compile_c(folder, source + HOST)
            for name, data in [('left', b'ab'), ('middle', b'xy'), ('right', b'12')]:
                (folder / name).write_bytes(data)
            for mode in 'nxacghflwp':
                with self.subTest(mode=mode):
                    run = subprocess.run([binary, mode], cwd=folder, capture_output=True, timeout=10)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    if mode in 'na':
                        expected = b'97 120 49\n98 121 50\n'
                    elif mode == 'x':
                        # No control. The first call must finish before the
                        # next refresh, and must never be replayed.
                        expected = b'Error.DeadlineExceeded\n97 0 0\n98 120 49\n'
                    else:
                        error = b'Error.Cancelled\n' if mode in 'cw' else b'Error.DeadlineExceeded\n'
                        expected = error + (b'0 120 0\n97 121 49\n' if mode in 'wp' else b'0 0 0\n97 120 49\n')
                    self.assertEqual(run.stdout, expected)

    def test_denial_and_cancellation_join_in_source_order(self):
        # A nonexpired test clock contributes no host deadline. Swap the
        # two capabilities, then reuse the same control and sticky wake.
        source = FIXTURE.read_text().replace('import "core:fs"', 'import "core:fs"\nimport "core:path"\nimport "core:dir"')
        source = source.replace('include ReadError', 'include ReadError, include path.Error')
        source = source.replace('time.monotonic(host), time.from_seconds(60)', 'time.test_clock(), time.from_nanos(1)')
        source = source.replace('let third = try spawn tasks, read(mut right, mut c)', '')
        source = source.replace('mut left = try fs.open_path(host.anywhere, "left")', '''
    mut heap = system_allocator()
    let path_name = try path.parse(mut heap, "new")
    mut left = try dir.create(host.files, path_name)''')
        source = source[:source.index('    try fs.read(mut left')] + '''
    reads(ref host, mut middle, mut left, mut right, mut a, mut b, mut c) catch |why| { print(error_name(why)) }
    print(a[0], b[0], c[0])
    try fs.read(mut middle, mut b)
    print(b[0])
}
'''
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            main = folder / 'denied.crk'
            main.write_text(source)
            (folder / 'middle').write_bytes(b'xy')
            (folder / 'right').write_bytes(b'12')
            generated = generate(checked(main))
            self.assertIn('uni_task_file_pair(', generated)
            generated = generated.replace('fstat(files[i],&info)', '(__builtin_trap(), -1)')
            generated = generated.replace('int main(void)', 'int original(void)') + r'''
#include <assert.h>
int main(void) {
    uni_cancel_read_wake wake;
    assert(!uni_cancel_read_open(&wake));
    assert(!uni_cancel_read_signal(&wake));
    uni_task_file_control control={.wake=&wake};
    uni_task_file_requested=&control;
    int status=uni_run();
    assert(!uni_task_file_active.control && !uni_pool.started && !control.group_deadline);
    assert(control.results[0]==UNI_CANCEL_READ_CANCELLED && control.results[1]==INT_MIN);
    uni_task_file_requested=NULL;
    uni_cancel_read_close(&wake);
    return status;
}
'''
            binary = self.compile_c(folder, generated)
            run = subprocess.run([binary], cwd=folder, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, b'Error.NoReadRight\n0 0 0\nError.Cancelled\n0 0 0\n120\n')
            self.assertEqual((folder / 'new').read_bytes(), b'')
