"""The correctness workflow runs every shard exactly once and proves it with the same counts as the aggregate."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from scripts import check_release_evidence
from scripts.ci_aggregate import SHARD_COUNTS
from scripts.compile_bytecode import compile_bytecode

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/correctness.yml').read_text(encoding='utf-8')


def job(name):
    """The text of one job of the workflow."""
    return re.search(rf'(?ms)^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)', WORKFLOW).group(1)


class WorkflowShardTests(unittest.TestCase):
    def test_matrix_runs_every_shard_once(self):
        for phase, count in SHARD_COUNTS.items():
            for arch in ('x64', 'arm64'):
                with self.subTest(phase=phase, arch=arch):
                    text = job(f'{phase}-{arch}')
                    self.assertIn(f'shard-count: {count}\n', text)
                    rows = re.findall(r"\{ job: (\d+), shards: '([\d ]+)' \}", text)
                    self.assertEqual([int(number) for number, _ in rows], list(range(len(rows))))
                    self.assertEqual(sorted(int(shard) for _, shards in rows for shard in shards.split()),
                                     list(range(count)))
                    # The release check looks jobs up by the names this matrix produces.
                    names = [f'{phase} ({arch} shards {shards}) / phase' for _, shards in rows]
                    self.assertEqual(names, [name for (kind, _), (name, _) in check_release_evidence.shard_jobs(arch).items()
                                             if kind == phase])

    def test_aggregate_expects_the_counts_of_the_matrix(self):
        for arch in ('x64', 'arm64'):
            text = job(f'correctness-{arch}')
            self.assertIn(f"--unit-shards {SHARD_COUNTS['units']} --corpus-shards {SHARD_COUNTS['corpus']} ", text)

    def test_every_job_that_starts_many_crank_processes_has_bytecode(self):
        phase = (ROOT / '.github/workflows/correctness-phase.yml').read_text(encoding='utf-8')
        for text, work in ((job('kernel-k0'), 'kernel_k0_checks.py ubsan'), (job('check-cache'), 'crank.py check'),
                           (phase, 'python scripts/ci_verify.py ${{ inputs.phase }}')):
            with self.subTest(work):
                self.assertLess(text.index('run: python scripts/compile_bytecode.py\n'), text.index(work))


class BytecodeTests(unittest.TestCase):
    def test_bytecode_is_written_without_the_setting_and_an_edit_is_seen(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / 'crank_lang'
            package.mkdir()
            (package / '__init__.py').touch()
            module = package / 'answer.py'
            module.write_text('VALUE = 1\n')
            stamp = module.stat()
            self.assertTrue(compile_bytecode(folder))
            self.assertTrue(list(package.glob('__pycache__/answer.*.pyc')))

            def value():
                return subprocess.run([sys.executable, '-B', '-c', 'from crank_lang.answer import VALUE; print(VALUE)'],
                                      cwd=folder, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(value(), '1')
            # Same size and time: only the hash of the source tells the two apart.
            module.write_text('VALUE = 2\n')
            os.utime(module, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(value(), '2')

    def test_a_file_that_does_not_compile_or_an_empty_folder_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(compile_bytecode(folder))
            (Path(folder) / 'crank.py').write_text('def broken(:\n')
            command = [sys.executable, str(ROOT / 'scripts/compile_bytecode.py'), folder]
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 1)


if __name__ == '__main__':
    unittest.main()
