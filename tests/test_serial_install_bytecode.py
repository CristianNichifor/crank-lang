"""Opt-in bytecode prewarming at installation: validated, relocatable and never trusted over source."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import install

PROGRAM = 'fn main() { print(40 + 2) }\n\ntest "answer" { assert_equal(40 + 2, 42) }\n'

# Runs the installed launcher in this process and reports every source the
# interpreter compiled from the installation. Bytecode that is loaded compiles nothing.
PROBE = '''import json, os, runpy, sys
root, report, sys.argv = sys.argv[1], sys.argv[2], [os.path.join(sys.argv[1], 'crank'), *sys.argv[3:]]
compiled = []
def hook(event, args):
    if event == 'compile' and isinstance(args[1], str) and args[1].startswith(root + os.sep):
        compiled.append(os.path.relpath(args[1], root).replace(os.sep, '/'))
sys.addaudithook(hook)
status = 0
try:
    runpy.run_path(sys.argv[0], run_name='__main__')
except SystemExit as stop:
    status = stop.code or 0
loaded = sorted(m.__spec__.origin for m in list(sys.modules.values())
                if getattr(getattr(m, '__spec__', None), 'origin', None) and m.__spec__.origin.startswith(root + os.sep))
import crank
with open(report, 'w', encoding='utf-8') as out:
    json.dump({'compiled': sorted(compiled), 'loaded': len(loaded), 'doc': crank.__doc__,
               'code': crank.evaluate.__code__.co_filename, 'file': crank.__file__}, out)
sys.exit(status)
'''


def inventory(folder):
    """Every path under folder with the digest of its bytes."""
    return {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            for path in sorted(folder.rglob('*'))}


def lock(folder):
    """Make an installation read-only; the returned call makes it removable again."""
    paths = [folder, *folder.rglob('*')]
    for path in paths:
        path.chmod(0o555 if path.is_dir() else 0o444)

    def unlock():
        for path in paths:
            path.chmod(0o755 if path.is_dir() else 0o644)
    return unlock


@unittest.skipUnless((install.ROOT / '.git').exists(), 'installer uses the current commit')
class InstallBytecodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.home = Path(temp.name).resolve()
        cls.plain = install.install(cls.home / 'plain')
        # Through the command line, with settings that must not move or rename the files.
        cls.prefix = cls.home / 'prefix'
        # Without PYTHONDONTWRITEBYTECODE Python keeps the -O bytecode of its own library there, where it has none yet.
        env = dict(os.environ, PYTHONPYCACHEPREFIX=str(cls.prefix), SOURCE_DATE_EPOCH='1', PYTHONDONTWRITEBYTECODE='1')
        env.pop('PYTHONPATH', None)
        result = subprocess.run([sys.executable, '-O', install.ROOT / 'scripts/install.py', '--prewarm-bytecode',
                                 cls.home / 'warm'], env=env, text=True, capture_output=True, timeout=300)
        assert result.returncode == 0, result.stderr
        cls.warm = cls.home / 'warm'
        assert Path(result.stdout.strip()) == cls.warm / 'crank'
        (cls.home / 'probe.py').write_text(PROBE, encoding='utf-8')
        cls.env = {name: value for name, value in os.environ.items()
                   if name not in ('PYTHONPATH', 'PYTHONPYCACHEPREFIX', 'PYTHONDONTWRITEBYTECODE', 'PYTHONOPTIMIZE')}

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=self.home)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'main.crk').write_text(PROGRAM, encoding='utf-8')

    def copy(self, source, name='tools moved'):
        """A relocated installation: new directory, new timestamps, the same bytes."""
        return Path(shutil.copytree(source, self.root / name, copy_function=shutil.copyfile))

    def crank(self, tools, *args, status=0, flags=()):
        report = self.root / 'report.json'
        result = subprocess.run([sys.executable, *flags, self.home / 'probe.py', tools, report, *args],
                                cwd=self.root, env=self.env, text=True, capture_output=True, timeout=300)
        self.assertEqual(result.returncode, status, (args, result.stdout, result.stderr))
        return result.stdout, json.loads(report.read_text(encoding='utf-8'))

    def test_default_install_stays_source_only(self):
        self.assertEqual([p for p in self.plain.rglob('*') if p.name == '__pycache__' or p.suffix == '.pyc'], [])
        sources = inventory(self.plain)
        self.assertEqual({name: digest for name, digest in inventory(self.warm).items()
                          if '__pycache__' not in name.split('/')}, sources)
        self.assertEqual((self.warm / 'REVISION').read_text(), (self.plain / 'REVISION').read_text())

    def test_every_source_has_one_checked_hash_file_for_this_interpreter(self):
        self.assertFalse(self.prefix.exists())
        sources = sorted(self.warm.rglob('*.py'))
        self.assertGreater(len(sources), 100)
        expected = set()
        for source in sources:
            cached = source.parent / '__pycache__' / f'{source.name[:-3]}.{sys.implementation.cache_tag}.pyc'
            expected.add(cached)
            with self.subTest(source=source.relative_to(self.warm).as_posix()):
                data = cached.read_bytes()
                self.assertEqual(data[:4], importlib.util.MAGIC_NUMBER)
                # Hash-based with check_source set: the importer hashes the source before use.
                self.assertEqual(int.from_bytes(data[4:8], 'little'), 0b11)
                self.assertEqual(data[8:16], importlib.util.source_hash(source.read_bytes()))
        with patch.object(sys, 'pycache_prefix', None):
            self.assertEqual({Path(importlib.util.cache_from_source(str(s), optimization='')) for s in sources}, expected)
        self.assertEqual({p for p in self.warm.rglob('*') if '__pycache__' in p.parts and p.is_file()}, expected)

    @unittest.skipIf(os.name == 'nt' or getattr(os, 'geteuid', lambda: 1)() == 0, 'needs enforced POSIX permissions')
    def test_relocated_read_only_install_loads_bytecode_and_writes_nothing(self):
        moved = self.copy(self.warm)
        self.addCleanup(lock(moved))
        before = inventory(moved)
        output, report = self.crank(moved, 'run', 'main.crk')
        self.assertEqual(output.strip(), '42')
        # Only the launcher script, which no interpreter caches, came from source.
        self.assertEqual(report['compiled'], ['crank'])
        self.assertGreater(report['loaded'], 20)
        # Loaded code names the sources where they now are, not where they were installed.
        self.assertEqual(Path(report['code']), moved / 'crank.py')
        self.assertEqual(Path(report['file']), moved / 'crank.py')
        self.crank(moved, 'test', 'main.crk')
        self.crank(moved, 'check', 'main.crk')
        self.assertEqual(inventory(moved), before)

    @unittest.skipIf(os.name == 'nt' or getattr(os, 'geteuid', lambda: 1)() == 0, 'needs enforced POSIX permissions')
    def test_read_only_source_install_and_unmatched_interpreters_compile_sources(self):
        foreign = self.copy(self.warm, 'other interpreter')
        for cached in list(foreign.rglob('*.pyc')):
            cached.rename(cached.with_name(cached.name.replace(sys.implementation.cache_tag, 'otherpython-00')))
        for tools, flags in ((self.copy(self.plain, 'plain moved'), ()), (foreign, ()),
                             (self.copy(self.warm, 'optimized'), ('-O',))):
            with self.subTest(tools=tools.name):
                self.addCleanup(lock(tools))
                before = inventory(tools)
                output, report = self.crank(tools, 'run', 'main.crk', flags=flags)
                self.assertEqual(output.strip(), '42')
                self.assertGreater(len(report['compiled']), 20)
                self.assertEqual(len(report['compiled']), report['loaded'] + 1)
                self.assertEqual(inventory(tools), before)

    def test_changed_source_with_kept_size_and_time_is_compiled_again(self):
        for locked in (False, True):
            if locked and (os.name == 'nt' or getattr(os, 'geteuid', lambda: 1)() == 0):
                continue
            with self.subTest(locked=locked):
                moved = self.copy(self.warm, f'edited {locked}')
                source = moved / 'crank.py'
                cached = source.parent / '__pycache__' / f'crank.{sys.implementation.cache_tag}.pyc'
                stale = cached.read_bytes()
                original, previous = source.read_bytes(), source.stat()
                changed = original.replace(b'"""The Crank command line', b'"""The Krank command line', 1)
                self.assertNotEqual(changed, original)
                self.assertEqual(len(changed), len(original))
                source.write_bytes(changed)
                # A timestamp check would accept the old file: same size, same time.
                os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                if locked:
                    self.addCleanup(lock(moved))
                output, report = self.crank(moved, 'run', 'main.crk')
                self.assertEqual(output.strip(), '42')
                self.assertTrue(report['doc'].startswith('The Krank'), report['doc'])
                self.assertEqual(report['compiled'], ['crank', 'crank.py'])
                data = cached.read_bytes()
                if locked:
                    self.assertEqual(data, stale)
                    self.assertEqual(self.crank(moved, 'run', 'main.crk')[1]['compiled'], ['crank', 'crank.py'])
                else:
                    # The importer replaced the file and kept it checked against the source.
                    self.assertEqual(int.from_bytes(data[4:8], 'little'), 0b11)
                    self.assertEqual(data[8:16], importlib.util.source_hash(changed))
                    self.assertEqual(self.crank(moved, 'run', 'main.crk')[1]['compiled'], ['crank'])

    def test_damaged_bytecode_falls_back_to_source(self):
        moved = self.copy(self.warm)
        cached = moved / '__pycache__' / f'crank.{sys.implementation.cache_tag}.pyc'
        data = cached.read_bytes()
        for name, damaged in (('magic', b'\0\0\0\0' + data[4:]), ('hash', data[:8] + bytes(8) + data[16:]),
                              ('short', data[:10])):
            with self.subTest(damage=name):
                cached.write_bytes(damaged)
                output, report = self.crank(moved, 'run', 'main.crk')
                self.assertEqual(output.strip(), '42')
                self.assertEqual(report['compiled'], ['crank', 'crank.py'])

    def test_strict_semantic_bootstrap_still_compiles_pinned_sources(self):
        moved = self.copy(self.warm)
        before = inventory(moved)
        client = self.root / 'client.py'
        client.write_text(textwrap.dedent('''
            import sys
            from pathlib import Path
            from crank_lang.incremental.semantic_session import SemanticSession
            from crank_lang.incremental import compiler_bootstrap as bootstrap
            session = SemanticSession()
            first = session.compile(Path(__file__).parent / 'main.crk')
            session.compile(Path(__file__).parent / 'main.crk')
            assert (session.hits, session.misses) == (1, 1), (session.hits, session.misses)
            compiler = [m for name, m in sys.modules.items()
                        if name.split('.')[0] == 'crank_lang' and '.' in name and m is not bootstrap
                        and getattr(m, '__file__', None)]
            assert len(compiler) > 20, len(compiler)
            unpinned = [m.__name__ for m in compiler if type(m.__loader__).__name__ != '_PinnedLoader']
            assert not unpinned, unpinned
            print(len(first.functions))
        '''), encoding='utf-8')
        command = [sys.executable, '-I', '-S', moved / 'crank_lang/incremental/compiler_bootstrap.py', client]
        result = subprocess.run(command, cwd=self.root, text=True, capture_output=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(inventory(moved), before)
        # The pinned loader also refuses a source that no longer matches, bytecode or not.
        source = moved / 'crank_lang/semantics/origins.py'
        source.write_bytes(source.read_bytes() + b'\n# drift\n')
        ordinary = subprocess.run([sys.executable, '-I', '-S', '-c',
                                   'import sys; sys.path.insert(0, sys.argv[1]); '
                                   'from crank_lang.incremental.semantic_session import SemanticSession; SemanticSession()',
                                   moved], cwd=self.root, text=True, capture_output=True, timeout=300)
        self.assertNotEqual(ordinary.returncode, 0)
        self.assertIn('strict source bootstrap', ordinary.stderr)

    def test_failed_prewarm_leaves_no_installation(self):
        checkout = self.root / 'source'
        (checkout / '.git').mkdir(parents=True)
        dest = self.root / 'install here'

        def archive(body):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w') as bundle:
                member = tarfile.TarInfo('crank.py')
                member.size = len(body)
                bundle.addfile(member, io.BytesIO(body))
            return data.getvalue()

        def attempt(body, error, **options):
            with patch.object(install, 'ROOT', checkout), \
                    patch.object(install, 'git', side_effect=[b'abc', archive(body)]):
                if error is None:
                    return install.install(dest, **options)
                with self.assertRaises(error):
                    install.install(dest, **options)
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['main.crk', 'source'])

        attempt(b'def broken(:\n', py_compile.PyCompileError, prewarm_bytecode=True)
        with patch.object(sys.implementation, 'cache_tag', None):
            attempt(b'VALUE = 1\n', ValueError, prewarm_bytecode=True)
        # A file the importer would not check against its source is refused, not installed.
        compile_file = py_compile.compile
        for mode in (py_compile.PycInvalidationMode.UNCHECKED_HASH, py_compile.PycInvalidationMode.TIMESTAMP):
            def unchecked(*args, mode=mode, **options):
                return compile_file(*args, **{**options, 'invalidation_mode': mode})
            with self.subTest(mode=mode.name), patch.object(py_compile, 'compile', unchecked):
                attempt(b'VALUE = 1\n', ValueError, prewarm_bytecode=True)
        # The same source installs without the option, which never compiles it.
        target = attempt(b'def broken(:\n', None)
        self.assertEqual(sorted(p.name for p in target.iterdir()), ['REVISION', 'crank.py'])


if __name__ == '__main__':
    unittest.main()
