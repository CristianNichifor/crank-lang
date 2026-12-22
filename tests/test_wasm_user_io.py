"""Both Node worker emitters check effects and rights before publication."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.shared.wasm_work import check_io_workers
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.semantics.host_uses import HostUses
from test_worker_grant_parity import BACKENDS, NODE_FILE_GRANTS


ROOT = Path(__file__).resolve().parents[1]
READ = ROOT / 'tests/fixtures/general-file-io.crk'


class UserWorkerTests(unittest.TestCase):
    def source(self, extra):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / 'main.crk'
        source.write_text(READ.read_text().replace('try fs.read_at', extra + ' try fs.read_at'))
        return source

    def test_worker_effects_include_helper_calls(self):
        for extra, error in [('let heap = system_allocator()', 'forbids allocate'),
                             ('print(1)', 'unrelated host operation')]:
            with self.subTest(extra=extra):
                _, checker, diagnostics, _ = compile_path(self.source(extra))
                self.assertEqual(diagnostics, [])
                graph = HostUses(lower(checker))
                with self.assertRaisesRegex(ValueError, error):
                    check_io_workers(graph, {'files': {'fetch'}})

    @unittest.skipUnless(NODE_FILE_GRANTS, 'needs Node file grants')
    def test_missing_write_right_prevents_publication_even_if_branch_would_skip_write(self):
        # Both handles provide read alone. The extra write in at() is reachable
        # through fetch() but never executed with these one-byte buffers.
        source = self.source('if dest.len == 0 { try fs.write(mut file, "x") }')
        for name in ('left', 'right'):
            (source.parent / name).write_bytes(b'AB')
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run-wasm-workers', source, '--wasm-backend', backend,
                     '--workers', '1', '--read-file', 'left', '--read-file', 'right'],
                    cwd=source.parent, capture_output=True, timeout=90)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn(b'no parallel group executed', run.stderr)
                self.assertEqual(run.stdout, b'')
