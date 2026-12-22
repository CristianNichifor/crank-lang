"""The kv workload: its cases agree with the model on the Crank release build and the C port."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
ENGINES = ('unified-release', 'c')


class CaseTests(unittest.TestCase):
    def test_a_case_with_arguments_and_files_runs_in_a_folder_of_its_own(self):
        case = bench.Case('named', b'in', b'', 0, ('f', 'g'), (('f', b'one '), ('g', b'two ')))
        listing = "sys.stdout.buffer.write(('\\n'.join(sorted(os.listdir())) + '\\n').encode())"
        probe = [sys.executable, '-c', (
            "import os, sys, pathlib; "
            "data = b''.join(pathlib.Path(f).read_bytes() for f in sys.argv[1:]); "
            "sys.stdout.buffer.write(data + sys.stdin.buffer.read() + b'\\n'); "
            + listing + "; pathlib.Path('h').write_bytes(b'made')"
        )]
        run = bench.run_case(probe, case)
        self.assertEqual((run.returncode, run.stdout), (0, b'one two in\nf\ng\n'))
        again = bench.run_case([sys.executable, '-c', 'import os, sys; ' + listing], case)
        self.assertEqual((again.returncode, again.stdout), (0, b'f\ng\n'))
        self.assertEqual(case.metadata()['args'], ['f', 'g'])
        self.assertEqual(sorted(case.metadata()['files']), ['f', 'g'])
        self.assertNotIn('args', bench.Case('plain', b'', b'').metadata())

    def test_the_model_answers_as_the_format_says(self):
        held = {b'a': b'1'}
        self.assertEqual(bench.kv_oracle.batch(held, b'get a\nset b x y\nget b\ndelete a\nget a'), (1, b'1\nx y\n'))
        self.assertEqual(held, {b'b': b'x y'})


@unittest.skipUnless(TOOLS['clang'], 'clang required')
class WorkloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        commands = bench.build_commands('kv', cls.folder, TOOLS)
        for key in ENGINES:
            (cls.folder / key).mkdir()
            bench.command(commands[key], timeout=300)

    def test_every_case_on_both_programs(self):
        for case in bench.kv():
            for key in ENGINES:
                with self.subTest(case=case.name, key=key):
                    run = bench.run_case([bench.artifact(self.folder, key)], case)
                    self.assertEqual((run.returncode, run.stdout), (case.status, case.stdout), run.stderr[-400:])

    def test_repair_replaces_the_file_then_retries_the_write(self):
        kept = bench.kv_oracle.store({b'old': b'1'})
        partial = bench.kv_oracle.record(b'cut', b'off')[:-1]
        for key in ENGINES:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 's.kv'
                path.write_bytes(kept + partial)
                run = bench.subprocess.run([bench.artifact(self.folder, key), path.name, 'set', 'new', '2'],
                                           cwd=folder, input=b'', capture_output=True, timeout=60)
                self.assertEqual((run.returncode, run.stdout, run.stderr),
                                 (0, b'', b'kv: dropped an unfinished write at the end of the store\n'))
                self.assertEqual(path.read_bytes(), kept + bench.kv_oracle.record(b'new', b'2'))
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_both_programs_leave_the_same_store_and_say_the_same(self):
        script = b'set a 1\nget a\nget none\ndelete a\nset b two words\nset c \ndelete none\nlist\nget b\n'
        left = {}
        for key in ENGINES:
            with tempfile.TemporaryDirectory() as folder:
                said = []
                for words, given in ((('batch',), script), (('set', 'd', 'x'), b''), (('delete', 'c'), b''), (('get', 'q'), b''),
                                     (('compact',), b''), (('list',), b''), (('set', 'a b', '1'), b''), (('nope',), b''), ((), b'')):
                    run = bench.subprocess.run([bench.artifact(self.folder, key), 's.kv', *words], cwd=folder, input=given,
                                               capture_output=True, timeout=60)
                    said.append((run.returncode, run.stdout, run.stderr))
                left[key] = (said, (Path(folder) / 's.kv').read_bytes(), sorted(path.name for path in Path(folder).iterdir()))
        self.assertEqual(left['c'], left['unified-release'])
        self.assertEqual(left['c'][2], ['s.kv'])


if __name__ == '__main__':
    unittest.main()
