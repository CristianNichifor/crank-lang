"""The generators of random programs in tools/checks: the model, and a short run."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import (arm_programs, branch_programs, channel_programs, closure_programs, dyn_programs, error_programs,  # noqa: E402
                          module_programs, number_programs, order_programs, record_programs, simd_programs, task_sharing,
                          text_match_programs)

RACE = '''
fn case_0(ex: task.Executor) -> E!void {
    mut heap = system_allocator()
    mut b = try made(mut heap, 5)
    try task_scope w = task.scope(ex, task.Policy.join_all) {
        let t = try spawn w, sum(view(b))
        BESIDE
    }
}
fn main(all: Host) -> E!void { try case_0(task.parallel(all)) }
'''


class NumberProgramTests(unittest.TestCase):
    def test_programs_repeat_and_the_interpreter_agrees_with_the_model(self):
        for seed in (0, 1):
            source, output, before = number_programs.generate(seed)
            self.assertEqual((source, output, before), number_programs.generate(seed))
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(number_programs.differences(source, output, before, folder, backends=()), [])

    def test_a_wrong_value_and_a_missing_trap_are_reported(self):
        source, output, before = number_programs.generate(0)
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(before)
            self.assertEqual(len(number_programs.differences(source, 'wrong\n' + output, before, folder, backends=())), 1)


class BranchProgramTests(unittest.TestCase):
    def test_programs_repeat_and_the_interpreter_agrees_with_the_model(self):
        for seed in (0, 1):
            source, output, before = branch_programs.generate(seed)
            self.assertEqual((source, output, before), branch_programs.generate(seed))
            self.assertTrue(before and all(part in source for part in ('match step', ' catch ', 'break', 'continue', '} else {')))
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(number_programs.differences(source, output, before, folder, backends=()), [])


class WholeProgramTests(unittest.TestCase):
    def test_programs_repeat_and_the_interpreter_agrees_with_the_model(self):
        for module, seed, parts in ((error_programs, 0, ('catch |', 'defer ', 'try ', 'fail ')), (dyn_programs, 0, ('dyn(', 'mut dyn', 'ref dyn')),
                                    (arm_programs, 0, ('match borrow', 'match move')), (module_programs, 0, ('import one.', '//// two.crk')),
                                    (record_programs, 0, ('v = try make', ': ref ', 'match move held', 'fail Low.Spent')),
                                    (channel_programs, 3, ('spawn', 'cancel_token'))):
            with self.subTest(module.__name__), tempfile.TemporaryDirectory() as folder:
                source, output = module.generate(seed)
                self.assertEqual((source, output), module.generate(seed))
                for part in parts: self.assertIn(part, source)
                self.assertEqual(number_programs.differences(source, output, [], folder, backends=()), [])

    def test_vectors_repeat_and_the_interpreter_agrees_with_the_model(self):
        source, output = simd_programs.generate(1)
        self.assertEqual((source, output), simd_programs.generate(1))
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(number_programs.differences(source, output, [], folder, backends=()), [])


class TextMatchProgramTests(unittest.TestCase):
    def test_both_forms_are_judged_alike_and_print_the_same(self):
        functions = text_match_programs.functions_of(0)
        self.assertEqual([f.text('match') for f in functions], [f.text('match') for f in text_match_programs.functions_of(0)])
        with tempfile.TemporaryDirectory() as folder:
            verdicts = [(text_match_programs.verdict(f, 'match', folder), text_match_programs.verdict(f, 'if', folder)) for f in functions]
            for as_match, as_if in verdicts: self.assertEqual(as_match, as_if)
            kept = [f for f, (codes, _) in zip(functions, verdicts) if not codes]
            self.assertTrue(kept)
            wanted = number_programs.run_all(text_match_programs.program(kept, 'if'), 1, folder, ())['interpreter'][0][1]
            self.assertTrue(wanted.endswith('\n0\n'))
            self.assertEqual(number_programs.differences(text_match_programs.program(kept, 'match'), wanted, [], folder, backends=()), [])


class ClosureProgramTests(unittest.TestCase):
    def test_cases_repeat_and_the_interpreter_agrees_with_the_model(self):
        from tools.checks.conformance import checked
        from tools.checks.fuzz_differential import interpret
        accepted = []
        for seed in range(12):
            case = closure_programs.Case(seed, seed)
            self.assertEqual((case.text, case.printed), (closure_programs.Case(seed, seed).text, closure_programs.Case(seed, seed).printed))
            with tempfile.TemporaryDirectory() as folder:
                refused = task_sharing.refusal(closure_programs.program([case]), folder)
            if refused: self.assertIn(refused[0], closure_programs.EXPECTED)
            else: accepted.append(case)
        self.assertGreater(len(accepted), 6)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(closure_programs.program(accepted), encoding='utf-8')
            self.assertEqual(interpret(checked(path))['output'].decode(), closure_programs.expected(accepted))


class OrderProgramTests(unittest.TestCase):
    def test_cases_repeat_and_have_every_kind_of_effect(self):
        cases = [order_programs.Case(seed, seed) for seed in range(80)]
        self.assertEqual([(case.text, case.printed, case.trap) for case in cases[:20]],
                         [(case.text, case.printed, case.trap) for case in (order_programs.Case(seed, seed) for seed in range(20))])
        self.assertTrue(any(case.trap for case in cases) and any(case.foreign for case in cases))
        effects = {effect: sum(effect in case.text for case in cases) for effect in (
            'fn [mut ', 'set_b(mut ', 'Shrink.shrink(', 'dyn(Move, ', 'dyn(Total, ', 'pooled(ex, ', 'gathered(ex, ', 'atomic.swap(', 'order_poke(', 'order_sum(')}
        self.assertGreater(min(effects.values()), 0, effects)

    def test_the_interpreter_agrees_with_the_model_and_a_wrong_value_is_reported(self):
        accepted = []
        for case in (order_programs.Case(seed, seed) for seed in range(9)):
            if case.foreign: continue
            with tempfile.TemporaryDirectory() as folder: refused = task_sharing.refusal(order_programs.program([case])[0], folder)
            if refused: self.assertIn(refused[0], order_programs.EXPECTED)
            else: accepted.append(case)
        self.assertGreater(len(accepted), 4)
        with tempfile.TemporaryDirectory() as folder: self.assertEqual(order_programs.run(accepted, folder, backends=()), [])
        next(case for case in accepted if not case.trap).printed.append('wrong')
        with tempfile.TemporaryDirectory() as folder: self.assertEqual(len(order_programs.run(accepted, folder, backends=())), 1)


class TaskSharingTests(unittest.TestCase):
    def test_places_that_overlap(self):
        for first, second, same in ((('b',), ('b', 3), True), (('b', (0, 24)), ('b', (24, 48)), False), (('b', (0, 24)), ('b', 24), False),
                                    (('b', (0, 24)), ('b', 23), True), (('r', 'left'), ('r', 'right'), False), (('r',), ('r', 'c', 1), True),
                                    (('b', (0, 24)), ('b', 'header'), False), (('b',), ('b', 'header'), True)):
            with self.subTest(first=first, second=second):
                self.assertEqual((task_sharing.overlap(first, second), task_sharing.overlap(second, first)), (same, same))

    def test_cases_repeat_and_are_of_both_kinds(self):
        cases = [task_sharing.Case(seed, seed) for seed in range(60)]
        self.assertEqual([case.text for case in cases], [task_sharing.Case(seed, seed).text for seed in range(60)])
        self.assertTrue(any(case.race for case in cases) and any(not case.race for case in cases))

    def test_repeated_atomic_loads_in_one_task_scope(self):
        for seed, loads in ((19000192, 2), (19004523, 3)):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as folder:
                case = task_sharing.Case(seed, seed)
                self.assertIsNone(case.race)
                self.assertEqual(case.text.count(" = atomic.load("), loads)
                self.assertIsNone(task_sharing.refusal(task_sharing.program([case]), folder))

    def test_the_prelude_is_checked_and_a_write_beside_a_reader_is_refused(self):
        for beside, code in (('print(b[1])', None), ('b[1] = 4', 'E172')):
            with self.subTest(beside=beside), tempfile.TemporaryDirectory() as folder:
                refused = task_sharing.refusal(task_sharing.PRELUDE + RACE.replace('BESIDE', beside), folder)
                self.assertEqual(refused and refused[0], code)

    @unittest.skipUnless(sys.platform == 'linux' and all(shutil.which(name) for name in ('node', 'clang', 'wasm-ld')),
                         'needs Linux, node, clang and wasm-ld')
    def test_an_accepted_case_prints_what_the_model_says(self):
        for seed in range(200):
            case = task_sharing.Case(seed, seed)
            with tempfile.TemporaryDirectory() as folder:
                if case.race or task_sharing.refusal(task_sharing.program([case]), folder): continue
                self.assertEqual(task_sharing.run([case], folder, []), [])
                return
        self.fail('no accepted case')


if __name__ == '__main__': unittest.main()
