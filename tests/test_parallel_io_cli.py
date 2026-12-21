"""Hosted mixed I/O requires an explicit build request and existing project rights."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/support/parallel-io.crk'


class ParallelIOCliTests(unittest.TestCase):
    def build(self, source, output, *flags, target='native'):
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '--target', target,
                               '-o', output, *flags], cwd=output.parent, capture_output=True,
                              text=True, timeout=120)

    def test_incompatible_requests_do_not_emit_artifacts(self):
        cases = [('wasm', ()), ('both', ()), ('native', ('--wasm-backend', 'direct')),
                 ('native', ('--emit', 'c')), ('native', ('--profile', 'freestanding')),
                 ('native', ('--memory-limit', '1MiB')), ('native', ('--parallel-file-reads',)),
                 ('native', ('--parallel-file-writes',)), ('native', ('--file-read-deadlines',))]
        if sys.platform not in ('linux', 'darwin', 'win32'):
            cases.append(('native', ()))
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'out'
            for target, flags in cases:
                with self.subTest(target=target, flags=flags):
                    run = self.build(FIXTURE, output, '--parallel-io', '--threads', '2', *flags, target=target)
                    self.assertEqual(run.returncode, 1, run.stderr)
                    self.assertIn('--parallel-io', run.stderr)
                    self.assertFalse(output.exists())

    def test_requires_valid_thread_count(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'out'
            for flags in ((), ('--threads', '1'), ('--threads', '2147483648')):
                with self.subTest(flags=flags):
                    run = self.build(FIXTURE, output, '--parallel-io', *flags)
                    self.assertEqual(run.returncode, 1, run.stderr)
                    self.assertIn('--parallel-io requires --threads', run.stderr)
                    self.assertFalse(output.exists())

    def test_does_not_grant_project_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / 'main.crk'
            source.write_bytes(FIXTURE.read_bytes())
            for allowed, denied in (('files', 'threads'), ('threads', 'files')):
                with self.subTest(denied=denied):
                    (folder / 'crank.toml').write_text(f'[permissions]\nproject = ["output","anywhere","{allowed}"]\n')
                    run = self.build(source, folder / 'out', '--parallel-io', '--threads', '2')
                    self.assertEqual(run.returncode, 1, run.stderr)
                    self.assertIn(f'error[E410]: project uses {denied}', run.stderr)
                    self.assertFalse((folder / 'out').exists())

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'hosted Linux and macOS')
    def test_build_facts_match_effects_and_clear_on_ordinary_rebuild(self):
        preview = subprocess.run([sys.executable, ROOT / 'crank', 'effects', FIXTURE],
                                 text=True, capture_output=True, check=True, timeout=60)
        tasks = json.loads(preview.stdout)['tasks']
        operations = ['write', 'read_at', 'read', 'write']
        self.assertEqual([task['io_candidate']['operation'] for task in tasks], operations)
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'out'
            for extra in (('--parallel-io',), ()):
                with self.subTest(extra=extra):
                    run = self.build(FIXTURE, output, '--threads', '2', '--build-facts',
                                     '--native-artifact', 'exe', *extra)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    facts = json.loads((output / 'build.json').read_text())
                    self.assertNotIn('guarded_file_reads', facts)
                    self.assertNotIn('guarded_file_writes', facts)
                    if extra:
                        groups = facts['guarded_io']
                        self.assertEqual([task['task'] for task in groups], ['start', 'at', 'next', 'finish'])
                        self.assertEqual([task['conditional']['operation'] for task in groups], operations)
                    else:
                        self.assertNotIn('guarded_io', facts)
