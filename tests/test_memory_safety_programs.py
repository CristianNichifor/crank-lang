"""The generators that a night runs for memory safety (tools/checks/nightly_safety.py): each still finds a planted fault."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.interpreter.runtime import Interpreter  # noqa: E402
from crank_lang.semantics.origins import TEMPORARY, Origins  # noqa: E402
from tools.checks import batches, destruction_programs, nightly_safety, stale_views, temporary_views  # noqa: E402


def first_unsafe(module, faulty, limit=24):
    """The first unsafe case that the compiler accepts with the fault, and what is said about the same case without it."""
    cases = (case for seed in range(9) for case in module.cases_of(seed) if case.output is None)
    with tempfile.TemporaryDirectory() as work:
        for case, _ in zip(cases, range(limit)):
            with faulty: found = batches.fault(module.PRELUDE, case, work, ())[1]
            if found: return case, found, batches.fault(module.PRELUDE, case, work, ())[1]
    return None, None, None


class ViewProgramTests(unittest.TestCase):
    def test_a_seed_gives_the_same_cases_of_both_kinds(self):
        for module in (stale_views, temporary_views):
            with self.subTest(module.__name__):
                for seed in (0, 1_000_003):
                    cases = module.cases_of(seed)
                    self.assertEqual(cases, module.cases_of(seed))
                    self.assertTrue(any(case.output is None for case in cases) and any(case.output for case in cases))

    def test_a_view_that_forgets_what_a_temporary_borrowed_is_found(self):
        right = Origins.origins_of

        def forgets(self, node, borrowed, exclusive):
            roots = right(self, node, borrowed, exclusive)
            return {TEMPORARY} if node.kind == 'call' and TEMPORARY in roots else roots
        _, found, without = first_unsafe(temporary_views, patch.object(Origins, 'origins_of', forgets))
        self.assertIn('read after it was written: accepted', found or '')
        self.assertIsNone(without)

    def test_a_write_that_passes_every_record_with_references_is_found_and_shrunk(self):
        faulty = patch.object(Origins, 'made_from', lambda self, identity, lender, depth=8: True)
        case, found, without = first_unsafe(stale_views, faulty)
        self.assertIn('read after it was written: accepted', found or '')
        self.assertIsNone(without)
        with faulty, tempfile.TemporaryDirectory() as work:
            smaller = stale_views.shrink(case, lambda each: batches.fault(stale_views.PRELUDE, each, work, ())[1] == found)
        self.assertIsNone(smaller.output)
        self.assertLessEqual(len(smaller.program[0]), min(4, len(case.program[0])))

    def test_accepted_cases_print_what_the_model_says(self):
        for module in (stale_views, temporary_views):
            cases = [case for seed in range(50, 53) for case in module.cases_of(seed) if case.output is not None][:8]
            with self.subTest(module.__name__):
                counts, found = batches.examine(module.PRELUDE, cases, ('interpreter',))
                self.assertGreater(counts['safe, accepted'], 1)
                self.assertEqual(found, [])
                accepted = next(case for case in cases if batches.examine(module.PRELUDE, [case], ())[0]['safe, accepted'])
                accepted.output += 'more\n'
                self.assertEqual(len(batches.examine(module.PRELUDE, [accepted], ('interpreter',))[1]), 1)


class DestructionProgramTests(unittest.TestCase):
    SEED = 2

    def test_a_program_repeats_and_ends_each_value_once(self):
        self.assertEqual(destruction_programs.generate(self.SEED), destruction_programs.generate(self.SEED))
        with tempfile.TemporaryDirectory() as folder: self.assertEqual(destruction_programs.problems(self.SEED, folder, ()), [])

    def test_a_value_that_never_ends_is_found(self):
        right, calls = Interpreter.call_drop, []

        def forgets(self, value, ty):
            calls.append(ty)
            if len(calls) != 9: right(self, value, ty)
        with patch.object(Interpreter, 'call_drop', forgets), tempfile.TemporaryDirectory() as folder:
            self.assertIn('was made 1 and ended 0 times', ' '.join(destruction_programs.problems(self.SEED, folder, ())))

    def test_the_rules_on_printed_runs(self):
        for output, wrong in (('run 0 1\nnew 1\nend 1\nvalue 0 0\n', None), ('run 0 1\nnew 1\nend 1\nend 1\nvalue 0 0\n', 'ended 2 times'),
                              ('run 0 1\nerror Fuel 0\nrun 0 2\nvalue 0 1\n', 'run 0 2: storage is live')):
            with self.subTest(output): self.assertIn(wrong, destruction_programs.broken(output)) if wrong else self.assertIsNone(destruction_programs.broken(output))


class NightTests(unittest.TestCase):
    def test_nights_share_no_seed(self):
        with tempfile.TemporaryDirectory() as folder:
            nights = [nightly_safety.Night('views', number, 3600, 1, Path(folder)) for number in (1, 2)]
            seeds = []
            for night in nights:
                chunks = [night.next_chunk() for _ in range(12)]
                self.assertEqual([chunk[1:] for chunk in chunks[:2]], [(0, progress.generator.fixed) for progress in night.progress])
                seeds.append({(chunk[0].generator.name, seed) for chunk in chunks[2:] for seed in range(*chunk[1:])})
            self.assertFalse(seeds[0] & seeds[1])
            self.assertTrue(all(seed >= nightly_safety.STRIDE for of_night in seeds for _, seed in of_night))

    def test_the_end_of_each_kind_of_tool_is_read(self):
        for output, counts in (("seed 3: accepted, but x\n{'no race accepted': 9, 'race E172': 2, 'run': 9} 1 problems\n", (11, 2, 9, 1)),
                               ("{'accepted, any fields': 1, 'refused E172': 2} findings 0\n", (3, 2, 1, 0)),
                               ('2 programs, 1 programs with a problem\n', (2, 0, 2, 1)), ('6 programs, 0 with a problem\n', (6, 0, 6, 0)),
                               ('      6 right accepted\n      6 run on native\n      2 wrong refused E160\n8 programs, 0 findings, 7 s\n', (8, 2, 6, 0)),
                               ('Traceback (most recent call last):\nKeyError\n', None)):
            with self.subTest(output): self.assertEqual(nightly_safety.tally(output), counts)
        self.assertEqual(nightly_safety.problems("seeds [4, 6]: native: x\nFINDING seed 7: crash: y\n"), [([4, 6], 'native: x'), ([7], 'crash: y')])

    def test_a_tool_that_breaks_is_a_finding_with_its_seeds(self):
        with tempfile.TemporaryDirectory() as folder:
            night = nightly_safety.Night('views', 1, 3600, 1, Path(folder))
            night.start(night.progress[0], 5, 5)
            process = next(iter(night.running))
            process.wait()
            night.running[process][3].write_text('KeyError: 1\n', encoding='utf-8')
            night.finish(process)
            self.assertEqual(night.progress[0].problems, 1)
            self.assertIn('KeyError: 1', night.progress[0].findings[0][1])


if __name__ == '__main__': unittest.main()
