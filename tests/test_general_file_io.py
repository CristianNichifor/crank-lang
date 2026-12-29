"""User functions run once on independently granted files, including on refusal."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from test_worker_grant_parity import BACKENDS, NODE_FILE_GRANTS, DIRECTORY_GRANTS, WRITE_GATE


ROOT = Path(__file__).resolve().parents[1]
COMPUTE = ROOT / 'tests/fixtures/general-file-compute.crk'
READ = ROOT / 'tests/fixtures/general-file-io.crk'
PLAIN = ROOT / 'tests/fixtures/general-file-plain.crk'
WRITE = ROOT / 'tests/fixtures/general-file-write.crk'
CRANK = [sys.executable, ROOT / 'crank']


class GeneralFileIOTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.output = self.root / 'output'
        self.output.mkdir()
        (self.root / 'left').write_bytes(b'xA')
        (self.root / 'right').write_bytes(b'yB')
        self.left = self.output / 'left'
        self.right = self.output / 'right'
        self.left.write_bytes(b'L')
        self.right.write_bytes(b'R')

    def native(self, fixture, *, trace=False):
        out = self.root / 'build'
        build = subprocess.run([*CRANK, 'build', fixture, '--target', 'native', '--threads', '2',
                                '--parallel-io', '--build-facts', '-o', out],
                               cwd=self.root, capture_output=True, timeout=120)
        self.assertEqual(build.returncode, 0, build.stderr)
        entries = json.loads((out / 'build.json').read_text())['guarded_io']
        self.assertEqual(len(entries), 2)
        target = host_target()
        if not trace:
            return out / target.program_name
        # Probe the decision after both the rights and identity checks.
        source = (out / 'module.c').read_text()
        dispatch = 'uni_task_group(pair,2,executor);'
        self.assertEqual(source.count(dispatch), 1)
        probe = self.root / 'probe.c'
        # On admission neither helper can finish its first write until
        # both enter it. execute() bounds the rendezvous with a watchdog.
        write = 'static inline int uni_file_output_token(uni_i32 file, const uni_u8 *data, uni_u64 count, uni_i64 cancel) {'
        self.assertEqual(source.count(write), 1)
        source = 'static int admitted, arrived;\n' + source.replace(
            dispatch, 'admitted = executor; fputs(executor ? "pool" : "caller", stderr); ' + dispatch)
        probe.write_text(source.replace(write, write + """
    if (admitted) {
        __atomic_add_fetch(&arrived, 1, __ATOMIC_RELEASE);
        while (__atomic_load_n(&arrived, __ATOMIC_ACQUIRE) < 2) UNI_POOL_YIELD();
    }
"""))
        binary = self.root / target.program_name
        subprocess.run(['clang', '-std=c11', '-O2', *target.thread_options(2), probe, '-o', binary,
                        *target.link_options(), *target.math_library()], check=True, timeout=120)
        return binary

    def execute(self, binary, result, trace=b''):
        run = subprocess.run([binary], cwd=self.root, capture_output=True, timeout=20)
        self.assertEqual((run.returncode, run.stderr), (result, trace))

    @unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'needs native thread support')
    def test_native_user_file_functions(self):
        self.execute(self.native(READ), 131)
        self.execute(self.native(PLAIN), 186)
        self.execute(self.native(COMPUTE), 149)
        self.execute(self.native(WRITE), 17)
        self.assertEqual((self.left.read_bytes(), self.right.read_bytes()), (b'LA', b'RB'))

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'needs POSIX file identity probe')
    def test_duplicate_identity_runs_in_spawn_order(self):
        binary = self.native(WRITE, trace=True)
        self.execute(binary, 17, b'pool')
        self.right.unlink()
        self.right.hardlink_to(self.left)
        self.execute(binary, 17, b'caller')
        self.assertEqual(self.left.read_bytes(), b'LAAB')

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'needs POSIX file identity probe')
    def test_requires_all_transitive_rights_before_dispatch(self):
        # Both handles allow write only. A successful write and sync before
        # a forbidden read must survive. Both siblings run exactly once.
        fixture = self.root / 'denied.crk'
        fixture.write_text(WRITE.read_text().replace('try fs.sync(mut file)', '''try fs.sync(mut file)
    mut dest = [1]u8 { 0 }
    try check_read(mut file, mut dest)
}

fn check_read(file: mut core_host.FileAccess, dest: mut []u8) -> fs.Error!void {
    try fs.read(mut file, mut dest)'''))
        self.execute(self.native(fixture, trace=True), 19, b'caller')
        self.assertEqual((self.left.read_bytes(), self.right.read_bytes()), (b'LA', b'RB'))

    def workers(self, backend, source, *grants, gate=None):
        env = os.environ.copy()
        if gate:
            (self.root / 'gate.cjs').write_text(gate)
            env['NODE_OPTIONS'] = '--require "./gate.cjs"'
        run = subprocess.run([*CRANK, 'run-wasm-workers', source, '--wasm-backend', backend,
                              '--workers', '1', *grants], env=env, cwd=self.root, capture_output=True, timeout=90)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    @unittest.skipUnless(NODE_FILE_GRANTS, 'needs Node file grants')
    def test_workers_reach_nested_positioned_read_on_each_lane(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                row = self.workers(backend, READ, '--read-file', 'left', '--read-file', 'right')
                self.assertEqual((row['result'], row['submissions'], row['fileReadsByLane']), (131, 1, [2, 2]))

    @unittest.skipUnless(NODE_FILE_GRANTS, 'needs Node file grants')
    def test_workers_place_plain_void_and_scalar_frames_with_nonleading_files(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                mixed = self.workers(backend, COMPUTE, '--read-file', 'left')
                self.assertEqual((mixed['result'], mixed['submissions'], sum(mixed['fileReadsByLane'])), (149, 1, 1))
                row = self.workers(backend, PLAIN, '--read-file', 'left', '--read-file', 'right')
                self.assertEqual((row['result'], row['submissions'], row['fileReadsByLane']), (186, 1, [1, 1]))

    @unittest.skipUnless(NODE_FILE_GRANTS and DIRECTORY_GRANTS,
                         'needs Node descriptor-relative directory operations')
    def test_workers_write_and_sync_independent_handles(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.left.write_bytes(b'L')
                self.right.write_bytes(b'R')
                row = self.workers(backend, WRITE, '--write-dir', 'output',
                                   gate=WRITE_GATE if sys.platform == 'linux' else None)
                self.assertEqual((row['result'], row['submissions'], row['fileWritesByLane']), (17, 1, [1, 1]))
                self.assertEqual((self.left.read_bytes(), self.right.read_bytes()), (b'LA', b'RB'))
