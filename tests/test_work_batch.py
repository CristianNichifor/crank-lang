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


class WorkBatchTests(unittest.TestCase):
    def cli(self, cwd, *args):
        return subprocess.run([sys.executable, ROOT / 'crank', *args], cwd=cwd,
                              capture_output=True, text=True, timeout=120)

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
