"""tools/checks/lent_fields.py: fields lent as mut beside references, against a model that poisons references."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import batches, lent_fields  # noqa: E402


class LentFieldTests(unittest.TestCase):
    def test_a_seed_gives_the_same_cases_and_they_print_what_the_model_says(self):
        cases = lent_fields.cases_of(3)
        self.assertEqual(cases, lent_fields.cases_of(3))
        self.assertTrue(any(case.output is None for case in cases))
        counts, found = batches.examine(lent_fields.PRELUDE, cases, ('interpreter',), lent_fields.ALLOWED)
        self.assertGreater(counts['safe, accepted'], 0)
        self.assertEqual(found, [])

    def test_indexed_closures_reach_the_overlap_check(self):
        # Night 19 exercised indices from an owner, a reference and another record.
        with tempfile.TemporaryDirectory() as work:
            for seed, name in ((19000120, 'o1'), (19000346, 'r4'), (19000932, 's4')):
                with self.subTest(seed=seed):
                    case, = (case for case in lent_fields.cases_of(seed) if f's3.w.it[{name}.' in case.text
                             and f'fn [ref s3, ref {name}]' in case.text)
                    self.assertEqual(batches.fault(lent_fields.PRELUDE, case, work, (), lent_fields.ALLOWED),
                                     ('unsafe, refused E112', None))

    def test_index_capture_is_lent_once_and_checked_for_writes(self):
        program = [('let', 'o', ('O', 3)), ('let', 'other', ('O', 6)),
                   ('let', 's', ('S', 28, ('place', ('o',)), ('place', ('o', 'n')),
                                 ('place', ('o', 'b', '1')), ('view', ('place', ('o',)), False)))]

        def case(form, index):
            argument = ('place', ('other',)) if form == 'rcl' else ('other',)
            return lent_fields.case(program + [(form, argument, ('s', 'w', 'it', ('index', index)))])

        read = case('wcl', ('o', 'n'))
        same = case('rcl', ('s', 'x', 'n'))
        write = case('rcl', ('other', 'n'))
        self.assertIn('fn [mut s]', same.text)
        self.assertIn('fn [mut s, ref other]', write.text)
        stale = [case(form, ('other', 'n')) for form in ('fcl', 'wcl')]
        self.assertTrue(all(item.output is None for item in stale))
        counts, found = batches.examine(lent_fields.PRELUDE, [read, same, write, *stale],
                                        ('interpreter',), lent_fields.ALLOWED)
        self.assertEqual(found, [])
        self.assertEqual(counts['safe, accepted'], 3)
        self.assertEqual(counts['unsafe, refused E112'], 2)

    def test_a_write_that_looks_at_no_live_view_is_found(self):
        cases = [case for seed in range(6) for case in lent_fields.cases_of(seed) if case.output is None]
        with patch.object(Origins, 'check_write', lambda *_: None), tempfile.TemporaryDirectory() as work:
            found = next((case for case in cases if 'after it was written: accepted' in (batches.fault(lent_fields.PRELUDE, case, work, (), lent_fields.ALLOWED)[1] or '')), None)
        self.assertIsNotNone(found)
        with tempfile.TemporaryDirectory() as work: self.assertIsNone(batches.fault(lent_fields.PRELUDE, found, work, (), lent_fields.ALLOWED)[1])


if __name__ == '__main__': unittest.main()
