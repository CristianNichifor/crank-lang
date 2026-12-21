"""Guarded literal writes use the native pool only with the explicit build option."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.semantics.task_file_writes import write_group


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/task-file-write-group.crk'


def write_emitter(ir):
    emitter = CBackend(ir)
    emitter.task_file_pair_experiment = True
    emitter.parallel_file_writes = True
    return emitter


def build(path, output, *flags):
    return subprocess.run([sys.executable, ROOT / "crank", "build", path, *flags, "-o", output],
                          cwd=output.parent, capture_output=True, text=True, timeout=120)


class WriteSelectionTests(unittest.TestCase):
    def test_incompatible_builds_are_refused(self):
        cases = [("native", ()), ("native", ("--threads", "1")), ("native", ("--threads", "2147483648")),
                 ("native", ("--threads", "2", "--memory-limit", "1MiB")),
                 ("native", ("--threads", "2", "--parallel-file-reads")),
                 ("native", ("--threads", "2", "--file-read-deadlines")),
                 ("native", ("--threads", "2", "--emit", "c")),
                 ("native", ("--threads", "2", "--profile", "freestanding")),
                 ("wasm", ("--threads", "2")), ("both", ("--threads", "2"))]
        if sys.platform not in ("linux", "darwin", "win32"):
            cases.append(("native", ("--threads", "2")))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            for target, flags in cases:
                with self.subTest(target=target, flags=flags):
                    run = build(FIXTURE, out, "--target", target, "--parallel-file-writes", *flags)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn("--parallel-file-writes", run.stderr)
                    self.assertFalse(out.exists())

    def test_option_grants_no_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "main.crk"
            path.write_bytes(FIXTURE.read_bytes())
            for allowed, denied in (("files", "threads"), ("threads", "files")):
                path.with_name("crank.toml").write_text(f'[permissions]\nproject = ["output","anywhere","{allowed}"]\n')
                run = build(path, path.parent / "out", "--target", "native", "--threads", "2", "--parallel-file-writes")
                self.assertIn(f"error[E410]: project uses {denied}", run.stderr)
                self.assertFalse((path.parent / "out").exists())

    def test_only_literal_groups_without_observers_qualify(self):
        source = FIXTURE.read_text()
        for text in [source.replace('    try task_scope', '    let data = view("AAA")\n    try task_scope')
                           .replace('mut a, "AAA"', 'mut a, data'),
                     source.replace('        let second', '        print(42)\n        let second'),
                     source.replace("        let second", "        try task.join(move first)\n        let second")]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "main.crk"
                path.write_text(text)
                ir = checked(path)
                with self.assertRaisesRegex(ValueError, "--parallel-file-writes requires"):
                    write_emitter(ir).generate()

    def test_public_read_guard_never_selects_writes(self):
        ir = checked(FIXTURE)
        emitter = CBackend(ir)
        emitter.task_file_pair_experiment = True
        self.assertNotIn('uni_task_file_group(', emitter.generate()[0])
        with self.assertRaisesRegex(ValueError, "--parallel-file-writes requires"):
            write_emitter(checked(FIXTURE.with_name("task-file-read-group.crk"))).generate()

    def test_group_integrity(self):
        ir = checked(FIXTURE)
        scope = next(n for n in ir.functions['writes'].children if n.attrs.get('match_scope'))
        body = scope.attrs['body']
        self.assertEqual(write_group(scope, ir), tuple(body[:4]))
        body[-1], body[-2] = body[-2], body[-1]
        self.assertIsNone(write_group(scope, ir))
        body[-1], body[-2] = body[-2], body[-1]
        last = body[3].children[0]
        saved = last.attrs.pop('task_holds')
        self.assertIsNone(write_group(scope, ir))
        last.attrs['task_holds'] = saved
        data = ir.call_parts(last)[1][1]
        data.children[0].value = 'observing_argument'
        self.assertIsNone(write_group(scope, ir))

    def test_bound_and_no_prefix(self):
        for count in (2, 8, 9):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as folder:
                source = FIXTURE.read_text()
                extra = ''.join(f'    mut f{i} = try dir.append(host.files, last)\n'
                                f'    defer fs.discard(move f{i})\n' for i in range(count - 3))
                extra_calls = ''.join(f'        let t{i} = try spawn tasks, fs.write(mut f{i}, "D")\n'
                                      for i in range(count - 3))
                source = source.replace('    try task_scope', extra + '    try task_scope')
                third = '        let third = try spawn tasks, fs.write(mut c, "CCC")\n'
                source = source.replace(third, '' if count == 2 else third + extra_calls)
                path = Path(folder) / 'main.crk'
                path.write_text(source)
                if count == 9:
                    with self.assertRaisesRegex(ValueError, "--parallel-file-writes requires"):
                        write_emitter(checked(path)).generate()
                    continue
                module, _ = write_emitter(checked(path)).generate()
                self.assertEqual('uni_task_file_pair(' in module, count <= 8)
                self.assertEqual('uni_task_file_group(' in module, count == 8)


# Seize a barrier in slot zero until a worker has attempted the last
# write. Failed guards must instead run in order, even after a late lookup.
WORKERS = r"""
#include <errno.h>
#include <stdlib.h>
static int create_worker(pthread_t *thread, const pthread_attr_t *attr, void *(*run)(void *), void *arg) {
    if (*getenv("CRANK_WRITE_TEST")=='e') return EAGAIN;
    return pthread_create(thread,attr,run,arg);
}
#define pthread_create create_worker
"""
TRACE = r"""
#include <assert.h>
static int calls[3], ordered, ready, lookups, held[3];
static pthread_t caller;
static char mode(void) { return getenv("CRANK_WRITE_TEST")[0]; }
static int identify(int file, struct stat *info) {
    ++lookups;
    if (mode()=='l' && lookups==3) { errno=EIO; return -1; }
    return fstat(file,info);
}
static long checked_write(int file, const uni_u8 *data, unsigned count) {
    unsigned i=0;
    while (i<3 && held[i]!=file) ++i;
    assert(i<3 && count && *data=='A'+i);
    if (mode()=='p' || mode()=='s') {
        assert(uni_running && uni_running->index==i);
        if (!i) {
            assert(pthread_equal(caller,pthread_self()));
            while (!__atomic_load_n(&ready,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        } else {
            assert(!pthread_equal(caller,pthread_self()));
            if (i==2) __atomic_store_n(&ready,1,__ATOMIC_RELEASE);
        }
    } else {
        assert(pthread_equal(caller,pthread_self()));
        assert(ordered++==(int)i);
        if (mode()=='d' && !i) ordered++; /* No write for the denied middle file. */
    }
    int attempt=calls[i]++;
    if (mode()=='s' && i==1) {
        if (!attempt) { errno=EINTR; return -1; }
        if (attempt==1) return (long)write(file,data,1);
        assert(attempt==2 && count==2);
        errno=EIO; return -1;
    }
    return (long)write(file,data,count);
}
"""
BEGIN = r"""
    assert(count==3);
    caller=pthread_self();
    for (unsigned i=0; i<count; ++i) held[i]=files[i];
"""
END = r"""
    assert(lookups==(mode()=='d' ? 0 : 3));
    assert(calls[0]==1 && calls[2]==1);
    assert(calls[1]==(mode()=='d' ? 0 : mode()=='s' ? 3 : 1));
    fputs("joined once\n",stderr);
"""


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'hosted Linux and macOS')
class WriteExecutionTests(unittest.TestCase):
    def run_group(self, folder, command, mode):
        paths = [folder / name for name in ('left', 'middle', 'last')]
        for path in paths:
            path.unlink(missing_ok=True)
            path.write_bytes(b'0')
        expected = [b'0AAA', b'0BBB', b'0CCC']
        if mode == 'alias':
            paths[2].unlink()
            os.link(paths[0], paths[2])
            expected[0] = expected[2] = b'0AAACCC'
        if mode == 'short': expected[1] = b'0B'
        if mode == 'denied': expected[1] = b'0'
        run = subprocess.run(command, cwd=folder, capture_output=True, timeout=60,
                             env={**os.environ, 'CRANK_WRITE_TEST': mode})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([p.read_bytes() for p in paths], expected)
        self.assertEqual(run.stdout, {'short': b'Error.WriteFailed\n', 'denied': b'Error.NoWriteRight\n'}.get(mode, b''))
        return run

    def test_build_facts_effects_and_ordinary_rebuild(self):
        preview = subprocess.run([sys.executable, ROOT / "crank", "effects", FIXTURE],
                                 text=True, capture_output=True, check=True, timeout=60)
        tasks = json.loads(preview.stdout)["tasks"]
        self.assertEqual(len(tasks), 3)
        for task in tasks:
            self.assertEqual(task["runs"], "caller")
            io = task.pop("io_candidate")
            self.assertEqual((io["kind"], io["operation"]), ("guarded_io_group", "write"))
            self.assertEqual(len(io["companions"]), 2)
            condition = task["conditional"]
            self.assertEqual(condition["kind"], "guarded_file_write_group")
            self.assertEqual(condition.pop("fallback"), "caller in spawn order")
            self.assertIn("--parallel-file-writes", condition["condition"])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            out = folder / "out"
            for extra in [("--parallel-file-writes",), (), ("--parallel-file-reads",)]:
                with self.subTest(extra=extra):
                    run = build(FIXTURE, out, "--target", "native", "--threads", "2", "--release", *extra)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    facts = json.loads((out / "build.json").read_text())
                    self.assertNotIn("guarded_file_reads", facts)
                    guarded = "--parallel-file-writes" in extra
                    self.assertEqual(facts.get("guarded_file_writes"), tasks if guarded else None)
                    self.assertEqual("uni_task_file_group(" in (out / "module.c").read_text(), guarded)
                    for mode in ("pool", "alias"):
                        self.run_group(folder, [out / "program"], mode)

    def test_source_order_on_all_backends(self):
        for name in ('native', 'interpreter', 'wasm', 'direct-wasm'):
            with self.subTest(backend=name), tempfile.TemporaryDirectory() as folder:
                self.run_group(Path(folder), [sys.executable, ROOT / 'crank', 'run', '--backend', name, FIXTURE], 'alias')

    def test_dispatch_partial_failure_and_fallback(self):
        target = host_target()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for denied in (False, True):
                source = FIXTURE.read_text()
                if denied:
                    source = source.replace('dir.append(host.files, middle)', 'dir.open_read(host.files, middle)')
                path = folder / 'main.crk'
                path.write_text(source)
                module, _ = write_emitter(checked(path)).generate()
                worker = 'static UNI_POOL_WORKER_RESULT uni_pool_worker('
                guard = '    if (executor) {\n        executor=uni_task_files_distinct'
                call = 'uni_task_group(tasks,count,executor);'
                closed = ('int status=uni_run(); for (unsigned i=0; i<3; ++i) '
                          'assert(held[i]>2 && fcntl(held[i],F_GETFD)==-1 && errno==EBADF); return status;')
                for marker, replacement in (
                    (worker, WORKERS + worker),
                    ('return uni_run();', closed),
                    ('/* Every byte or failure: short writes continue. */', TRACE),
                    ('uni_sys_write(file,data,chunk)', 'checked_write(file,data,chunk)'),
                    ('fstat(files[i],&info)', 'identify(files[i],&info)'),
                    (guard, BEGIN + guard),
                    (call, call + END),
                ):
                    self.assertEqual(module.count(marker), 1, marker)
                    module = module.replace(marker, replacement)
                code = folder / 'module.c'
                code.write_text(module)
                binary = folder / target.program_name
                build = subprocess.run(['clang', '-std=c11', '-O2', *target.thread_options(2),
                                        code, '-o', binary, *target.link_options(), *target.math_library()],
                                       capture_output=True, timeout=90)
                self.assertEqual(build.returncode, 0, build.stderr)
                for mode in (('denied',) if denied else ('pool', 'alias', 'lookup', 'short', 'exhausted')):
                    with self.subTest(mode=mode):
                        run = self.run_group(folder, [binary], mode)
                        self.assertIn(b'joined once', run.stderr)
