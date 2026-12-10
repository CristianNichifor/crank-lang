"""Resource profiles: bounded builds, call-chain diagnostics and base: enforcement."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from backend import build as clang_build
from direct_wasm import build as direct_build
from frontend import Fault
from ir import lower
from modules import compile_path
import resource_profile
from resource_profile import check_base_modules, memory_limit_to_wasm_pages, parse_memory_limit

FIXTURES = ROOT / 'tests' / 'fixtures' / 'profiles'
NODE = shutil.which('node')
CLANG = shutil.which('clang')
ENGINES = ('direct', 'clang') if CLANG else ('direct',)


def checked(path):
    _, checker, diagnostics, _ = compile_path(path)
    assert diagnostics == [], diagnostics
    return lower(checker)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def cli(self, *args):
        return subprocess.run([sys.executable, ROOT / 'uni.py', *args], capture_output=True, text=True, timeout=120)

    def build(self, engine, ir, out, **options):
        if engine == 'direct':
            return direct_build(ir, out, **options)
        return clang_build(ir, out, target='wasm', **options)

    @unittest.skipUnless(NODE and CLANG, 'Node and Clang are required for the four-backend differential')
    def test_bounded_matches_hosted_on_four_backends(self):
        source = FIXTURES / 'bounded-sum.uni'
        expected = None
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = self.cli('run', source, '--backend', backend)
                observed = (run.returncode, run.stdout)
                expected = expected or observed
                self.assertEqual(observed, expected, run.stderr)
        self.assertEqual(expected, (0, '1498500\n4096\n'))
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                run = self.cli('build', source, '-o', out, '--target', 'wasm', '--wasm-backend', engine,
                               '--profile', 'bounded', '--memory-limit', '256KiB')
                self.assertEqual(run.returncode, 0, run.stderr)
                ran = subprocess.run([NODE, ROOT / 'wasm-call.mjs', out, '__run'],
                                     capture_output=True, text=True, timeout=30)
                self.assertEqual((ran.returncode, ran.stdout), expected, ran.stderr)
                binary = (out / 'module.wasm').read_bytes()
                evidence = json.loads((out / 'module.profile.json').read_text())
                self.assertEqual(evidence, {
                    'format': 'unified.resource-profile.v1', 'profile': 'bounded', 'target': 'wasm',
                    'wasm_backend': engine, 'providers': ['system'],
                    'memory_bound': {'bytes': 262144, 'wasm_pages': 4,
                                     'covers': 'linear memory: static data, stack and heap'},
                    'wasm': {'initial_pages': 4, 'max_pages': 4, 'initial_bytes': 262144, 'max_bytes': 262144,
                             'sha256': hashlib.sha256(binary).hexdigest()},
                })
                # The alias fixes the same memory, so the module is the same.
                # Clang output depends on its directory, so rebuild in place.
                alias = out
                run = self.cli('build', source, '-o', alias, '--target', 'wasm', '--wasm-backend', engine,
                               '--wasm-memory-pages', '4')
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual((alias / 'module.wasm').read_bytes(), binary)
                self.assertFalse((alias / 'module.profile.json').exists())
                self.assertTrue((out / 'module.memory.json').exists())
                run = self.cli('build', source, '-o', out, '--target', 'wasm', '--wasm-backend', engine)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertFalse((out / 'module.profile.json').exists())

    def test_bounded_exhaustion_fails_through_the_result(self):
        if not NODE:
            self.skipTest('Node is required to run Wasm')
        source = self.directory / 'large.uni'
        source.write_text('fn main() -> !i32 {\n    let bytes = try buffer_fill(262144, 1 as u8)\n'
                          '    print(bytes.len)\n    return 0\n}\n')
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                run = self.cli('build', source, '-o', out, '--target', 'wasm', '--wasm-backend', engine,
                               '--profile', 'bounded', '--memory-limit', '128KiB')
                self.assertEqual(run.returncode, 0, run.stderr)
                ran = subprocess.run([NODE, ROOT / 'wasm-call.mjs', out, '__run'],
                                     capture_output=True, text=True, timeout=30)
                self.assertNotEqual(ran.returncode, 0)
                self.assertIn('allocation failed', ran.stdout + ran.stderr)

    def test_unsupported_pairs_are_rejected(self):
        source = FIXTURES / 'bounded-sum.uni'
        out = self.directory / 'out'
        cases = {
            'bounded without a bound': (['--target', 'wasm', '--profile', 'bounded'], '--memory-limit'),
            'bounded native': (['--target', 'native', '--profile', 'bounded'], '--target wasm'),
            'bounded both': (['--target', 'both', '--profile', 'bounded'], '--target wasm'),
            'limit on native': (['--target', 'native', '--memory-limit', '1MiB'], '--target wasm'),
            'disagreeing alias': (['--target', 'wasm', '--memory-limit', '256KiB', '--wasm-memory-pages', '8'],
                                  'disagree'),
            'below two pages': (['--target', 'wasm', '--memory-limit', '64KiB'], '128KiB'),
            'unknown unit': (['--target', 'wasm', '--memory-limit', '4pages'], 'unit'),
        }
        for label, (options, needle) in cases.items():
            with self.subTest(case=label):
                run = self.cli('build', source, '-o', out, *options)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(needle, run.stderr)
                self.assertFalse((out / 'module.wasm').exists())
        ir = checked(source)
        for engine in ENGINES:
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.build(engine, ir, out, profile='bounded')
        with self.assertRaises(ValueError):
            clang_build(ir, out, target='native', profile='bounded', wasm_memory_pages=4)

    def test_memory_limit_units_and_alias(self):
        self.assertEqual(parse_memory_limit('64MiB'), 64 << 20)
        self.assertEqual(parse_memory_limit('131072'), 131072)
        self.assertEqual(memory_limit_to_wasm_pages(131073, None, 'wasm'), 3)
        self.assertEqual(memory_limit_to_wasm_pages(262144, 4, 'wasm'), 4)
        self.assertEqual(memory_limit_to_wasm_pages(None, 7, 'wasm'), 7)

    def test_freestanding_rejection_names_the_call_chain(self):
        ir = checked(FIXTURES / 'freestanding-chain.uni')
        for engine in ENGINES:
            with self.subTest(engine=engine):
                with self.assertRaises(Fault) as caught:
                    self.build(engine, ir, self.directory / engine, profile='freestanding')
                diagnostic = caught.exception.diagnostic
                self.assertEqual(diagnostic.code, 'P001')
                self.assertIn('call chain: main -> middle -> leaf -> print', diagnostic.message)
                self.assertEqual(diagnostic.token.line, 2)

    def test_base_module_reaching_the_system_heap_is_rejected(self):
        ir = checked(FIXTURES / 'base-leak-main.uni')
        check_base_modules(ir)  # Not a base: module yet: admitted.
        leak = {'base:leak': 'tests/fixtures/profiles/base_leak.uni'}
        with self.assertRaises(Fault) as caught:
            check_base_modules(ir, leak)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, 'W701')
        self.assertIn('base:leak', diagnostic.message)
        self.assertRegex(diagnostic.message, r'call chain: main -> \S*padded -> \S*reserve -> buffer_fill$')
        self.assertEqual(Path(diagnostic.token.file), FIXTURES / 'base_leak.uni')
        # Every backend build runs the check, under every profile.
        original = resource_profile.BASE_MODULES
        resource_profile.BASE_MODULES = leak
        self.addCleanup(setattr, resource_profile, 'BASE_MODULES', original)
        for engine in ENGINES:
            with self.subTest(engine=engine), self.assertRaises(Fault) as caught:
                self.build(engine, ir, self.directory / engine)
            self.assertEqual(caught.exception.diagnostic.code, 'W701')

    def test_base_modules_build_freestanding(self):
        for name, path in resource_profile.BASE_MODULES.items():
            self.assertTrue((ROOT / path).is_file(), name)
        ir = checked(FIXTURES / 'base-slice.uni')
        self.assertTrue(any(str(fn.token.file) == str(ROOT / 'core' / 'views.uni') for fn in ir.functions.values()))
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                self.build(engine, ir, out, profile='freestanding')
                evidence = json.loads((out / 'module.profile.json').read_text())
                self.assertEqual((evidence['profile'], evidence['providers'], evidence['memory_bound']),
                                 ('freestanding', [], None))
                self.assertEqual(evidence['wasm']['imports'], 0)


if __name__ == '__main__':
    unittest.main()
