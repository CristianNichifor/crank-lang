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

# Nightly 19003340 starts a consuming arm with an empty conditional before another statement.
SEEDS = (*range(45), 19003340)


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

    def test_elements_views_closures_and_tasks(self):
        # x1 holds the elements 1005 and 2005: replace returns the first, swap_remove puts the last in its place.
        listed = drive(('let', 'x1', True, 'L', ('new', 'L', 5)),
                       ('if', ('some', 'x1'), [('do', ('replace', 'x1', 'first', ('new', 'F', 1))),
                                               ('do', ('swap_remove', 'x1', 'first'))], []),
                       ('view', 'w1', ('part', 'x1', 'atL')), ('say', 'then', 0), ('print', ('read', 'w1', 'F')))
        self.assertEqual(programs.judge(listed, [0]),
                         ('right', '~F 1005 1005\n~F 1 1\nthen 0\np 2005\n~F 2005 2005\nend 0\n'))
        stale = drive(let('x1', 'P', 1), ('view', 'w1', ('part', 'x1', 'partP_a')))
        stale['drive'][3][0] = 'let', 'x1', True, 'P', ('make', 'P', None, (('new', 'T', 1), ('new', 'F', 2)))
        for step, reason in ((('do', ('call', 'eatP', (('move', 'x1'),))), 'use of a view whose owner was moved'),
                             (('set', 'x1', 'b', ('new', 'F', 3)), 'use of a view whose owner was changed')):
            program = drive(*stale['drive'][3], step, ('print', ('read', 'w1', 'T')))
            self.assertEqual(programs.judge(program, [0]), ('wrong', reason))
        lent = drive(let('x1', 'T', 1), ('print', ('with', 'twice', 'int', (('ref', 'x1'),),
                                                   [let('x2', 'T', 2), ('return', ('read', 'x1', 'T'))], (('arg', 0),))))
        self.assertEqual(programs.judge(lent, [0]), ('right', '~T 2\nagain 0\n~T 2\np 1\n~T 1\nend 0\n'))
        tasks = [('spawn', 'h1', ('call', 'f0', (('arg', 0), ('new', 'T', 1)))), ('spawn', 'h2', ('call', 'f0', (('arg', 1), ('new', 'T', 2)))),
                 ('let', 'x1', False, 'T', ('join', 'h1'))]
        program = drive(('caught', ('call', 'f1', (('arg', 0),)), [('say', 'failed', 0)]), functions={
            'f0': ([('p1', 'T', 'own')], 'T', True, [('if', ('bit', 0), [('fail',)], []), ('return', ('move', 'p1'))]),
            'f1': ([], 'void', True, [('tasks', tasks)])})
        self.assertEqual(programs.judge(program, [0]), ('right', '~T 2\n~T 1\nfailed 0\nend 0\n'))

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
        counts, findings, outcomes = programs.campaign(SEEDS, 1, few=4)
        self.assertEqual(findings, [])
        verdicts = {(model, code == 'ok') for model, code in outcomes.values()}
        # Without each of these the seeds test only half of the comparison.
        self.assertLessEqual({('right', True), ('right', False), ('wrong', False)}, verdicts)
        self.assertGreater(counts['run on native'], len(SEEDS) // 3)
        for backend in programs.SHARED:
            self.assertGreater(counts['run on ' + backend], 0)

    def test_a_deferred_call_that_takes_an_owner(self):
        from crank_lang.backends.shared.backend_cleanup import CleanupScheduler
        body = [let('x1', 'T', 1), let('x2', 'B', 2), ('defer', ('call', 'endT', (('move', 'x1'),))),
                ('if', ('bit', 0), [('defer', ('call', 'endB', (('move', 'x2'),))), ('fail',)], []),
                ('for', None, 'c1', 3, [let('x3', 'T', 3), ('defer', ('call', 'endT', (('move', 'x3'),))),
                                        ('if', ('less', 'c1', 1), [('continue', None)], []), ('break', None)], None),
                ('print', ('read', 'x1', 'T'))]
        program = drive(('caught', ('call', 'f0', (('arg', 0),)), []), ('live',), functions={'f0': ([], 'void', True, body)})
        three, one = 'p 3\n~T 3\nend 0\n', 'p 1\n~T 1\nend 0\n'
        self.assertEqual(programs.judge(program, [1]), ('right', 'p 2\nend 0\n' + one + 'live 0\nend 0\n'))
        self.assertEqual(programs.judge(program, [0]), ('right', three * 2 + 'p 1\n' + one + 'live 0\nend 0\n'))
        with tempfile.TemporaryDirectory() as work:
            self.assertIsNone(programs.examine(program, work, programs.BACKENDS, (0, 1)))
            # A compiler that also destroys at the exit what the deferred call took.
            with patch.object(CleanupScheduler, 'forget', lambda *_, **__: None):
                for backend in ('native', 'direct-wasm'):
                    self.assertEqual(programs.examine(program, work, [backend], (0, 1))[0], backend + ': cleanup runs twice')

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
