"""Admission and fallback for the file pipeline's comparison tasks."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/file_pipeline/main.crk'
CRANK = [sys.executable, ROOT / 'crank']


def check_pair(case, tasks, field):
    case.assertEqual([(t['function'], t['runs']) for t in tasks], [('compare_files', 'caller')] * 2)
    for task, peer in zip(tasks, reversed(tasks)):
        admission = task[field]
        case.assertEqual(admission['kind'], 'guarded_io_pair')
        case.assertEqual(admission['operation'], 'user_file')
        case.assertEqual(admission['companions'], [{'task': peer['task'], 'line': peer['line']}])
        case.assertEqual(admission['fallback'], 'caller in spawn order')
        case.assertIn('--parallel-io', admission['condition'])


def check_build_facts(case, out, *, parallel):
    """Reuse the two native builds from test_file_pipeline."""
    facts = json.loads((out / 'build.json').read_text())
    if not parallel:
        case.assertNotIn('guarded_io', facts)
        return
    check_pair(case, facts['guarded_io'], 'conditional')
    if sys.platform in ('linux', 'darwin'):
        check_dispatch(case, out)


def check_dispatch(case, out):
    """Observe the decision after the descriptor checks in the actual comparison loop."""
    source = (out / 'module.c').read_text()
    dispatch = 'uni_task_group(pair,2,executor);'
    case.assertEqual(source.count(dispatch), 1)
    probe = out / 'compare_probe.c'
    probe.write_text(source.replace(dispatch, dispatch + '''
    fputs(executor && uni_pool.started > 0 ? "pool" : "caller", stderr);
'''))
    binary = out / 'compare_probe'
    target = host_target()
    subprocess.run(['clang', '-std=c11', *target.thread_options(2), probe, '-o', binary,
                    *target.link_options(), *target.math_library()], check=True, timeout=120)
    # A full block and a short tail require two visits to the same scope.
    for name in ('first', 'second'):
        (out / name).write_bytes(b'x' * 8193)
    (out / 'alias').hardlink_to(out / 'first')
    for right, trace in [('second', b'poolpool'), ('alias', b'callercaller')]:
        run = subprocess.run([binary, '--compare', 'first', right], cwd=out, capture_output=True, timeout=30)
        case.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'equal\n', trace))


class ComparisonAdmissionTests(unittest.TestCase):
    def test_only_the_two_comparison_reads_are_io_candidates(self):
        report = json.loads(subprocess.check_output([*CRANK, 'effects', APP], timeout=60))
        check_pair(self, [t for t in report['tasks'] if 'io_candidate' in t], 'io_candidate')

    def test_comparison_on_sequential_backends(self):
        # The native tests run the same application with one and two participants.
        with tempfile.TemporaryDirectory() as folder:
            left = Path(folder) / 'left file'
            right = Path(folder) / 'right file'
            left.write_bytes(b'\x00\xffz')
            for backend in ('interpreter', 'wasm', 'direct-wasm'):
                for data, status, expected in ((b'\x00\xffz', 0, b'equal\n'), (b'\x00\xff', 1, b'different 2\n')):
                    with self.subTest(backend=backend, data=data):
                        right.write_bytes(data)
                        run = subprocess.run([*CRANK, 'run', '--backend', backend, APP, '--', '--compare', left, right],
                                             capture_output=True, timeout=120)
                        self.assertEqual((run.returncode, run.stdout), (status, expected), run.stderr)

    def test_cancelled_and_expired_reads_preserve_cursor_and_destination(self):
        example = APP.with_name('checkpoint.crk')
        # Numeric byte values distinguish a real NUL from EOF, and a
        # preserved destination (170) from either of the two input bytes.
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'header and payload'
            source.write_bytes(b'\xff\x00')
            expected = (b'header 1 255\ntask cancelled 170\n'
                        b'deadline exceeded 170\nresume 1 0\n')
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    run = subprocess.run([*CRANK, 'run', '--backend', backend, example, '--', source],
                                         capture_output=True, timeout=120)
                    self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr)
