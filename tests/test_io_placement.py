"""I/O jobs capture fresh arguments inside an executing arm or iteration."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.semantics.task_io import native_io_groups, worker_io_groups
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
READS = ROOT / 'tests/fixtures/wasm-worker-file-reads.crk'
CLI = [sys.executable, ROOT / 'crank']


def inside(wrapper):
    source = READS.read_text().replace("error Error", "enum Way { left, right }\nerror Error")
    scope = source[source.index('    try task_scope'):source.index('    return (a')]
    return source.replace(scope, wrapper.replace('GROUP', scope))


REPEATED = '''    mut index: u64 = 0
    while index < 4 {
        match index {
            1 { }
            _ { if index != 2 { GROUP } }
        }
        index += 1
    }
'''


class PlacementTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'program.crk'

    def test_select_whole_arms_and_stop_at_enclosing_tasks_latches_and_waits(self):
        for wrapper, expected in (
                (REPEATED, 1),
                ('mut c = [1]u8 { 0 } for mut x in c { GROUP }', 0),
                ('for x in [2]u8 { 1, 2 } { GROUP }', 1),
                ('for i in 0..4 { if i == 1 { continue } GROUP }', 0),
                ('try task_scope parent = task.scope(task.parallel(host), task.Policy.join_all) { GROUP }', 0),
                ('match Way.left { Way.left { GROUP } _ { GROUP } }', 2)):
            with self.subTest(wrapper=wrapper):
                self.path.write_text(inside(wrapper))
                ir = checked(self.path)
                body = ir.functions['read_pair'].children
                for query in (native_io_groups, worker_io_groups):
                    self.assertEqual(len(query(body, ir)), expected)
                if expected:
                    body[-2].attrs['task_wait'] = ['outer']
                    for query in (native_io_groups, worker_io_groups):
                        self.assertFalse(query(body, ir))

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'requires POSIX worker file grants')
    def test_nested_match_repeated_reads_capture_current_offset(self):
        (self.root / 'left').write_bytes(bytes([7, 11, 13, 17]))
        (self.root / 'right').write_bytes(bytes([1, 2, 3, 4]))
        self.path.write_text(inside(REPEATED).replace('mut b, 1)', 'mut b, index)'))
        for backend in ('native', 'clang', 'direct'):
            with self.subTest(backend=backend):
                if backend == 'native':
                    out = self.root / 'out'
                    build = subprocess.run([*CLI, 'build', self.path, '--target', 'native', '--threads', '2',
                                            '--parallel-io', '-o', out], cwd=self.root, capture_output=True, timeout=90)
                    self.assertEqual(build.returncode, 0, build.stderr)
                    result = subprocess.run([out / host_target().program_name], cwd=self.root, timeout=60)
                    self.assertEqual(result.returncode, 15)
                else:
                    if not shutil.which('node') or backend == 'clang' and not shutil.which('wasm-ld'):
                        self.skipTest('requires Node and the requested Wasm toolchain')
                    run = subprocess.run([*CLI, 'run-wasm-workers', self.path, '--wasm-backend', backend,
                                          '--read-file', 'left', '--read-file', 'right'],
                                         cwd=self.root, capture_output=True, timeout=60)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    facts = json.loads(run.stdout)
                    self.assertEqual((facts['submissions'], facts['result']), (2, 15))
