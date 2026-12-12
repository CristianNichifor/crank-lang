"""Integration checks for compact layout artifacts and executable ABI assertions."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Ty
from crank_lang.ir.ir import ProgramIR


class BackendEmissionTests(unittest.TestCase):
    def test_repeated_types_keep_artifacts_compact(self):
        records = {}
        previous = Ty('u8')
        for i in range(24):
            name = f'Level{i}'
            records[name] = SimpleNamespace(kind='record', children=[
                SimpleNamespace(value=field, attrs={'type': previous})
                for field in ('left', 'right')])
            previous = Ty(name)
        backend = CBackend(ProgramIR(records=records))
        backend.ctype(previous)
        manifest = backend.layout_manifest()
        for target in ('native64', 'wasm32'):
            layout = manifest['targets'][target]['Level23']
            self.assertEqual(layout['size'], 1 << 24)
            self.assertEqual(layout['fields'][0]['layout']['type'], 'Level22')
        self.assertLess(len(json.dumps(manifest)), 30000)
        self.assertLess(len(backend.layout_assertions()), 40000)

    @unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
    def test_generated_assertions_reject_unsupported_pointer_abi(self):
        backend = CBackend(ProgramIR())
        runtime = Path(__file__).resolve().parents[1].joinpath('runtime/c/c_runtime.h').read_text()
        source = runtime.split('#ifdef __wasm__', 1)[0] + backend.layout_assertions()
        for target, accepted in [('x86_64-unknown-linux-gnu', True),
                                 ('wasm32-unknown-unknown', True),
                                 ('i386-unknown-linux-gnu', False)]:
            with self.subTest(target=target):
                run = subprocess.run(['clang', '-target', target, '-std=c11', '-x', 'c',
                                      '-fsyntax-only', '-'], input=source, text=True,
                                     capture_output=True, timeout=15)
                self.assertEqual(run.returncode == 0, accepted, run.stderr)
                if not accepted:
                    self.assertIn('unsupported pointer ABI', run.stderr)
