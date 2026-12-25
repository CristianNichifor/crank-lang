"""Public build selection, link commands and the files reported to callers."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build, native_call
from crank_lang.frontend.frontend import compile_source
# Bind native_build.run to the real function now: backend imports native_build
# lazily, so a first import under a patch of compiler_process.run would keep the mock.
from crank_lang.backends.c import native_build

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = 'export extern "C" fn twice(n: i32) -> i32 { return n * 2 }'
PROGRAM = LIBRARY + ' fn main() -> i32 { return twice(11) }'
EXECUTABLE = native_build.host_target().program_name
BINARIES = {EXECUTABLE, 'module.so', 'module.wasm'}


@unittest.skipUnless(shutil.which('clang'), 'Clang required for native builds')
class NativeArtifactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def cli(self, source, *args):
        path = self.directory / 'input.crk'
        path.write_text(source)
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', path, '-o',
                               self.directory / 'out', *args], capture_output=True, text=True, timeout=120)

    def test_exe_only_cli_runs_and_leaves_existing_library_untouched(self):
        dest = self.directory / 'out'
        dest.mkdir()
        (dest / 'module.so').write_bytes(b'previous build')
        result = self.cli(PROGRAM, '--target', 'native', '--native-artifact', 'exe', '--release')
        self.assertEqual(result.returncode, 0, result.stderr)
        reported = {Path(p).name for p in result.stdout.splitlines()}
        self.assertEqual(reported & BINARIES, {EXECUTABLE})
        self.assertEqual((dest / 'module.so').read_bytes(), b'previous build')
        self.assertEqual(subprocess.run([dest / EXECUTABLE], timeout=60).returncode, 22)

    def test_requested_link_steps_defaults_and_shared_export(self):
        for target, choice, source, expected in [
            ('native', None, PROGRAM, {EXECUTABLE, 'module.so'}),
            ('native', None, LIBRARY, {'module.so'}),
            ('native', 'exe', PROGRAM, {EXECUTABLE}),
            ('native', 'both', PROGRAM, {EXECUTABLE, 'module.so'}),
            ('both', 'exe', PROGRAM, {EXECUTABLE, 'module.wasm'}),
            ('both', 'shared', PROGRAM, {'module.so', 'module.wasm'}),
        ]:
            with self.subTest(target=target, choice=choice, source=source):
                _, _, checked, errors = compile_source(source)
                self.assertFalse(errors)
                with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                    with patch('crank_lang.backends.c.compiler_process.run', wraps=subprocess.run) as link:
                        artifacts, _ = build(checked, tmp, target, True, native_artifact=choice)
                    self.assertEqual({p.name for p in artifacts} & BINARIES, expected)
                    self.assertEqual({p.name for p in Path(tmp).iterdir()} & BINARIES, expected)
                    commands = [c.args[0] for c in link.call_args_list
                                if '-o' in c.args[0] and '-c' not in c.args[0]]
                    self.assertCountEqual([Path(c[c.index('-o') + 1]).name for c in commands], expected)
                    for args in commands:
                        self.assertIn('-O2' if '--target=wasm32' in args else '-O3', args)
                        self.assertEqual('-shared' in args, Path(args[-1]).name == 'module.so')
                    if 'module.so' in expected:
                        if sys.platform == 'win32':
                            # An in-process ctypes call keeps the DLL mapped and
                            # prevents removing this temporary directory.
                            script = ("from crank_lang.backends.c.backend import native_call; import sys; "
                                      "print(native_call(sys.argv[1], 'twice', ['5']))")
                            call = subprocess.run([sys.executable, '-c', script, tmp], cwd=ROOT, timeout=60,
                                                  capture_output=True, text=True, check=True)
                            self.assertEqual(call.stdout.strip(), '10')
                        else:
                            self.assertEqual(native_call(tmp, 'twice', ['5']), 10)

    def test_target_cpu_is_opt_in_and_keys_the_object_cache(self):
        _, _, checked, errors = compile_source(PROGRAM)
        self.assertFalse(errors)
        keys = {}
        for cpu in (None, 'x86-64' if platform.machine() in {'x86_64', 'AMD64'} else 'generic'):
            with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                with patch('crank_lang.backends.c.native_build.run', wraps=subprocess.run) as compile_:
                    build(checked, tmp, 'native', True, native_artifact='exe', target_cpu=cpu)
                commands = [c.args[0] for c in compile_.call_args_list if '-c' in c.args[0]]
                self.assertTrue(commands)
                flags = {a for c in commands for a in c if a.startswith(('-march=', '-mcpu='))}
                self.assertEqual(flags, set() if cpu is None else {flags and next(iter(flags))})
                if cpu is not None:
                    self.assertTrue(next(iter(flags)).endswith('=' + cpu))
                keys[cpu] = {p.name for p in (Path(tmp) / '.native-cache').glob('*.o')}
                self.assertEqual(subprocess.run([Path(tmp) / EXECUTABLE]).returncode, 22)
        self.assertTrue(all(keys.values()))
        self.assertFalse(set.intersection(*keys.values()))
        for target, optimize in (('wasm', True), ('native', False)):
            with self.subTest(target=target, optimize=optimize), self.assertRaises(ValueError):
                build(checked, self.directory / 'cpu', target, optimize, target_cpu='native')
        with self.assertRaises(ValueError):
            build(checked, self.directory / 'cpu', 'native', True, target_cpu='-O0')

    def test_invalid_cli_combinations_fail_before_output(self):
        for source, args, diagnostic in [
            (LIBRARY, ['--target', 'native', '--native-artifact', 'exe'], 'main'),
            (LIBRARY, ['--target', 'both', '--native-artifact', 'both'], 'main'),
            (PROGRAM, ['--target', 'wasm', '--native-artifact', 'shared'], '--native-artifact'),
            (PROGRAM, ['--target', 'wasm', '--wasm-backend', 'direct', '--native-artifact', 'exe'],
             '--native-artifact'),
            (PROGRAM, ['--native-artifact', 'invalid'], 'invalid choice'),
        ]:
            with self.subTest(args=args):
                result = self.cli(source, *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stderr)
                self.assertFalse((self.directory / 'out').exists())

    def test_invalid_api_selection_fails_before_link(self):
        _, _, checker, _ = compile_source(LIBRARY)
        for target, choice in [('native', 'dll'), ('native', 'exe'), ('both', 'both'),
                               ('wasm', 'shared'), ('invalid', None)]:
            with self.subTest(target=target, choice=choice), patch('crank_lang.backends.c.compiler_process.run') as link:
                with self.assertRaises(ValueError):
                    build(checker, self.directory / 'out', target, native_artifact=choice)
                link.assert_not_called()
