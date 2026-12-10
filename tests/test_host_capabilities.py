"""Host capability tokens: minting, attenuation, rejection and the IO {} warning."""
import subprocess
import sys
import unittest
from pathlib import Path

from conformance import checked
from frontend import Fault
from modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/pass/host-capabilities.uni'
REJECTED = {
    'host-capability-forged': 'E141',
    'host-capability-forged-host': 'E141',
    'host-capability-compared': 'E141',
    'host-capability-mint-private': 'E204',
    'host-capability-duplicated': 'E160',
    'host-capability-copied': 'E160',
    'host-capability-rights-private': 'E206',
    'host-capability-stored': 'E144',
    'host-main-signature': 'E143',
}


class HostCapabilityTests(unittest.TestCase):
    def test_all_backends_agree(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', '--backend', backend, FIXTURE],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, b'rw 1 0 0 1\nhost io\n')
                self.assertNotIn(b'W140', run.stderr)

    def test_forging_and_duplication_are_rejected(self):
        for name, code in REJECTED.items():
            with self.subTest(name=name):
                with self.assertRaises(Fault) as caught:
                    checked(ROOT / 'tests/reject' / f'{name}.uni')
                self.assertEqual(caught.exception.diagnostic.code, code)

    def test_io_literal_warns_and_still_compiles(self):
        _, checker, diagnostics, _ = compile_path(ROOT / 'tests/pass/io-order.uni')
        self.assertEqual(diagnostics, [])
        self.assertEqual({w.code for w in checker.warnings}, {'W140'})
        run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', ROOT / 'tests/pass/io-order.uni'],
                             capture_output=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        self.assertEqual(run.stdout, b'before\nraw\nafter\n')
        self.assertIn(b'warning[W140]', run.stderr)

    def test_stdio_binding_has_no_warning(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE)
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.warnings, [])


if __name__ == '__main__':
    unittest.main()
