"""The generators of random programs (numbers, branches, closures, tasks that share storage): the model, and a short run."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import branch_programs, closure_programs, number_programs, task_sharing  # noqa: E402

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
