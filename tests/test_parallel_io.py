"""Public native I/O scheduling, source-order fallback and ordinary backend parity."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/support/parallel-io.crk'
CRANK = [sys.executable, ROOT / 'crank']
DISPATCH = 'uni_task_group(tasks,count,executor);'


def large_batches():
    """Each operation fills an entire group, sharing an offset or payload where possible."""
    source = ['''import "core:dir"
import "core:fs"
import "core:host" as core_host
import "core:path"

error Error { include fs.Error, include path.Error, include task.Error }

fn open_file(host: ref Host, name: []u8, writing: bool) -> Error!core_host.FileAccess {
    mut heap = system_allocator()
    let file = try path.parse(mut heap, name)
    if writing { return try dir.append(host.files, file) }
    return try dir.open_read(host.files, file)
}
''']
    for name, writing, ops in (('input', 'false', ('read', 'read_at')), ('output', 'true', ('write', 'sync'))):
        source.append(f'fn {name}(host: ref Host) -> Error!void {{')
        for i in range(32):
            source.append(f'mut f{i} = try open_file(ref host, "file{i}", {writing})')
            source.append(f'defer fs.discard(move f{i})')
        if name == 'input':
            source.append('let offset: u64 = 1')
            source.extend(f'mut b{i} = [1]u8 {{ 0 }}' for i in range(32))
        else:
            source.extend(('let bytes = [2]u8 { 33, 63 }', 'let payload = view(bytes)'))
        for op in ops:
            source.append('try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {')
            for i in range(32):
                args = {'read': f', mut b{i}', 'read_at': f', mut b{i}, offset', 'write': ', payload', 'sync': ''}
                source.append(f'let t{i} = try spawn tasks, fs.{op}(mut f{i}{args[op]})')
            source.append('}')
            if name == 'input':
                source.extend(f'print(b{i}[0])' for i in range(32))
        source.append('}')
    source.append('fn main(host: Host) -> Error!void { try input(ref host) try output(ref host) }')
    return '\n'.join(source)


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'hosted Linux and macOS')
class ParallelIOTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.out = self.root / 'out'

    def invoke(self, command, *, timeout=120, **env):
        run = subprocess.run(command, cwd=self.root, capture_output=True, timeout=timeout, env={**os.environ, **env})
        self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
        return run

    def build(self, fixture):
        self.invoke([*CRANK, 'build', fixture, '--target', 'native', '--threads', '2', '--parallel-io',
                     '--release', '--native-lto', 'none', '--build-facts', '-o', self.out])
        return (self.out / 'module.c').read_text()

    def compile_probe(self, source):
        target = host_target()
        module = self.root / 'traced.c'
        binary = self.root / target.program_name
        module.write_text(source)
        self.invoke(['clang', '-std=c11', '-O2', *target.thread_options(2), module, '-o', binary,
                     *target.link_options(), *target.math_library()])
        return binary

    def trace(self, source):
        # Hook the same C that the CLI built, including the complete runtime guard.
        worker = 'static UNI_POOL_WORKER_RESULT uni_pool_worker('
        group = 'static inline void uni_task_file_group(uni_task **tasks, const int *files, unsigned count, uni_u8 executor) {'
        write = 'static inline int uni_file_output_token(uni_i32 file, const uni_u8 *data, uni_u64 count, uni_i64 cancel) {'
        read = 'int got=uni_file_input(file,'
        positioned = 'int got=uni_file_input_at(file,'
        for marker, replacement in (
            (worker, FIXTURE.with_suffix('.c').read_text() + worker),
            (group, group + 'begin_io(files,count,executor);'),
            ('fstat(files[i],&info)', 'identify(files[i],&info)'),
            (write, write + "if (visit(file,'w')) { assert(count==3 && write(file,data,1)==1); return 1; }\n"),
            (read, "visit(file,'r'); " + read),
            (positioned, "if (visit(file,'p')) return -1; " + positioned),
            (DISPATCH, DISPATCH + 'end_io();'),
        ):
            self.assertEqual(source.count(marker), 1, marker)
            source = source.replace(marker, replacement)
        return self.compile_probe(source)

    def mixed(self, command, mode, *, traced=False):
        for name, data in [('positioned', b'abc'), ('first', b'12'), ('cursor', b'xy'), ('last', b'0')]:
            path = self.root / name
            path.unlink(missing_ok=True)
            path.write_bytes(data)
        first = self.root / 'first'
        positioned = self.root / 'positioned'
        if mode == 'alias':
            positioned.unlink()
            os.link(first, positioned)
        run = self.invoke(command, timeout=15 if traced else 120, CRANK_IO_TEST=mode)
        # In the alias case the positioned read sees the first byte appended
        # by the preceding write. Only the cursor read advances its handle.
        expected = {'alias': b'65 120\n49 121\n',
                    'errors': b'Error.WriteFailed\n0 120\n97 121\n',
                    'read-denied': b'Error.NoReadRight\n0 120\n0 121\n',
                    'write-denied': b'Error.NoWriteRight\n99 120\n97 121\n'}
        self.assertEqual(run.stdout, expected.get(mode, b'99 120\n97 121\n'))
        self.assertEqual(first.read_bytes(), b'12A' if mode == 'errors' else b'12ABC')
        self.assertEqual((self.root / 'last').read_bytes(), b'0' if mode == 'write-denied' else b'0XYZ')
        if traced:
            self.assertEqual(run.stderr, b'joined once\n')

    def test_ordinary_alias_order_on_all_backends(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                self.mixed([*CRANK, 'run', '--backend', backend, FIXTURE], 'alias')

    def test_mixed_overlap_first_error_and_fallback(self):
        source = self.build(FIXTURE)
        for mode in ('pool', 'alias'):
            self.mixed([self.out / host_target().program_name], mode)
        binary = self.trace(source)
        for mode in ('pool', 'errors', 'alias', 'lookup', 'no-workers'):
            with self.subTest(mode=mode):
                self.mixed([binary], mode, traced=True)

    def test_mixed_pair_checks_identity_before_reading(self):
        fixture = self.root / 'pair.crk'
        fixture.write_text('\n'.join(line for line in FIXTURE.read_text().splitlines()
                                     if not line.strip().startswith(('let next =', 'let finish ='))))
        self.build(fixture)
        entries = json.loads((self.out / 'build.json').read_text())['guarded_io']
        self.assertEqual([(e['conditional']['kind'], e['conditional']['operation']) for e in entries],
                         [('guarded_io_pair', 'write'), ('guarded_io_pair', 'read_at')])
        first = self.root / 'first'
        first.write_bytes(b'12')
        os.link(first, self.root / 'positioned')
        (self.root / 'cursor').write_bytes(b'xy')
        run = self.invoke([self.out / host_target().program_name])
        self.assertEqual(run.stdout, b'65 0\n49 120\n')
        self.assertEqual(first.read_bytes(), b'12ABC')

    def test_each_operation_checks_its_own_right_before_any_lookup(self):
        for mode in ('read-denied', 'write-denied'):
            with self.subTest(mode=mode):
                text = FIXTURE.read_text()
                if mode == 'read-denied':
                    text = text.replace('dir.open_read(host.files, q)', 'dir.append(host.files, q)')
                    text = text.replace('try fs.read(mut positioned, mut a)', '')
                else:
                    text = text.replace('dir.append(host.files, s)', 'dir.open_read(host.files, s)')
                fixture = self.root / 'denied.crk'
                fixture.write_text(text)
                self.mixed([self.trace(self.build(fixture))], mode, traced=True)

    def test_maximum_groups_reuse_pool_and_shared_inputs(self):
        fixture = self.root / 'many.crk'
        fixture.write_text(large_batches())
        source = self.build(fixture)
        entries = json.loads((self.out / 'build.json').read_text())['guarded_io']
        operations = [e['conditional']['operation'] for e in entries]
        self.assertEqual(operations, [op for op in ('read', 'read_at', 'write', 'sync') for _ in range(32)])
        # Slots above the old eight-operation limit must reach the pool.
        self.assertEqual(source.count(DISPATCH), 1)
        guard = 'if (!executor || count!=32 || write(2,"+",1)!=1) abort(); '
        binary = self.compile_probe(source.replace(DISPATCH, guard + DISPATCH))
        for i in range(32):
            (self.root / f'file{i}').write_bytes(bytes([i, i + 32]))
        run = self.invoke([binary])
        self.assertEqual(run.stderr, b'++++')
        self.assertEqual(run.stdout, b''.join(f'{i}\n'.encode() for i in range(64)))
        for i in range(32):
            self.assertEqual((self.root / f'file{i}').read_bytes(), bytes([i, i + 32]) + b'!?')
