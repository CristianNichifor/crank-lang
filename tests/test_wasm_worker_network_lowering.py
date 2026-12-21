"""Both worker compilers require explicit network grants and sufficient worker slots."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.backends.c import wasm_tasks
from crank_lang.backends.direct_wasm import wasm_worker_pool
from crank_lang.frontend.modules import compile_path


FIXTURE = Path(__file__).with_name('fixtures') / 'stream-net-duplex-wait.crk'


class WorkerNetworkLoweringTests(unittest.TestCase):
    def build(self, backend, workers, *, network=False):
        _, checker, diagnostics, _ = compile_path(FIXTURE, target='wasm')
        self.assertEqual(diagnostics, [])
        if backend == 'direct':
            return wasm_worker_pool.build(checker, workers=workers, network=network)[0]
        with tempfile.TemporaryDirectory() as output:
            path = Path(output)
            wasm_tasks.build(checker, path, workers=workers, network=network)
            return (path / 'spawn-threaded.wasm').read_bytes()

    def test_duplex_admission_checks_configuration_before_emission(self):
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend):
                with self.assertRaisesRegex(ValueError, 'unsupported host effects:.*network'):
                    self.build(backend, 2)
                with self.assertRaisesRegex(ValueError, 'requires at least 2 Wasm workers'):
                    self.build(backend, 1, network=True)

    def test_direct_duplex_has_existing_stream_imports(self):
        binary = self.build('direct', 2, network=True)
        for symbol in (b'net_take', b'net_read_cancel', b'net_write_cancel', b'net_close'):
            self.assertIn(symbol, binary)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('wasm-ld'), 'requires Clang and wasm-ld')
    def test_clang_duplex_has_existing_stream_imports(self):
        binary = self.build('clang', 2, network=True)
        for symbol in (b'net_take', b'net_read_cancel', b'net_write_cancel', b'net_close'):
            self.assertIn(symbol, binary)
