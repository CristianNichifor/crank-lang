"""Random programs about moves and cleanup against a model (tools/checks/ownership_programs.py).

A fixed set of seeds runs here. The longer run is
`python3 tools/checks/ownership_programs.py --seeds 0:3000 --jobs 3`.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.checks import ownership_programs as programs  # noqa: E402

SEEDS = range(60)


def drive(*body, functions=None):
    return {**(functions or {}), 'drive': ([], 'void', False, list(body))}


def let(name, ty, number):
    return 'let', name, False, ty, ('new', ty, number)


# A value moved on the right side of `and`, which runs for odd numbers only, and used afterwards.
MOVED_BY_AND = drive(let('x1', 'B', 3),
                     ('if', ('and', ('bit', 0), ('over', ('call', 'eatB', (('move', 'x1'),)), 0)), [('live',)], []),
                     ('print', ('read', 'x1', 'B')))


class ModelTests(unittest.TestCase):
    def test_exits_run_defers_then_owners_and_each_value_ends_once(self):
        body = [let('x1', 'T', 1), let('x2', 'F', 2), ('defer', ('call', 'noteT', (('ref', 'x1'),))),
                ('if', ('bit', 0), [let('x3', 'T', 3), ('defer', ('call', 'noteT', (('ref', 'x3'),))), ('fail',)], []),
                ('print', ('read', 'x2', 'F'))]
        program = drive(('caught', ('call', 'f0', (('arg', 0),)), []), functions={'f0': ([], 'void', True, body)})
        self.assertEqual(programs.judge(program, [1]),
                         ('right', 'note 0\np 3\n~T 3\nnote 0\np 1\n~F 2 2\n~T 1\nend 0\n'))
        self.assertEqual(programs.judge(program, [0]), ('right', 'p 2\n~F 2 2\nnote 0\np 1\n~T 1\nend 0\n'))

    def test_the_model_sees_a_wrong_step_only_on_a_path_that_runs(self):
        self.assertEqual(programs.judge(MOVED_BY_AND, [0])[0], 'right')
        self.assertEqual(programs.judge(MOVED_BY_AND, [1]), ('wrong', 'use after move'))
        self.assertEqual(programs.judge(drive(('let', 'x1', False, 'M', ('make', 'M', None, (('new', 'F', 1),))),
                                              ('print', ('read', 'x1', 'M')))), ('wrong', 'not consumed'))

    def test_a_program_does_not_depend_on_the_hash_seed(self):
        script = ("import sys; from tools.checks import ownership_programs as p; "
                  "sys.stdout.write(''.join(p.source({'': p.generate(s)}) for s in range(40)))")
        texts = [subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, check=True, cwd=ROOT,
                                env={**os.environ, 'PYTHONHASHSEED': seed}).stdout for seed in ('1', '2')]
        self.assertGreater(len(texts[0]), 1000)
        self.assertEqual(*texts)


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class CompilerTests(unittest.TestCase):
    def test_the_compiler_agrees_with_the_model(self):
        counts, findings, outcomes = programs.campaign(SEEDS, 1)
        self.assertEqual(findings, [])
        verdicts = {(model, code == 'ok') for model, code in outcomes.values()}
        # Without each of these the seeds test only half of the comparison.
        self.assertLessEqual({('right', True), ('right', False), ('wrong', False)}, verdicts)
        self.assertGreater(counts['run on native'], len(SEEDS) // 3)
        self.assertGreater(counts['run on direct-wasm'], 0)

    def test_a_compiler_that_forgets_a_move_is_found_and_the_program_shrinks(self):
        from crank_lang.ir import ownership_verify
        from crank_lang.semantics.ownership import Ownership

        def forget(self, mark):
            if len(self.ended) != mark:
                self.env = {**self.env, **{name: entry for name, entry in reversed(self.ended[mark:])}}

        padded = {**MOVED_BY_AND, 'drive': (*MOVED_BY_AND['drive'][:3], [let('x9', 'T', 9), *MOVED_BY_AND['drive'][3]])}
        with (tempfile.TemporaryDirectory() as work, patch.object(Ownership, 'rejoin', forget),
              patch.object(ownership_verify, 'verify_moves', lambda *_: None)):
            found = programs.examine(padded, work, [])
            self.assertEqual(found, ('wrong program accepted', 'use after move'))
            reduced, numbers = programs.shrink(padded, found[0], [], 20)
        self.assertEqual(numbers, (1,))
        self.assertNotIn('x9', repr(reduced))
        with tempfile.TemporaryDirectory() as work:
            self.assertIsNone(programs.examine(reduced, work, []))  # refused without the fault


if __name__ == '__main__':
    unittest.main()
