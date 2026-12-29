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

from crank_lang.tooling import diagnostic_explanations as explanations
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

    def test_installed_pages_are_the_ones_explanations_name(self):
        self.assertEqual(sorted(install.DOCS), explanations.references())
        for page in install.DOCS:
            self.assertTrue((install.ROOT / page).is_file(), page)

    def test_only_listed_pages_are_unpacked(self):
        page = 'docs/reference/stored-views.md'
        for name, kind, accepted in [
                (page, tarfile.REGTYPE, True), ('docs/reference', tarfile.DIRTYPE, True),
                ('docs/README.md', tarfile.REGTYPE, False), ('docs/guides', tarfile.DIRTYPE, False),
                ('docs', tarfile.REGTYPE, False), (page, tarfile.DIRTYPE, False),
                (page + '/extra.md', tarfile.REGTYPE, False), ('docs/reference/../../crank', tarfile.REGTYPE, False)]:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w') as archive:
                member = tarfile.TarInfo(name)
                member.type = kind
                archive.addfile(member)
            folder = self.root / f'stage {len(list(self.root.iterdir()))}'
            (folder / 'docs/reference').mkdir(parents=True)
            with self.subTest(name=name, kind=kind):
                if accepted:
                    if kind == tarfile.DIRTYPE:
                        (folder / name).rmdir()
                    install.unpack(data.getvalue(), folder)
                    self.assertTrue((folder / name).exists())
                else:
                    with self.assertRaises(ValueError):
                        install.unpack(data.getvalue(), folder)
                    self.assertEqual([p.name for p in folder.rglob('*')], ['docs', 'reference'])

    @unittest.skipUnless((install.ROOT / '.git').exists(), 'installer uses the current commit')
    def test_relocated_explanations_name_installed_pages(self):
        install.install(self.dest)
        moved = self.dest.rename(self.root / 'moved tools')
        catalogue = 'crank_lang/tooling/diagnostic_explanations.py'
        if (moved / catalogue).read_bytes() != (install.ROOT / catalogue).read_bytes():
            # The installer archives HEAD. Carry an uncommitted catalogue so this
            # test covers the lookup under review with the pages HEAD installs.
            shutil.copyfile(install.ROOT / catalogue, moved / catalogue)
        pages = sorted(p.relative_to(moved).as_posix() for p in (moved / 'docs').rglob('*') if p.is_file())
        self.assertEqual(pages, sorted(install.DOCS))
        for page in pages:
            self.assertEqual((moved / page).read_bytes(), install.git('show', f'HEAD:{page}'), page)
        project = self.root / 'project'
        project.mkdir()
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)

        def run(*cmd, status=0):
            result = subprocess.run([sys.executable, *cmd], cwd=project, env=env, text=True,
                                    capture_output=True, timeout=120)
            self.assertEqual(result.returncode, status, (cmd, result.stdout, result.stderr))
            return result.stdout

        # Every code the installed catalogue can answer, in one process.
        entries = json.loads(run('-c', '''import json, sys
sys.path.insert(0, sys.argv[1])
from crank_lang.tooling import diagnostic_explanations as e
from crank_lang.interpreter.runtime import RAW_ACCESS_TRAPS
codes = {*e.registry((e.ROOT / e.REGISTRY).read_text(encoding="utf-8")), *e.MEANINGS, *e.GUIDANCE, *RAW_ACCESS_TRAPS}
print(json.dumps({"root": str(e.ROOT), "entries": [e.lookup(code) for code in sorted(codes)]}))
''', moved))
        self.assertEqual(Path(entries['root']), moved)
        self.assertGreater(len(entries['entries']), 150)
        for entry in entries['entries']:
            with self.subTest(code=entry['code']):
                self.assertTrue(entry['ok'], entry)
                self.assertTrue(entry['summary'])
                self.assertIn(entry['reference'], install.DOCS)
                self.assertTrue((moved / entry['reference']).is_file())

        # From a failing check in a project elsewhere to a page that opens.
        source = install.ROOT / 'tests/reject/views-split-mut-local-whole.crk'
        (project / 'main.crk').write_bytes(source.read_bytes())
        code = json.loads(run(moved / 'crank', 'check', '--json', 'main.crk', status=1))['issues'][0]['code']
        self.assertEqual(code, 'E172')
        entry = json.loads(run(moved / 'crank', '--explain', code, '--json'))
        self.assertEqual(entry['reference'], 'docs/reference/stored-views.md')
        for code, reference in ((code.lower(), entry['reference']), ('W001', explanations.REGISTRY)):
            with self.subTest(code=code):
                lines = run(moved / 'crank', '--explain', code).splitlines()
                self.assertTrue(lines[-1].startswith('See '), lines)
                page = Path(lines[-1][len('See '):])
                self.assertTrue(page.is_absolute(), page)
                self.assertTrue(page.is_file(), page)
                self.assertEqual(page, moved / reference)
        self.assertFalse((project / 'docs').exists())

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
        build = [*cli, 'build', 'main.crk', '--target', 'native', '--native-artifact', 'exe', '-o', 'out']
        exe = self.root / 'out' / ('program.exe' if os.name == 'nt' else 'program')
        run(*build)
        self.assertEqual(run(exe), b'42')
        run(*cli, 'test', 'main.crk', '--backend', 'all')

        # Keep the source length and output directory unchanged across the edit
        # and its reversal. Both the installed compiler and the executable must
        # see each new value, including the original one when we return to it.
        for value in (23, 21):
            edited = PROGRAM.replace('21 as i32', f'{value} as i32').replace('42', str(value * 2))
            (self.root / 'main.crk').write_text(edited, encoding='utf-8')
            run(*build)
            expected = str(value * 2).encode()
            self.assertEqual(run(exe), expected)
            self.assertEqual(run(*cli, 'run', 'main.crk'), expected)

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

    def check_member_environment(self, root, moved, env):
        """Inspect the same workspace from the checkout and its relocated installation."""
        tools = self.root / 'host tools'
        tools.mkdir()
        expected_node = {'path': None, 'version': None}
        if os.name == 'posix':
            node = tools / 'node'
            node.write_text('#!/bin/sh\n[ "$1" = --version ] || exit 1\necho "test node"\n')
            node.chmod(0o755)
            expected_node = {'path': str(node), 'version': 'test node'}
        member = root / 'right'

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in root.rglob('*')}

        before = snapshot()
        reports = []
        for tool, source in ((install.ROOT, 'checkout'), (moved, 'install')):
            def inspect(*args):
                run = subprocess.run([sys.executable, tool / 'crank', *args, '--json'],
                                     cwd=member / 'src', env=dict(env, PATH=str(tools)),
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, (args, run.stderr))
                return json.loads(run.stdout)

            # Override the member's ../left/src collection relative to the invocation directory.
            data = inspect('env', '--target', 'native', '--collection', 'shared=../../left')
            # The installer archives HEAD. Uncommitted core edits may change the checkout digest.
            version = data.pop('toolchain')
            self.assertEqual(version, inspect('version'))
            self.assertEqual(version['source'], source)
            self.assertEqual(version['revision'], (moved / 'REVISION').read_text().strip())
            self.assertEqual(snapshot(), before)
            reports.append(data)
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(data['manifest'], str(member / 'crank.toml'))
        self.assertEqual(data['entry'], str(member / 'src/app.crk'))
        self.assertEqual(data['collections'], {'project': str(member), 'shared': str(root / 'left')})
        self.assertEqual((data['profile'], data['memory_limit']), ('bounded', 2 << 20))
        self.assertEqual(data['sources']['memory_limit'], 'target.native')
        self.assertEqual(data['tools']['node'], expected_node)
        self.assertEqual(data['tools']['clang'], {'path': None, 'version': None})

    @unittest.skipUnless((install.ROOT / '.git').exists(), 'installer uses the current commit')
    def test_installed_workspace_uses_member_entries_and_native_limits(self):
        install.install(self.dest)
        moved = self.dest.rename(self.root / 'new location')
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        if os.name == 'posix':
            env['PATH'] = os.pathsep.join((str(moved), env.get('PATH', os.defpath)))
            self.assertEqual(shutil.which('crank', path=env['PATH']), str(moved / 'crank'))
            cli = ['crank']
        else:
            cli = [sys.executable, moved / 'crank']
        root = self.root / 'workspace'
        root.mkdir()
        (root / 'crank.toml').write_text('[workspace]\nmembers = ["left", "right"]\n')
        for index, name in enumerate(('left', 'right'), 1):
            project = root / name
            (project / 'src').mkdir(parents=True)
            # An unchanged consumer must also see edits across the collection boundary.
            collection = '[collections]\nshared = "../left/src"\n' if name == 'right' else ''
            shared = 'import "shared:leaf" as provider\n' if name == 'right' else ''
            values = 'value(), provider.value()' if name == 'right' else 'value()'
            (project / 'crank.toml').write_text(
                '[build]\nentry = "src/app.crk"\nprofile = "bounded"\n'
                f'[target.native]\nmemory-limit = "{index}MiB"\n{collection}')
            (project / 'main.crk').write_text('fn main() -> i32 { return 7 }\n')
            (project / 'src/leaf.crk').write_text(f'pub fn value() -> i32 {{ return {index} }}\n')
            (project / 'src/app.crk').write_text(
                'import leaf.{value}\n'
                f'{shared}\nfn main() {{ print({values}) }}\n'
                'test "member" { assert(value() > 0) }\n')

        def workspace(*args):
            result = subprocess.run([*cli, 'workspace', *args], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
            return result.stdout

        def lock_consumer():
            result = subprocess.run([*cli, 'lock'], cwd=root / 'right', env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            return (root / 'right/crank.lock').read_bytes()

        self.check_member_environment(root, moved, env)
        initial_pin = lock_consumer()
        workspace('check')
        self.assertEqual(workspace('run').splitlines(), ['1', '2 1'])
        workspace('test')
        executable = 'program.exe' if os.name == 'nt' else 'program'

        def check_build(left):
            workspace('build', '--target', 'native', '-o', 'out')
            for name, expected in (('left', left), ('right', f'2 {left}')):
                path = root / 'out' / name / executable
                result = subprocess.run([path], cwd=root, env=env, text=True,
                                        capture_output=True, timeout=120, check=True)
                self.assertEqual(result.stdout.strip(), expected, path)

        check_build('1')
        leaf = root / 'left/src/leaf.crk'
        original = leaf.read_bytes()
        leaf.write_bytes(original.replace(b'return 1', b'return 3'))
        self.assertNotEqual(lock_consumer(), initial_pin)
        check_build('3')
        leaf.write_bytes(original)
        self.assertEqual(lock_consumer(), initial_pin)
        check_build('1')
        docs = json.loads(workspace('doc', '--json'))
        self.assertEqual([m['member'] for m in docs['members']], ['left', 'right'])
        for flags, limits in (([], [1, 2]), (['--profile', 'bounded', '--memory-limit', '16MiB'], [16, 16])):
            report = json.loads(workspace('bench', '--repeat', '1', '--json', *flags))
            self.assertTrue(report['ok'])
            self.assertEqual([m['result']['memory_limit'] for m in report['members']],
                             [limit << 20 for limit in limits])
