"""The native read-pair opt-in is scoped to one build and grants no authority."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/task-file-read-branches.crk'


class ParallelFileReadsCliTests(unittest.TestCase):
    def build(self, source, output, *flags):
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', source, *flags, '-o', output],
                              cwd=output.parent, capture_output=True, text=True, timeout=120)

    def test_incompatible_requests_do_not_emit_artifacts(self):
        cases = [('native', ()), ('native', ('--threads', '1')), ('native', ('--threads', '2147483648')),
                 ('native', ('--threads', '2', '--memory-limit', '1MiB')),
                 ('native', ('--threads', '2', '--emit', 'c')),
                 ('native', ('--threads', '2', '--profile', 'freestanding')),
                 ('wasm', ('--threads', '2')), ('both', ('--threads', '2'))]
        if sys.platform not in ('linux', 'darwin', 'win32'):
            cases.append(('native', ('--threads', '2')))
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'out'
            for target, flags in cases:
                with self.subTest(target=target, flags=flags):
                    run = self.build(FIXTURE, output, '--target', target, '--parallel-file-reads', *flags)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn('--parallel-file-reads', run.stderr)
                    self.assertFalse(output.exists())

    def test_permissions_are_still_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / 'main.crk'
            source.write_bytes(FIXTURE.read_bytes())
            for allowed, denied in (('files', 'threads'), ('threads', 'files')):
                with self.subTest(denied=denied):
                    (folder / 'crank.toml').write_text(f'[permissions]\nproject = ["output","anywhere","{allowed}"]\n')
                    run = self.build(source, folder / 'out', '--target', 'native', '--threads', '2',
                                     '--parallel-file-reads')
                    self.assertEqual(run.returncode, 1)
                    self.assertIn(f'error[E410]: project uses {denied}', run.stderr)
                    self.assertFalse((folder / 'out').exists())

    def test_denied_permissions_precede_platform_refusal(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / 'main.crk'
            source.write_bytes(FIXTURE.read_bytes())
            output = folder / 'out'
            for grants, denied in (('"threads"', 'files'), ('"files"', 'threads'), ('"files","threads"', None)):
                with self.subTest(grants=grants):
                    (folder / 'crank.toml').write_text(f'[permissions]\nproject = ["output","anywhere",{grants}]\n')
                    _, checker, diagnostics, _ = compile_path(source, target='native')
                    self.assertFalse(diagnostics)
                    with patch.object(backend, 'sys', platform='freebsd'):
                        if denied:
                            with self.assertRaises(Fault) as caught:
                                backend.build(checker, output, target='native', parallel_file_threads=2)
                            self.assertEqual(caught.exception.diagnostic.code, 'E410')
                            self.assertIn(f'project uses {denied}', caught.exception.diagnostic.message)
                        else:
                            with self.assertRaisesRegex(ValueError, 'requires Linux, macOS or Windows'):
                                backend.build(checker, output, target='native', parallel_file_threads=2)
                    self.assertFalse(output.exists())

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'hosted Linux and macOS')
    def test_build_cache_and_thread_budget_are_scoped(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE, target='native')
        self.assertFalse(diagnostics)
        with tempfile.TemporaryDirectory() as temp, patch.object(backend, 'NATIVE_THREADS', 1):
            output = Path(temp)
            for threads in (2, None, 3):
                with self.subTest(threads=threads):
                    backend.build(checker, output, target='native', native_artifact='exe',
                                  parallel_file_threads=threads, build_facts=True)
                    facts = json.loads((output / 'build.json').read_text())
                    self.assertEqual(backend.NATIVE_THREADS, 1)
                    self.assertIn(f'-DUNI_THREADS={threads or 1}', facts['compile'])
                    source = (output / 'module.c').read_text()
                    self.assertNotIn('uni_task_file_requested', source)
                    self.assertEqual('uni_task_file_pair(' in source, bool(threads))
                    self.assertEqual(len(facts.get('guarded_file_reads', [])), 4 if threads else 0)
