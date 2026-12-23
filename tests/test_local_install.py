"""Install a committed checkout and use it after relocating the whole toolchain."""
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import install

PROGRAM = '''import "base:mem"
import "core:option"

fn answer() -> mem.Error!i32 {
    mut heap = system_allocator()
    let values = try buffer.fill(mut heap, 2, 21 as i32)
    let pair = option.Option(i32).Some(values[0] + values[1])
    match pair {
        option.Option.Some(n) { return n }
        option.Option.None { return 0 }
    }
}

fn main() { print(answer() catch 0) }

test "answer" { assert_equal(try answer(), 42) }
'''


class LocalInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.dest = self.root / 'install here'

    def test_existing_paths_are_preserved(self):
        self.dest.mkdir()
        with self.assertRaises(ValueError):
            install.install(self.dest)
        marker = self.dest / 'marker'
        marker.write_bytes(b'keep')
        with self.assertRaises(ValueError):
            install.install(self.dest)
        self.assertEqual(marker.read_bytes(), b'keep')
        with self.assertRaises(ValueError):
            install.install(install.ROOT / 'nested-install')

    def test_failed_install_removes_staging(self):
        source = self.root / 'source'
        (source / '.git').mkdir(parents=True)
        for name, kind in [('core/../../escape', tarfile.REGTYPE), ('core/link', tarfile.SYMTYPE)]:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w') as archive:
                archive.addfile(tarfile.TarInfo('crank'))
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = 'outside'
                archive.addfile(member)
            with self.subTest(name=name), patch.object(install, 'ROOT', source), \
                    patch.object(install, 'git', side_effect=[b'abc', data.getvalue()]):
                with self.assertRaises(ValueError):
                    install.install(self.dest)
                self.assertEqual(list(self.root.iterdir()), [source])

    @unittest.skipUnless((install.ROOT / '.git').exists(), 'requires a Git checkout')
    def test_relocated_install(self):
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)

        def run(*cmd, cwd=self.root):
            result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, (cmd, result.stdout, result.stderr))
            return result.stdout.strip()

        # Exercise Git for Windows line endings even on Unix runners.
        with patch.dict(env, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.autocrlf',
                        GIT_CONFIG_VALUE_0='true'):
            run(sys.executable, install.ROOT / 'scripts/install.py', self.dest)
        moved = self.dest.rename(self.root / 'new location')
        self.assertEqual((moved / 'REVISION').read_text().strip(),
                         install.git('rev-parse', 'HEAD').decode().strip())
        self.assertFalse((moved / '.git').exists())
        self.assertFalse((moved / 'outputs').exists())
        self.assertEqual((moved / 'LICENSE-UNICODE').read_bytes(),
                         install.git('show', 'HEAD:LICENSE-UNICODE'))
        for tool in ('crank-gdb.py', 'wasm_debug/session.mjs'):
            self.assertTrue((moved / 'tools' / tool).is_file(), tool)
        run(sys.executable, '-m', 'tools.wasm_debug', '--help', cwd=moved)
        (self.root / 'main.crk').write_text(PROGRAM, encoding='utf-8')
        cli = [sys.executable, moved / 'crank']
        if os.name == 'posix':
            self.assertTrue(os.access(moved / 'crank', os.X_OK))
        run(*cli, 'fmt', '--check', 'main.crk')
        run(*cli, 'check', 'main.crk')
        self.assertEqual(run(*cli, 'run', 'main.crk'), b'42')
        run(*cli, 'build', 'main.crk', '--target', 'native', '--native-artifact', 'exe', '-o', 'out')
        exe = 'program.exe' if os.name == 'nt' else 'program'
        self.assertEqual(run(self.root / 'out' / exe), b'42')
        run(*cli, 'test', 'main.crk', '--backend', 'all')

    @unittest.skipUnless((install.ROOT / '.git').exists(), 'installer uses the current commit')
    def test_installed_migration_walkthrough(self):
        install.install(self.dest)
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)

        def cli(*args):
            result = subprocess.run([sys.executable, self.dest / 'crank', *args], cwd=self.root,
                                    env=env, capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
            return result.stdout.strip()

        guide = (install.ROOT / 'docs/guides/migration.md').read_text(encoding='utf-8')
        source = guide.split('```crk test\n', 1)[1].split('```', 1)[0].encode()
        main = self.root / 'main.crk'
        main.write_bytes(source)
        (self.root / 'before.crk').write_bytes(source)
        self.assertEqual(cli('run', main), b'42')
        rewrite = ('fix', 'type-arguments', main)
        cli(*rewrite, '--diff')
        self.assertEqual(main.read_bytes(), source)
        cli(*rewrite)
        self.assertIn(b'print(identity(n))', main.read_bytes())
        cli(*rewrite, '--check')
        cli('fmt', '--check', main)
        self.assertIn(b'unchanged', cli('api', main, '--compare', 'before.crk', '--effects'))
        cli('test', main)
        self.assertEqual(cli('run', main), b'42')

    @unittest.skipUnless((install.ROOT / '.git').exists() and shutil.which('node') and
                         (shutil.which('llvm-dwarfdump') or shutil.which('llvm-dwarfdump-22')),
                         'requires Git checkout, Node and llvm-dwarfdump')
    def test_installed_wasm_debugger(self):
        install.install(self.dest)
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        out = self.root / 'debug build'
        example = self.dest / 'examples/function-values.crk'
        subprocess.run([sys.executable, self.dest / 'crank', 'build', example, '--target', 'wasm',
                        '--wasm-backend', 'direct', '--dwarf', '-o', out],
                       env=env, cwd=self.root, timeout=120, check=True, capture_output=True)
        result = subprocess.run([sys.executable, '-m', 'tools.wasm_debug', out,
                                 '-b', 'function-values.crk:20'], cwd=self.dest, env=env,
                                input=b'print x\nquit\n', capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'x i32 = 3', result.stderr)

    @unittest.skipUnless((install.ROOT / '.git').exists(), 'installer uses the current commit')
    def test_installed_workspace_uses_member_entries_and_native_limits(self):
        install.install(self.dest)
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        (self.root / 'crank.toml').write_text('[workspace]\nmembers = ["left", "right"]\n')
        for index, name in enumerate(('left', 'right'), 1):
            project = self.root / name
            (project / 'src').mkdir(parents=True)
            (project / 'crank.toml').write_text(
                '[build]\nentry = "src/app.crk"\nprofile = "bounded"\n'
                f'[target.native]\nmemory-limit = "{index}MiB"\n')
            (project / 'main.crk').write_text('fn main() -> i32 { return 7 }\n')
            (project / 'src/app.crk').write_text(
                f'fn main() {{ print({index}) }}\n\ntest "member" {{ assert(true) }}\n')

        def workspace(*args):
            result = subprocess.run([sys.executable, self.dest / 'crank', 'workspace', *args],
                                    cwd=self.root, env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
            return result.stdout

        workspace('check')
        self.assertEqual(workspace('run').splitlines(), ['1', '2'])
        workspace('test')
        workspace('build', '--target', 'native', '-o', 'out')
        docs = json.loads(workspace('doc', '--json'))
        self.assertEqual([m['member'] for m in docs['members']], ['left', 'right'])
        for flags, limits in (([], [1, 2]), (['--profile', 'bounded', '--memory-limit', '16MiB'], [16, 16])):
            report = json.loads(workspace('bench', '--repeat', '1', '--json', *flags))
            self.assertTrue(report['ok'])
            self.assertEqual([m['result']['memory_limit'] for m in report['members']],
                             [limit << 20 for limit in limits])
